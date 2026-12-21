"""Motor de política de orçamento de CCUs, parser tolerante e cálculos de sessão."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from aihub.settings import BudgetPolicy, sanitize_text

# Regexes tolerantes a versões do google-colab-cli e localidades (ponto ou vírgula decimal)
_BALANCE_PATTERNS = [
    re.compile(r"(?i)current\s+balance\s*[:=]\s*([0-9]+(?:[.,][0-9]+)?)\s*(?:compute\s+units|ccu|cu)?"),
    re.compile(r"(?i)balance\s*[:=]\s*([0-9]+(?:[.,][0-9]+)?)\s*(?:compute\s+units|ccu|cu)?"),
    re.compile(r"(?i)([0-9]+(?:[.,][0-9]+)?)\s+compute\s+units?\s+(?:remaining|available|left)"),
]

_RATE_PATTERNS = [
    re.compile(r"(?i)(?:usage|burn|consumption)\s+rate\s*[:=]\s*([0-9]+(?:[.,][0-9]+)?)\s*(?:ccu|cu|compute\s+units)?\s*/\s*h(?:r|our)?"),
    re.compile(r"(?i)rate\s*[:=]\s*([0-9]+(?:[.,][0-9]+)?)\s*/\s*h(?:r|our)?"),
    re.compile(r"(?i)([0-9]+(?:[.,][0-9]+)?)\s*(?:ccu|cu|compute\s+units)\s*(?:/|per\s+)h(?:r|our)?"),
]

_ASSIGNMENTS_PATTERNS = [
    re.compile(r"(?i)active\s+(?:assignments|sessions|runtimes|vms)\s*[:=]\s*(\d+)"),
    re.compile(r"(?i)assignments\s*[:=]\s*(\d+)"),
]


def _to_decimal(raw: str | int | float | Decimal | None) -> Decimal | None:
    if raw is None:
        return None
    if isinstance(raw, Decimal):
        return raw
    s = str(raw).strip().replace(",", ".")
    try:
        val = Decimal(s)
        if not val.is_finite():
            return None
        return val
    except (InvalidOperation, ValueError):
        return None


@dataclass
class ParsedUsage:
    ok: bool
    source: str  # 'colab_cli' | 'manual' | 'error'
    balance_ccu: Decimal | None = None
    rate_ccu_per_hour: Decimal | None = None
    active_assignments: int | None = None
    sampled_at_utc: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    error_code: str = ""  # '', 'auth_error', 'rate_limited', 'parse_error', 'network_error'
    error_message: str = ""
    raw_excerpt: str = ""


def parse_colab_usage_output(stdout: str, stderr: str = "", returncode: int = 0) -> ParsedUsage:
    """Faz parse tolerante da saída de `colab usage` (JSON ou texto humano)."""
    combined = f"{stdout}\n{stderr}".strip()
    safe_excerpt = sanitize_text(combined)[:500]
    lower = combined.lower()

    if returncode != 0:
        if any(
            tok in lower
            for tok in (
                "401",
                "403",
                "unauthenticated",
                "unauthorized",
                "credentials",
                "login",
                "oauth",
                "authorize colab-cli",
                "authorization_response",
            )
        ):
            return ParsedUsage(
                ok=False,
                source="error",
                error_code="auth_error",
                error_message="Falha de autenticação no Colab CLI (401/403 ou credenciais ausentes).",
                raw_excerpt=safe_excerpt,
            )
        if "429" in lower or "too many requests" in lower or "rate limit" in lower:
            return ParsedUsage(
                ok=False,
                source="error",
                error_code="rate_limited",
                error_message="Limite de requisições atingido (HTTP 429). Aplicando backoff.",
                raw_excerpt=safe_excerpt,
            )
        return ParsedUsage(
            ok=False,
            source="error",
            error_code="cli_error",
            error_message=f"Comando colab usage retornou código {returncode}.",
            raw_excerpt=safe_excerpt,
        )

    if not stdout.strip():
        return ParsedUsage(
            ok=False,
            source="error",
            error_code="parse_error",
            error_message="Saída vazia de colab usage.",
            raw_excerpt=safe_excerpt,
        )

    # Tentativa 1: formato JSON estruturado caso suportado em versão futura
    stripped = stdout.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        try:
            payload = json.loads(stripped)
            bal_raw = next(
                (
                    payload[k]
                    for k in (
                        "balance",
                        "current_balance",
                        "currentBalance",
                        "paid_compute_units_balance",
                        "paidComputeUnitsBalance",
                        "ccu_balance",
                    )
                    if k in payload and payload[k] is not None
                ),
                None,
            )
            rate_raw = next(
                (
                    payload[k]
                    for k in (
                        "usage_rate",
                        "burn_rate",
                        "consumption_rate_hourly",
                        "consumptionRateHourly",
                        "ccu_consumption_rate",
                        "rate",
                    )
                    if k in payload and payload[k] is not None
                ),
                None,
            )
            assigns_raw = next(
                (
                    payload[k]
                    for k in ("active_assignments", "assignments_count", "assignmentsCount")
                    if k in payload and payload[k] is not None
                ),
                None,
            )
            bal = _to_decimal(bal_raw)
            rate = _to_decimal(rate_raw)
            assigns = int(assigns_raw) if assigns_raw is not None else None
            if bal is not None and bal >= Decimal("0"):
                return ParsedUsage(
                    ok=True,
                    source="colab_cli",
                    balance_ccu=bal,
                    rate_ccu_per_hour=rate,
                    active_assignments=assigns,
                    raw_excerpt=safe_excerpt,
                )
        except Exception:
            pass

    # Tentativa 2: saída textual oficial de `colab usage`:
    # Current balance: 198.45 compute units
    # Usage rate: 1.96/hr
    # Active assignments: 1
    balance: Decimal | None = None
    for pat in _BALANCE_PATTERNS:
        m = pat.search(stdout)
        if m:
            balance = _to_decimal(m.group(1))
            if balance is not None:
                break

    rate: Decimal | None = None
    for pat in _RATE_PATTERNS:
        m = pat.search(stdout)
        if m:
            rate = _to_decimal(m.group(1))
            if rate is not None:
                break

    assignments: int | None = None
    for pat in _ASSIGNMENTS_PATTERNS:
        m = pat.search(stdout)
        if m:
            assignments = int(m.group(1))
            break

    if balance is None or balance < Decimal("0"):
        return ParsedUsage(
            ok=False,
            source="error",
            error_code="parse_error",
            error_message="Não foi possível extrair o saldo de CCUs da saída do Colab CLI.",
            raw_excerpt=safe_excerpt,
        )

    return ParsedUsage(
        ok=True,
        source="colab_cli",
        balance_ccu=balance,
        rate_ccu_per_hour=rate,
        active_assignments=assignments,
        raw_excerpt=safe_excerpt,
    )


@dataclass
class IntervalIntegration:
    metric_kind: str  # 'measured' | 'estimated' | 'renewal' | 'missing'
    delta_balance_ccu: Decimal | None
    estimated_interval_ccu: Decimal
    discrepancy_ccu: Decimal | None
    is_renewal: bool


def integrate_usage_interval(
    prev_balance: Decimal | None,
    prev_time_utc: datetime | None,
    curr_balance: Decimal | None,
    curr_rate_ccu_per_hour: Decimal | None,
    curr_time_utc: datetime,
) -> IntervalIntegration:
    """Integra consumo entre duas amostras em UTC sem tratar renovação como consumo negativo."""
    if curr_balance is None:
        return IntervalIntegration(
            metric_kind="missing",
            delta_balance_ccu=None,
            estimated_interval_ccu=Decimal("0"),
            discrepancy_ccu=None,
            is_renewal=False,
        )

    estimated = Decimal("0")
    if prev_time_utc is not None and curr_rate_ccu_per_hour is not None and curr_rate_ccu_per_hour > Decimal("0"):
        elapsed_seconds = max(0.0, (curr_time_utc - prev_time_utc).total_seconds())
        hours = Decimal(str(elapsed_seconds)) / Decimal("3600")
        estimated = (curr_rate_ccu_per_hour * hours).quantize(Decimal("0.0001"))

    if prev_balance is None:
        return IntervalIntegration(
            metric_kind="measured",
            delta_balance_ccu=Decimal("0"),
            estimated_interval_ccu=estimated,
            discrepancy_ccu=Decimal("0"),
            is_renewal=False,
        )

    # Se o saldo subiu, houve renovação/crédito: nunca tratar como consumo negativo!
    if curr_balance > prev_balance:
        credit_added = prev_balance - curr_balance  # negativo no delta bruto, sinalizado como 'renewal'
        return IntervalIntegration(
            metric_kind="renewal",
            delta_balance_ccu=credit_added.quantize(Decimal("0.0001")),
            estimated_interval_ccu=estimated,
            discrepancy_ccu=None,
            is_renewal=True,
        )

    observed_consumption = (prev_balance - curr_balance).quantize(Decimal("0.0001"))
    discrepancy = (observed_consumption - estimated).quantize(Decimal("0.0001"))
    return IntervalIntegration(
        metric_kind="measured",
        delta_balance_ccu=observed_consumption,
        estimated_interval_ccu=estimated,
        discrepancy_ccu=discrepancy,
        is_renewal=False,
    )


@dataclass
class BudgetEvaluation:
    allowed: bool
    requires_human_approval: bool
    reasons: list[str]
    warnings: list[str]
    observed_balance_ccu: Decimal | None
    reserve_ccu: Decimal
    shutdown_margin_ccu: Decimal
    usable_balance_ccu: Decimal
    effective_rate_ccu_per_hour: Decimal
    rate_is_known: bool
    external_vms_detected: bool
    attribution_kind: str
    session_cap_ccu: Decimal
    cycle_remaining_ccu: Decimal
    estimated_available_minutes: Decimal | None
    max_session_minutes: int


def compute_shutdown_margin_ccu(policy: BudgetPolicy, rate_ccu_per_hour: Decimal | None) -> Decimal:
    effective_rate = (
        rate_ccu_per_hour
        if (rate_ccu_per_hour is not None and rate_ccu_per_hour > Decimal("0"))
        else policy.conservative_fallback_rate_ccu_per_hour
    )
    dynamic_margin = effective_rate * (policy.shutdown_margin_minutes / Decimal("60"))
    return max(policy.min_shutdown_margin_ccu, dynamic_margin).quantize(Decimal("0.0001"))


def evaluate_budget_for_session(
    *,
    policy: BudgetPolicy,
    observed_balance_ccu: Decimal | None,
    observed_rate_ccu_per_hour: Decimal | None,
    sample_age_seconds: float | None,
    managed_active_sessions: int,
    total_active_assignments: int | None,
    cycle_consumed_ccu: Decimal,
    is_first_smoke: bool = False,
    session_consumed_ccu: Decimal = Decimal("0"),
    explicit_human_approval: bool = False,
    expected_gpu_rate_hint: Decimal | None = None,
    starting_new_session: bool = True,
) -> BudgetEvaluation:
    """Calcula limites exatos de CCU e tempo antes de iniciar ou manter uma sessão."""
    reasons: list[str] = []
    warnings: list[str] = []

    external_vms = (
        total_active_assignments is not None
        and total_active_assignments > managed_active_sessions
    )
    if external_vms:
        ext_count = int(total_active_assignments) - managed_active_sessions
        warnings.append(
            f"Detectadas {ext_count} VM(s) externa(s) na conta. A taxa CCU/h é agregada e a atribuição individual será estimada."
        )

    rate_known = observed_rate_ccu_per_hour is not None and observed_rate_ccu_per_hour > Decimal("0")
    if rate_known:
        effective_rate = observed_rate_ccu_per_hour  # type: ignore[assignment]
    elif expected_gpu_rate_hint is not None and expected_gpu_rate_hint > Decimal("0"):
        effective_rate = expected_gpu_rate_hint
    else:
        effective_rate = policy.conservative_fallback_rate_ccu_per_hour

    shutdown_margin = compute_shutdown_margin_ccu(policy, effective_rate)

    if starting_new_session and managed_active_sessions >= policy.max_managed_sessions:
        reasons.append(
            f"Limite de sessões gerenciadas atingido ({managed_active_sessions}/{policy.max_managed_sessions})."
        )

    if observed_balance_ccu is None:
        usable = Decimal("0")
        if not (is_first_smoke and explicit_human_approval):
            reasons.append(
                "Saldo oficial de CCUs indisponível ou não confiável. Atualize `aihub usage` ou informe saldo manual conservador."
            )
        else:
            warnings.append("Modo smoke inicial autorizado manualmente sem saldo lido do CLI; tempo rigidamente limitado.")
    else:
        usable = max(Decimal("0"), observed_balance_ccu - policy.reserve_ccu - shutdown_margin)
        if usable <= Decimal("0"):
            reasons.append(
                f"Saldo utilizável insuficiente ({usable} CCU). Saldo observado={observed_balance_ccu} CCU, "
                f"reserva protegida={policy.reserve_ccu} CCU, margem de parada={shutdown_margin} CCU."
            )
        for threshold in sorted(policy.warn_remaining_ccu, reverse=True):
            if observed_balance_ccu <= threshold:
                warnings.append(
                    f"Alerta de saldo: restam {observed_balance_ccu} CCUs na conta (limiar de aviso: {threshold} CCUs)."
                )
                break

    if sample_age_seconds is not None and sample_age_seconds > 600:
        warnings.append(
            f"Saldo consultado há {int(sample_age_seconds // 60)} min (desatualizado). Recomenda-se atualizar antes de alocar."
        )

    active_session_cap = policy.first_smoke_cap_ccu if is_first_smoke else policy.session_cap_ccu
    session_cap_remaining = max(Decimal("0"), active_session_cap - session_consumed_ccu)
    if session_cap_remaining <= Decimal("0"):
        reasons.append(
            f"Orçamento da sessão esgotado ({session_consumed_ccu}/{active_session_cap} CCUs)."
        )

    cycle_remaining = max(Decimal("0"), policy.monthly_cap_ccu - cycle_consumed_ccu)
    if cycle_remaining <= Decimal("0"):
        reasons.append(
            f"Teto mensal do projeto atingido ({cycle_consumed_ccu}/{policy.monthly_cap_ccu} CCUs)."
        )

    requires_approval = False
    if is_first_smoke and not explicit_human_approval:
        requires_approval = True
        reasons.append("A primeira sessão com GPU exige autorização humana explícita.")
    if not rate_known and policy.unknown_rate_requires_approval and not explicit_human_approval:
        requires_approval = True
        warnings.append(
            f"Taxa CCU/h real ainda desconhecida (usando estimativa conservadora de {effective_rate} CCU/h)."
        )

    # Tempo disponível pela taxa real (None quando taxa real é zero/desconhecida: zero não significa horas infinitas!)
    estimated_available_minutes: Decimal | None = None
    if rate_known and observed_balance_ccu is not None:
        estimated_available_minutes = ((usable / effective_rate) * Decimal("60")).quantize(Decimal("0.1"))

    # Cálculo do tempo máximo permitido para a sessão
    candidate_minutes: list[Decimal] = [Decimal(str(policy.session_max_minutes))]
    if effective_rate > Decimal("0"):
        candidate_minutes.append((session_cap_remaining / effective_rate) * Decimal("60"))
        candidate_minutes.append((cycle_remaining / effective_rate) * Decimal("60"))
        if observed_balance_ccu is not None:
            candidate_minutes.append((usable / effective_rate) * Decimal("60"))

    min_minutes_dec = max(Decimal("0"), min(candidate_minutes))
    max_minutes = int(min_minutes_dec.to_integral_value(rounding="ROUND_FLOOR"))
    if starting_new_session and max_minutes < 1 and not reasons:
        reasons.append("Tempo estimado disponível inferior a 1 minuto considerando reserva e margem de parada.")

    attribution = (
        "estimated_with_external_vms"
        if external_vms
        else ("measured" if rate_known else "estimated")
    )

    return BudgetEvaluation(
        allowed=(len(reasons) == 0),
        requires_human_approval=requires_approval,
        reasons=reasons,
        warnings=warnings,
        observed_balance_ccu=observed_balance_ccu,
        reserve_ccu=policy.reserve_ccu,
        shutdown_margin_ccu=shutdown_margin,
        usable_balance_ccu=usable.quantize(Decimal("0.0001")),
        effective_rate_ccu_per_hour=effective_rate,
        rate_is_known=rate_known,
        external_vms_detected=external_vms,
        attribution_kind=attribution,
        session_cap_ccu=active_session_cap,
        cycle_remaining_ccu=cycle_remaining.quantize(Decimal("0.0001")),
        estimated_available_minutes=estimated_available_minutes,
        max_session_minutes=max_minutes,
    )


@dataclass
class AutoStopDecision:
    should_stop: bool
    reason: str


def check_preventive_stop(
    *,
    policy: BudgetPolicy,
    observed_balance_ccu: Decimal | None,
    observed_rate_ccu_per_hour: Decimal | None,
    session_consumed_ccu: Decimal,
    session_cap_ccu: Decimal,
    cycle_consumed_ccu: Decimal,
    elapsed_minutes: float,
    lease_remaining_seconds: float,
    idle_minutes: float,
    consecutive_monitor_failures: int,
) -> AutoStopDecision:
    """Determina se o supervisor deve acionar parada preventiva imediata da VM."""
    if consecutive_monitor_failures >= policy.max_consecutive_monitor_failures:
        return AutoStopDecision(
            True,
            f"monitor_failures_exceeded ({consecutive_monitor_failures} falhas consecutivas ao monitorar saldo/sessão)",
        )

    if not policy.auto_stop:
        return AutoStopDecision(False, "")

    if lease_remaining_seconds <= 0:
        return AutoStopDecision(True, "lease_expired (prazo máximo do lease da sessão atingido)")

    if elapsed_minutes >= policy.session_max_minutes:
        return AutoStopDecision(
            True, f"session_max_minutes_reached ({elapsed_minutes:.1f} >= {policy.session_max_minutes} min)"
        )

    if policy.idle_stop_minutes > 0 and idle_minutes >= policy.idle_stop_minutes:
        return AutoStopDecision(
            True, f"idle_timeout ({idle_minutes:.1f} >= {policy.idle_stop_minutes} min sem inferência ativa)"
        )

    if session_consumed_ccu >= session_cap_ccu:
        return AutoStopDecision(
            True, f"session_cap_reached ({session_consumed_ccu} >= {session_cap_ccu} CCUs)"
        )

    if cycle_consumed_ccu >= policy.monthly_cap_ccu:
        return AutoStopDecision(
            True, f"monthly_cap_reached ({cycle_consumed_ccu} >= {policy.monthly_cap_ccu} CCUs)"
        )

    if observed_balance_ccu is not None:
        margin = compute_shutdown_margin_ccu(policy, observed_rate_ccu_per_hour)
        floor_ccu = policy.reserve_ccu + margin
        if observed_balance_ccu <= floor_ccu:
            return AutoStopDecision(
                True,
                f"reserve_floor_reached (saldo {observed_balance_ccu} <= reserva {policy.reserve_ccu} + margem {margin} CCUs)",
            )

    return AutoStopDecision(False, "")


# Taxas de referência apenas para SIMULAÇÃO de planejamento quando a conta está ociosa (T4=1.32 e L4=2.73 medidas empiricamente na conta)
INDICATIVE_GPU_RATES_CCU_H: dict[str, Decimal] = {
    "T4": Decimal("1.32"),
    "L4": Decimal("2.73"),
    "G4": Decimal("5.20"),
    "A100": Decimal("13.08"),
    "H100": Decimal("26.50"),
}


def simulate_session_plan(
    *,
    policy: BudgetPolicy,
    gpu: str,
    duration_minutes: int,
    observed_balance_ccu: Decimal | None,
    observed_rate_ccu_per_hour: Decimal | None,
    cycle_consumed_ccu: Decimal,
    is_first_smoke: bool = False,
) -> dict[str, Any]:
    """Simula custo e viabilidade de uma sessão SEM alocar GPU e SEM inventar tarifa fixa oficial."""
    gpu_upper = gpu.upper().strip()
    hint_rate = INDICATIVE_GPU_RATES_CCU_H.get(gpu_upper, policy.conservative_fallback_rate_ccu_per_hour)
    rate_source = "observed_active_rate" if (observed_rate_ccu_per_hour and observed_rate_ccu_per_hour > 0) else "indicative_estimate_not_official_tariff"
    rate_used = (
        observed_rate_ccu_per_hour
        if (observed_rate_ccu_per_hour and observed_rate_ccu_per_hour > Decimal("0"))
        else hint_rate
    )
    projected_ccu = (rate_used * (Decimal(str(duration_minutes)) / Decimal("60"))).quantize(Decimal("0.01"))

    eval_res = evaluate_budget_for_session(
        policy=policy,
        observed_balance_ccu=observed_balance_ccu,
        observed_rate_ccu_per_hour=observed_rate_ccu_per_hour,
        sample_age_seconds=0,
        managed_active_sessions=0,
        total_active_assignments=0,
        cycle_consumed_ccu=cycle_consumed_ccu,
        is_first_smoke=is_first_smoke,
        explicit_human_approval=True,
        expected_gpu_rate_hint=hint_rate,
        starting_new_session=True,
    )

    within_caps = (
        projected_ccu <= eval_res.session_cap_ccu
        and projected_ccu <= eval_res.cycle_remaining_ccu
        and (observed_balance_ccu is None or projected_ccu <= eval_res.usable_balance_ccu)
    )

    return {
        "gpu": gpu_upper,
        "requested_minutes": duration_minutes,
        "rate_used_ccu_per_hour": str(rate_used),
        "rate_source": rate_source,
        "projected_ccu": str(projected_ccu),
        "observed_balance_ccu": str(observed_balance_ccu) if observed_balance_ccu is not None else None,
        "reserve_ccu": str(eval_res.reserve_ccu),
        "shutdown_margin_ccu": str(eval_res.shutdown_margin_ccu),
        "usable_balance_ccu": str(eval_res.usable_balance_ccu),
        "session_cap_ccu": str(eval_res.session_cap_ccu),
        "cycle_remaining_ccu": str(eval_res.cycle_remaining_ccu),
        "max_allowed_minutes": eval_res.max_session_minutes,
        "viable": bool(eval_res.allowed and within_caps and duration_minutes <= eval_res.max_session_minutes),
        "warnings": eval_res.warnings,
        "reasons": eval_res.reasons,
    }
