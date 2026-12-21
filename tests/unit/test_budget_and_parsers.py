"""Testes unitários de orçamento de CCUs, parsers do Colab CLI, renovação, VMs externas e auto-stop."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from aihub.backends.colab import parse_colab_sessions_output
from aihub.budget import (
    check_preventive_stop,
    evaluate_budget_for_session,
    integrate_usage_interval,
    parse_colab_usage_output,
    simulate_session_plan,
)
from aihub.settings import BudgetPolicy


def test_parse_official_colab_usage_output() -> None:
    stdout = (
        "Current balance: 198.45 compute units\n"
        "Usage rate: 1.96/hr\n"
        "Active assignments: 1\n"
    )
    res = parse_colab_usage_output(stdout, "", 0)
    assert res.ok is True
    assert res.balance_ccu == Decimal("198.45")
    assert res.rate_ccu_per_hour == Decimal("1.96")
    assert res.active_assignments == 1


def test_parse_colab_usage_json_and_locale_comma() -> None:
    json_out = '{"paidComputeUnitsBalance": "150.25", "consumptionRateHourly": "4.82", "assignmentsCount": 2}'
    res_j = parse_colab_usage_output(json_out, "", 0)
    assert res_j.ok is True
    assert res_j.balance_ccu == Decimal("150.25")
    assert res_j.rate_ccu_per_hour == Decimal("4.82")
    assert res_j.active_assignments == 2

    comma_out = "Current balance: 87,50 compute units\nUsage rate: 0,00/hr\nActive assignments: 0"
    res_c = parse_colab_usage_output(comma_out, "", 0)
    assert res_c.ok is True
    assert res_c.balance_ccu == Decimal("87.50")
    assert res_c.rate_ccu_per_hour == Decimal("0.00")


def test_parse_colab_usage_errors_401_403_429_and_broken_output() -> None:
    r401 = parse_colab_usage_output("", "[colab] HTTP 401 Unauthorized: missing credentials", 1)
    assert not r401.ok and r401.error_code == "auth_error"

    r403 = parse_colab_usage_output("", "403 Forbidden", 1)
    assert not r403.ok and r403.error_code == "auth_error"

    r429 = parse_colab_usage_output("", "HTTP 429 Too Many Requests", 1)
    assert not r429.ok and r429.error_code == "rate_limited"

    rbroken = parse_colab_usage_output("Unexpected banner text with no numbers", "", 0)
    assert not rbroken.ok and rbroken.error_code == "parse_error"


def test_parse_colab_sessions_managed_and_external_orphans() -> None:
    out = (
        "[slt-aihub-smoke] m-s-111aaa | Hardware: T4 | Shape: Standard | Variant: GPU\n"
        "[?] m-s-999ext | Hardware: A100 | Shape: High-RAM | Variant: GPU\n"
    )
    sessions = parse_colab_sessions_output(out)
    assert len(sessions) == 2
    assert sessions[0].name == "slt-aihub-smoke"
    assert sessions[0].hardware == "T4"
    assert sessions[0].is_orphan_or_external is False
    assert sessions[1].name == "?"
    assert sessions[1].is_orphan_or_external is True


def test_renewal_never_treated_as_negative_consumption() -> None:
    t0 = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(minutes=30)
    integ = integrate_usage_interval(
        prev_balance=Decimal("45.00"),
        prev_time_utc=t0,
        curr_balance=Decimal("200.00"),
        curr_rate_ccu_per_hour=Decimal("0.00"),
        curr_time_utc=t1,
    )
    assert integ.is_renewal is True
    assert integ.metric_kind == "renewal"
    assert integ.delta_balance_ccu == Decimal("-155.0000")


def test_budget_blocks_insufficient_balance_protecting_reserve() -> None:
    policy = BudgetPolicy(reserve_ccu=Decimal("20.0"))
    ev = evaluate_budget_for_session(
        policy=policy,
        observed_balance_ccu=Decimal("20.10"),
        observed_rate_ccu_per_hour=Decimal("1.96"),
        sample_age_seconds=5.0,
        managed_active_sessions=0,
        total_active_assignments=0,
        cycle_consumed_ccu=Decimal("10.0"),
        explicit_human_approval=True,
    )
    assert ev.allowed is False
    assert ev.usable_balance_ccu == Decimal("0.0000")
    assert any("Saldo utilizável insuficiente" in r for r in ev.reasons)


def test_unknown_or_zero_rate_does_not_mean_infinite_hours() -> None:
    policy = BudgetPolicy(session_max_minutes=120, unknown_rate_requires_approval=True)
    ev_unapproved = evaluate_budget_for_session(
        policy=policy,
        observed_balance_ccu=Decimal("150.0"),
        observed_rate_ccu_per_hour=Decimal("0.0"),
        sample_age_seconds=10.0,
        managed_active_sessions=0,
        total_active_assignments=0,
        cycle_consumed_ccu=Decimal("0"),
        explicit_human_approval=False,
    )
    assert ev_unapproved.requires_human_approval is True
    assert ev_unapproved.estimated_available_minutes is None
    assert ev_unapproved.max_session_minutes <= 120


def test_external_vms_flagged_without_direct_attribution() -> None:
    policy = BudgetPolicy()
    ev = evaluate_budget_for_session(
        policy=policy,
        observed_balance_ccu=Decimal("160.0"),
        observed_rate_ccu_per_hour=Decimal("6.50"),
        sample_age_seconds=15.0,
        managed_active_sessions=0,
        total_active_assignments=2,
        cycle_consumed_ccu=Decimal("5.0"),
        explicit_human_approval=True,
    )
    assert ev.external_vms_detected is True
    assert ev.attribution_kind == "estimated_with_external_vms"
    assert any("VM(s) externa(s)" in w for w in ev.warnings)


def test_preventive_auto_stop_triggers() -> None:
    policy = BudgetPolicy(reserve_ccu=Decimal("20.0"), idle_stop_minutes=10, max_consecutive_monitor_failures=2)

    # 1. Duas falhas consecutivas no monitor
    d_mon = check_preventive_stop(
        policy=policy,
        observed_balance_ccu=Decimal("100"),
        observed_rate_ccu_per_hour=Decimal("2.0"),
        session_consumed_ccu=Decimal("1.0"),
        session_cap_ccu=Decimal("12.0"),
        cycle_consumed_ccu=Decimal("5.0"),
        elapsed_minutes=10,
        lease_remaining_seconds=3600,
        idle_minutes=1,
        consecutive_monitor_failures=2,
    )
    assert d_mon.should_stop and "monitor_failures_exceeded" in d_mon.reason

    # 2. Timeout de inatividade real
    d_idle = check_preventive_stop(
        policy=policy,
        observed_balance_ccu=Decimal("100"),
        observed_rate_ccu_per_hour=Decimal("2.0"),
        session_consumed_ccu=Decimal("1.0"),
        session_cap_ccu=Decimal("12.0"),
        cycle_consumed_ccu=Decimal("5.0"),
        elapsed_minutes=15,
        lease_remaining_seconds=3600,
        idle_minutes=10.5,
        consecutive_monitor_failures=0,
    )
    assert d_idle.should_stop and "idle_timeout" in d_idle.reason

    # 3. Cruzamento do piso da reserva protegida
    d_res = check_preventive_stop(
        policy=policy,
        observed_balance_ccu=Decimal("20.20"),
        observed_rate_ccu_per_hour=Decimal("1.96"),
        session_consumed_ccu=Decimal("2.0"),
        session_cap_ccu=Decimal("12.0"),
        cycle_consumed_ccu=Decimal("10.0"),
        elapsed_minutes=20,
        lease_remaining_seconds=1800,
        idle_minutes=0,
        consecutive_monitor_failures=0,
    )
    assert d_res.should_stop and "reserve_floor_reached" in d_res.reason


def test_forbid_paid_topup_or_cloud_billing_in_policy() -> None:
    with pytest.raises(ValueError, match="proibida"):
        BudgetPolicy(allow_paid_topup=True)
    with pytest.raises(ValueError, match="proibida"):
        BudgetPolicy(allow_cloud_billing=True)


def test_simulate_session_plan_labels_indicative_estimate() -> None:
    policy = BudgetPolicy()
    plan = simulate_session_plan(
        policy=policy,
        gpu="T4",
        duration_minutes=30,
        observed_balance_ccu=Decimal("190.0"),
        observed_rate_ccu_per_hour=Decimal("0.0"),
        cycle_consumed_ccu=Decimal("0.0"),
        is_first_smoke=True,
    )
    assert plan["viable"] is True
    assert plan["rate_source"] == "indicative_estimate_not_official_tariff"
