"""Durante a geração nenhum limite automático encerra a máquina. Depois dela, todos voltam a valer."""
from datetime import timedelta
from decimal import Decimal

import pytest

from aihub import progress
from aihub.storage import to_utc_iso, utc_now
from aihub.supervisor import GatewayPolicyError
from tests.integration.test_api_gateway_and_lifecycle import _make_isolated_supervisor


@pytest.fixture
def busy(tmp_path):
    _, sup, colab = _make_isolated_supervisor(tmp_path)
    sup.start_session(profile_name="economico", gpu="T4", model_id="qwen3.5:9b", explicit_human_approval=True)
    name = sup.storage.get_active_managed_sessions()[0]["session_name"]
    return sup, colab, name


def spoil(sup, colab, name, limit):
    past = to_utc_iso(utc_now() - timedelta(minutes=5))
    if limit == "prazo":
        sup.storage.upsert_session({"session_name": name, "lease_expires_at_utc": past})
        colab.write_lease(name, {**colab.read_lease(name), "lease_expires_at_utc": past})
    elif limit == "120 minutos":
        sup.storage.upsert_session({"session_name": name, "started_at_utc": to_utc_iso(utc_now() - timedelta(minutes=300))})
    elif limit == "teto da sessão":
        sup.storage.upsert_session({"session_name": name, "estimated_ccu": Decimal("50")})
    else:
        sup._consecutive_monitor_failures = 9
        colab.fetch_usage = lambda *a, **k: (_ for _ in ()).throw(OSError("sem rede"))
        sup.refresh_usage = lambda **k: {"ok": False}


@pytest.mark.parametrize("limit", ["prazo", "120 minutos", "teto da sessão", "monitor sem rede"])
def test_no_limit_stops_a_running_generation(busy, limit):
    sup, colab, name = busy
    spoil(sup, colab, name, limit)
    sup.generating = 1
    assert sup.monitor_tick()["active"] is True
    with pytest.raises(GatewayPolicyError):  # Um pedido novo é recusado, sem derrubar o que está gerando.
        sup.preflight_inference_guard()
    assert name in colab.remote_sessions
    sup.generating = 0
    assert sup.monitor_tick().get("auto_stopped") is True
    assert name not in colab.remote_sessions


def test_deadline_moves_ahead_only_when_needed(busy):
    sup, colab, name = busy
    before = sup.storage.get_session(name)["lease_expires_at_utc"]
    sup.hold_for_generation(name)
    assert sup.storage.get_session(name)["lease_expires_at_utc"] == before
    spoil(sup, colab, name, "prazo")
    sup.hold_for_generation(name)
    ends = sup.storage.get_session(name)["lease_expires_at_utc"]
    assert ends == colab.read_lease(name)["lease_expires_at_utc"] and ends > to_utc_iso(utc_now() + timedelta(minutes=20))
    sup.generating = 1
    sup.reconcile_orphan_sessions(auto_stop_expired=True)
    assert name in colab.remote_sessions


def test_the_person_can_still_stop_everything(busy):
    sup, colab, name = busy
    sup.generating = 1
    assert sup.stop_active_sessions(reason="user_stop")["ok"]
    assert name not in colab.remote_sessions


def test_rate_comes_from_this_machine_only(busy):
    sup, _, name = busy

    def sample(external, session, rate="2.17"):
        sup.storage.record_usage_sample(
            account_ref=sup.account_ref, source="colab_cli", metric_kind="measured", sampled_at=utc_now() + timedelta(seconds=1),
            balance_ccu=Decimal("40"), rate_ccu_per_hour=Decimal(rate), active_assignments=1 + external,
            external_sessions_count=external, session_name=session)
    sample(0, name)
    assert sup.hold_for_generation(name) == {"ccu_rate": 2.17, "ccu_balance": 40.0}
    sample(1, name, "4.90")  # Outra máquina ligada: a taxa somada não é desta geração.
    assert sup.hold_for_generation(name)["ccu_rate"] == 1.32


def test_cost_follows_time_and_warns_when_the_balance_is_short():
    base = {"active": True, "started_at": 0.0, "eta_seconds": 5400.0, "eta_at": 600.0, "ccu_since": 0.0, "ccu_rate": 2.0}
    view = progress.public({**base, "ccu_balance": 100.0}, 600.0)
    assert (view["ccu_spent"], view["ccu_total"], view["ccu_short"]) == (0.333, 3.333, False)
    assert progress.public({**base, "ccu_balance": 1.0}, 600.0)["ccu_short"] is True
    blind = progress.public({**base, "eta_seconds": None}, 600.0)
    assert blind["ccu_spent"] == 0.333 and blind["ccu_total"] is None and blind["ccu_short"] is False
    assert progress.public({"active": True, "started_at": 0.0}, 9.0)["ccu_spent"] is None
    assert not {"ccu_since", "ccu_rate", "ccu_balance"} & set(view)


def test_screen_rates_match_the_budget():
    import re
    from pathlib import Path

    from aihub.budget import INDICATIVE_GPU_RATES_CCU_H as rates
    text = (Path(__file__).parents[2] / "src/aihub/web/shared.js").read_text("utf-8")
    shown = {g: Decimal(v) for g, v in re.findall(r"(\w+): \{vram[^}]*?ccu: ([\d.]+)", text)}
    assert shown == rates
