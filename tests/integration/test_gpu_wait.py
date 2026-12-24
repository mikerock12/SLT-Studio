"""Espera por vaga: insiste no HTTP 503, para no que esperar não resolve e nunca arrisca duas VMs."""
import threading
import time
from datetime import datetime, timedelta

import pytest

from aihub import supervisor as s
from aihub.backends.colab import RemoteSessionInfo
from tests.integration.test_api_gateway_and_lifecycle import _make_isolated_supervisor

FULL = "[colab] Backend returned HTTP 503 while allocating L4."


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


@pytest.mark.parametrize("error", [
    "[colab] Backend rejected accelerator 'L4'. You may not have quota or entitlement for this accelerator",
    "[colab] Allocation refused (precondition failed). This can mean too many active sessions",
    "ESTADO DESCONHECIDO pendente",
])
def test_errors_that_waiting_does_not_fix_stop_at_once(hub, error):
    sup, _, script = hub
    calls = script(error)
    assert not start(sup)["ok"] and len(calls) == 1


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
    vm = lambda gpu: RemoteSessionInfo(name="[?]", endpoint="gpu-" + gpu, hardware=gpu, shape="Standard", variant="GPU")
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
