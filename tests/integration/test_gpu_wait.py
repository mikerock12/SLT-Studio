"""Espera por vaga: insiste no que é passageiro, para no que esperar não resolve e nunca arrisca duas VMs."""
import threading
import time
from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from aihub import supervisor as s
from aihub.backends.colab import RemoteSessionInfo
from tests.integration.test_api_gateway_and_lifecycle import _make_isolated_supervisor

FULL = "[colab] Backend returned HTTP 503 while allocating L4."
BUSY = "[colab] Allocation refused (precondition failed). This can mean too many active sessions"
REFUSED = "[colab] Backend rejected accelerator 'L4'. You may not have quota or entitlement for this accelerator"


@pytest.fixture
def hub(tmp_path, monkeypatch):
    monkeypatch.setattr(s, "ALLOC_RETRY_PAUSE", 0.02)
    _, sup, colab = _make_isolated_supervisor(tmp_path)
    real, calls = colab.create_session, []

    def script(*answers):
        def create(**kw):
            calls.append(kw)
            answer = answers[min(len(calls), len(answers)) - 1]
            if callable(answer):
                answer = answer()
            return real(**kw) if answer is None else (False, None, answer)
        monkeypatch.setattr(colab, "create_session", create)
        return calls
    return sup, colab, script


def start(sup, minutes=1):
    return sup.start_session(profile_name="economico", gpu="L4", model_id="qwen3.5:9b",
                             explicit_human_approval=True, wait_minutes=minutes)


def test_retries_until_the_gpu_is_available(hub):
    sup, colab, script = hub
    calls = script(FULL, FULL, "Tempo limite esgotado (95s) ao solicitar GPU 'L4'", None)
    res = start(sup)
    assert res["ok"], res
    assert len(calls) == 4 and len(colab.remote_sessions) == 1
    assert len({c["session_name"] for c in calls}) == 1


def test_waiting_does_not_shorten_the_session(hub, monkeypatch):
    sup, _, script = hub
    monkeypatch.setattr(s, "ALLOC_RETRY_PAUSE", 1.5)
    script(FULL, None)
    seen = []
    monkeypatch.setattr(sup.storage, "upsert_session",
                        lambda d, real=sup.storage.upsert_session: (seen.append(d), real(d))[1])
    assert start(sup)["ok"]
    leases = [datetime.fromisoformat(d["lease_expires_at_utc"].replace("Z", "+00:00"))
              for d in seen if d.get("lease_expires_at_utc")]
    assert leases[1] - leases[0] >= timedelta(seconds=1)
    assert next(d["setup_seconds"] for d in seen if "setup_seconds" in d) < 1.5


def test_unknown_error_stops_at_once(hub):
    sup, _, script = hub
    calls = script("ESTADO DESCONHECIDO pendente")
    assert not start(sup)["ok"] and len(calls) == 1


def vm(gpu, endpoint=None):
    return RemoteSessionInfo(name="[?]", endpoint=endpoint or "gpu-" + gpu, hardware=gpu, shape="Standard", variant="GPU")


def test_waits_while_another_machine_uses_the_account(hub, monkeypatch):
    sup, colab, script = hub
    details = []
    monkeypatch.setattr(sup, "_update_progress",
                        lambda real=sup._update_progress, **kw: (details.append(kw.get("detail") or ""), real(**kw))[1])
    monkeypatch.setattr(s, "ALLOC_RETRY_PAUSE", 1.5)

    def other_on():
        colab.remote_sessions["converter"] = vm("T4")
        return BUSY

    def other_off():
        del colab.remote_sessions["converter"]
        return BUSY
    calls = script(FULL, other_on, other_off, None)
    res = start(sup)
    assert res["ok"], res
    assert len(calls) == 4 and len(colab.remote_sessions) == 1
    assert any("Outra máquina está ligada na sua conta (T4)" in d for d in details)


def test_same_gpu_of_another_program_is_not_mistaken_for_ours(hub):
    """O 412 garante que o pedido não ligou nada: a L4 nova na lista é de outro programa."""
    sup, colab, script = hub

    def other_l4():
        colab.remote_sessions["converter"] = vm("L4")
        return BUSY
    calls = script(other_l4, FULL, None)
    assert start(sup)["ok"] and len(calls) == 3


def test_busy_account_at_the_limit_names_the_other_machine(hub):
    sup, colab, script = hub
    colab.remote_sessions["converter"] = vm("T4")
    calls = script(BUSY)
    res = start(sup, minutes=0.01)
    assert not res["ok"] and len(calls) > 2
    assert "Outra máquina está ligada" in res["error"] and "T4" in res["error"] and "Desligue" in res["error"]
    assert res["suggested_alternatives"] == []


def test_passing_refusal_is_retried(hub):
    sup, _, script = hub
    calls = script(REFUSED, FULL, REFUSED, REFUSED, None)
    assert start(sup)["ok"] and len(calls) == 5


def test_repeated_refusal_means_quota(hub):
    sup, _, script = hub
    calls = script(REFUSED)
    res = start(sup)
    assert not res["ok"] and len(calls) == s.MAX_REFUSALS
    assert res["error_code"] == "gpu_rejected_by_colab" and "cota" in res["error"]


def test_long_wait_checks_the_balance_again(hub, monkeypatch):
    sup, colab, script = hub
    monkeypatch.setattr(s, "BUDGET_RECHECK", 0)
    usage, blind = sup.refresh_usage, [2]

    def reading(*a, **k):
        if calls and blind[0]:
            blind[0] -= 1
            return {"ok": False}
        if calls:
            colab.balance = Decimal("20")
        return usage(*a, **k)
    calls = script(FULL, None)
    monkeypatch.setattr(sup, "refresh_usage", reading)
    res = start(sup)
    assert not res["ok"] and len(calls) == 1 and blind == [0]
    assert "parou de esperar" in res["error"] and res["suggested_alternatives"] == []
    assert not colab.remote_sessions


def test_chosen_wait_reaches_the_supervisor(hub, monkeypatch):
    sup, _, _ = hub
    seen = []
    monkeypatch.setattr(sup, "start_session", lambda **kw: seen.append(kw["wait_minutes"]) or {"ok": True})
    for wait in (None, 0, 120):
        assert sup.start_session_async(gpu="L4", model_id="qwen3.5:9b", wait_minutes=wait)["ok"]
        time.sleep(.2)
        sup._conn_progress = sup._build_idle_progress()
    assert seen == [30, 0, 120]


def test_time_is_written_in_hours():
    assert [s.span(x) for x in (45, 600, 3600, 5400, 14400)] == ["45 s", "10 min", "1 h", "1 h 30 min", "4 h"]


def test_gives_up_at_the_limit_and_says_how_long(hub, monkeypatch):
    sup, _, script = hub
    calls = script(FULL)
    res = start(sup, minutes=0.01)
    assert not res["ok"] and len(calls) > 2
    assert "sem vaga para a L4" in res["error"] and f"{len(calls)} tentativas" in res["error"]
    assert [a["gpu"] for a in res["suggested_alternatives"]] == ["T4"]


def test_without_wait_there_is_a_single_attempt(hub):
    sup, _, script = hub
    calls = script(FULL)
    assert not start(sup, minutes=0)["ok"] and len(calls) == 1


def test_unknown_new_vm_stops_the_retries(hub):
    sup, colab, script = hub
    colab.remote_sessions["antiga"] = vm("L4")

    def timed_out():
        colab.remote_sessions["nova"] = RemoteSessionInfo(name="[?]", endpoint="gpu-nova", hardware="L4",
                                                          shape="Standard", variant="GPU")
        return "Allocation request for L4 timed out."
    calls = script(FULL, timed_out)
    colab.remote_sessions["outra"] = vm("T4")
    res = start(sup)
    assert not res["ok"] and len(calls) == 2
    assert "não reconhece" in res["error"] and res["suggested_alternatives"] == []


def test_does_not_ask_again_while_sessions_cannot_be_listed(hub, monkeypatch):
    sup, colab, script = hub
    listing, blocked = colab.list_sessions, [3]

    def flaky():
        if calls and blocked[0]:
            blocked[0] -= 1
            assert len(calls) == 1
            return False, [], "sem rede"
        return listing()
    calls = script(FULL, None)
    monkeypatch.setattr(colab, "list_sessions", flaky)
    assert start(sup)["ok"] and blocked == [0]


def test_cancel_interrupts_the_wait_and_a_new_connection_survives(hub, monkeypatch):
    sup, colab, script = hub
    monkeypatch.setattr(s, "ALLOC_RETRY_PAUSE", 30)
    asked = threading.Event()

    def busy():
        asked.set()
        return FULL
    calls = script(busy, None)
    kw = {"profile_name": "economico", "gpu": "L4", "model_id": "qwen3.5:9b"}
    assert sup.start_session_async(**kw)["ok"]
    assert asked.wait(5)
    time.sleep(1.5)
    assert sup.get_connection_progress()["state"] == "connecting"
    t0 = time.monotonic()
    sup.cancel_connection_and_stop()
    assert sup.start_session_async(**kw)["ok"]
    while sup.get_connection_progress()["state"] == "connecting" and time.monotonic() - t0 < 15:
        time.sleep(.05)
    assert sup.get_connection_progress()["state"] == "connected"
    time.sleep(.5)
    assert sup.get_connection_progress()["state"] == "connected"
    assert len(calls) == 2 and len(colab.remote_sessions) == 1


def test_plan_tells_the_wait(hub):
    sup, _, _ = hub
    assert sup.plan_session(gpu="L4", model_id="qwen3.5:9b")["gpu_wait_minutes"] == 30


def test_phone_choice_reaches_the_session_by_both_paths(hub, monkeypatch):
    from aihub import device_sync
    from aihub.api import create_dashboard_app
    sup, _, _ = hub
    app = create_dashboard_app(sup.settings, sup, enable_background_monitor=False)
    gw, seen, sync = app.state.mobile, [], {}

    class Loop:
        def __init__(self, *_, **kw): sync.update(kw)
        def start(self): pass
        def stop(self): pass
    monkeypatch.setattr(device_sync, "DeviceSync", Loop)
    monkeypatch.setattr(sup.google, "snapshot", lambda: {"signed_in": True})
    monkeypatch.setattr(sup, "start_session_async", lambda **kw: seen.append(kw.get("wait_minutes")) or {"ok": True})
    monkeypatch.setattr(gw, "take_plan", lambda _: {"gpu": "L4", "model_id": "qwen3.5:9b", "high_mem": False, "viable": True})
    gw.start_planned("p", confirmed=True, wait_minutes=60)
    client = TestClient(app, base_url="http://127.0.0.1:8765")
    client.get("/")
    assert client.post("/api/sync/enable", json={"enabled": True}, headers={"X-CSRF-Token": app.state.csrf_token, "Origin": "http://127.0.0.1:8765"}).json()["running"]
    for wait in ({"wait_minutes": "120"}, {"wait_minutes": "9e9"}, {"wait_minutes": "999"}, {}):
        cmd = device_sync.validate_command({"id": "abcdefgh", "action": "start_session", "args": {"plan_id": "p", **wait}})
        assert sync["execute"](cmd)["ok"]
    assert seen == [60, 120, None, 240, None]


@pytest.mark.parametrize("reason", ["emergency_stop_button", "studio_disconnect_button"])
def test_any_stop_button_ends_the_wait(hub, monkeypatch, reason):
    sup, colab, script = hub
    monkeypatch.setattr(s, "ALLOC_RETRY_PAUSE", 1)
    asked = threading.Event()

    def busy():
        asked.set()
        return FULL
    calls = script(busy, None)
    assert sup.start_session_async(profile_name="economico", gpu="L4", model_id="qwen3.5:9b")["ok"]
    assert asked.wait(5)
    sup.stop_active_sessions(reason=reason)
    time.sleep(2.5)
    assert len(calls) == 1 and not colab.remote_sessions
    assert sup.get_connection_progress()["state"] != "connecting"
