"""Supervisor central: orçamento, lease, reconciliação de órfãs, monitor e gateway guard."""

from __future__ import annotations

import asyncio
import json
import re
import secrets
import subprocess
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

from aihub.colab_account import ColabAccountManager
from aihub.google_identity import GoogleIdentity
from aihub.backends.colab import ColabBackend, RemoteSessionInfo
from aihub.backends.local import LocalOllamaBackend
from aihub.budget import (
    BudgetEvaluation,
    INDICATIVE_GPU_RATES_CCU_H,
    ParsedUsage,
    check_preventive_stop,
    evaluate_budget_for_session,
    integrate_usage_interval,
    simulate_session_plan,
)
from aihub.providers.ollama import GatewayPolicyError
from aihub.providers.chat_stream import stream_chat
from aihub.settings import AppSettings, ModelEntry, sanitize_obj, sanitize_text
from aihub import content_guard, engines, hf_access, media as multimedia, preferences
from aihub.storage import HubStorage, format_local_time, to_utc_iso, utc_now


GPU_VRAM = {"T4": 15.0, "L4": 22.5, "G4": 95.0, "A100": 40.0, "H100": 80.0}
# RAM típica da VM, em GiB: padrão e com a opção High-RAM. Espelha MACHINES em web/shared.js.
GPU_RAM = {"T4": (12.7, 51.0), "L4": (53.0, 53.0), "G4": (176.0, 176.0), "A100": (83.5, 167.0), "H100": (234.0, 234.0)}


# Pausa entre pedidos quando o Colab está sem vaga, em segundos.
ALLOC_RETRY_PAUSE = 30.0
# O Colab às vezes recusa a GPU e, no pedido seguinte, responde só que está sem vaga.
# Tantas recusas seguidas indicam cota ou permissão da conta, e esperar não resolve.
MAX_REFUSALS = 4
# Numa espera longa outra máquina da conta pode gastar o saldo: confira de novo, em segundos.
BUDGET_RECHECK = 600.0


def refusal_kind(error: str) -> str:
    """Motivo passageiro da recusa: `full`, `busy` ou `refused`. Vazio quando não adianta repetir."""
    if re.search(r"HTTP 50[234]\b|timed out|Tempo limite esgotado", error):
        return "full"
    if "precondition failed" in error:
        return "busy"
    if re.search(r"rejected accelerator|quota or entitlement", error, re.I):
        return "refused"
    return ""


def span(seconds: float) -> str:
    minutes = int(seconds // 60)
    if minutes < 1:
        return f"{int(seconds)} s"
    hours, rest = divmod(minutes, 60)
    return " ".join([f"{hours} h"] * bool(hours) + [f"{rest} min"] * bool(rest or not hours))


def ram_problem(item: dict[str, Any], gpu: str, high_mem: bool) -> str:
    """Motivo pelo qual os pesos não cabem na RAM da máquina, ou texto vazio."""
    need, (standard, high) = item.get("min_ram_gib") or 0, GPU_RAM.get(gpu, GPU_RAM["T4"])
    if need <= (high if high_mem else standard):
        return ""
    if not high_mem and need <= high:
        return f"{item['name']} precisa de {need} GiB de RAM. Escolha High-RAM na memória da máquina {gpu}."
    return f"{item['name']} precisa de {need} GiB de RAM, mais do que a máquina {gpu} oferece. Escolha outra GPU."


class HubSupervisor:
    """Orquestra ciclo de vida de sessões, guard de CCUs, reconciliação e roteamento loopback."""

    def __init__(
        self,
        settings: AppSettings,
        storage: HubStorage | None = None,
        colab_backend: ColabBackend | None = None,
        local_backend: LocalOllamaBackend | None = None,
    ) -> None:
        self.settings = settings
        self.media = multimedia.catalog(settings)
        self.settings.ensure_directories()
        self.storage = storage or HubStorage(settings.storage.sqlite_path, settings.storage.logs_dir)
        self.colab = colab_backend or ColabBackend(settings)
        self.local = local_backend or LocalOllamaBackend(settings)
        self.ssh_tunnel = engines.SSHTunnel()
        self.google = GoogleIdentity(settings, open_browser=self._open_browser)
        self.account = ColabAccountManager(
            self.colab,
            has_active_sessions=lambda: bool(self.storage.get_active_managed_sessions()),
            on_account_change=self._on_account_change,
        )

        self.gateway_token = self._load_or_create_gateway_token()
        self._inference_lock = threading.Semaphore(max(1, settings.hub.max_concurrency))
        self._consecutive_monitor_failures = 0
        self._last_activity_monotonic = time.monotonic()
        self._active_inferences = 0
        # Gerações de imagem ou vídeo em andamento. Só a pessoa pode interrompê-las.
        self.generating = 0

        self._progress_lock = threading.Lock()
        self._cancel_requested = threading.Event()
        self._conn_started_monotonic: float | None = None
        self._vm_signal_monotonic: float | None = None
        self._conn_progress: dict[str, Any] = self._build_idle_progress()

    @property
    def account_ref(self) -> str | None:
        acct = getattr(self, "account", None)
        return acct.account_ref if acct else None

    def _on_account_change(self, account_ref: str | None) -> None:
        if account_ref:
            adopted = self.storage.claim_legacy_usage(account_ref)
            if adopted:
                self.storage.log_event("INFO", "account", f"{adopted} leituras antigas de CCU associadas à conta atual.")
        self.storage.log_event("INFO", "account", "Conta do Colab alterada." if account_ref else "Conta do Colab desconectada.")

    def is_adult_model(self, model_id: str | None) -> bool:
        if not model_id:
            return False
        item = self.media.get(model_id)
        if item is not None:
            return bool(item.get("adult"))
        entry = self.settings.get_model(model_id)
        return bool(entry and entry.adult)

    def adult_visible(self) -> bool:
        return preferences.adult_enabled(self.settings)

    def require_model_allowed(self, model_id: str | None) -> None:
        """Modelos uncensored: cadastro local com 18+ e, se houver, senha digitada há menos de 30 min."""
        if not self.is_adult_model(model_id):
            return
        if not self.adult_visible():
            raise ValueError(content_guard.REFUSAL_LOCKED)
        if not preferences.adult_unlocked(self.settings):
            raise ValueError(content_guard.REFUSAL_PASSWORD)

    def _build_idle_progress(self) -> dict[str, Any]:
        return {
            "state": "idle",  # idle | connecting | switching_model | connected | failed | cancelled
            "stage": "idle",
            "percent": 0.0,
            "detail": "Desconectado do Google Colab (0,00 CCU/h).",
            "eta_seconds": None,
            "elapsed_seconds": 0,
            "bytes_done": 0,
            "bytes_total": 0,
            "speed_mbps": 0.0,
            "session_name": None,
            "requested_gpu": None,
            "detected_gpu": None,
            "vram_total_mib": None,
            "vram_free_mib": None,
            "model_id": None,
            "transport": None,
            "steps": [],
            "last_result": None,
        }

    def _make_steps_template(self, gpu: str, model_id: str) -> list[dict[str, str]]:
        return [
            {"id": "preflight", "label": "1. Verificar saldo oficial de CCUs e gravar lease", "status": "pending"},
            {"id": "allocating_vm", "label": f"2. Alocar máquina remota ({gpu}) no Google Colab", "status": "pending"},
            {"id": "probing_hardware", "label": "3. Detectar GPU real, VRAM livre, RAM e disco", "status": "pending"},
            {"id": "installing_ollama", "label": "4. Configurar o motor de geração", "status": "pending"},
            {"id": "pulling_model", "label": f"5. Baixar pesos do modelo ({model_id}) na VM", "status": "pending"},
            {"id": "warming_vram", "label": "6. Preparar a sessão para uso", "status": "pending"},
        ]

    def _update_progress(
        self,
        *,
        state: str | None = None,
        stage: str | None = None,
        percent: float | None = None,
        detail: str | None = None,
        eta_seconds: int | None = -1,
        bytes_done: int | None = None,
        bytes_total: int | None = None,
        speed_mbps: float | None = None,
        active_step_id: str | None = None,
        mark_all_done: bool = False,
        mark_failed_step: bool = False,
        extra: dict[str, Any] | None = None,
    ) -> None:
        stage_order = ["preflight", "allocating_vm", "probing_hardware", "installing_ollama", "pulling_model", "warming_vram"]
        with self._progress_lock:
            if state is not None:
                self._conn_progress["state"] = state
            if stage is not None:
                self._conn_progress["stage"] = stage
            if percent is not None:
                self._conn_progress["percent"] = round(max(0.0, min(100.0, percent)), 1)
            if detail is not None:
                self._conn_progress["detail"] = detail
            if eta_seconds != -1:
                self._conn_progress["eta_seconds"] = eta_seconds
            if bytes_done is not None:
                self._conn_progress["bytes_done"] = bytes_done
            if bytes_total is not None:
                self._conn_progress["bytes_total"] = bytes_total
            if speed_mbps is not None:
                self._conn_progress["speed_mbps"] = speed_mbps
            if extra:
                self._conn_progress.update(extra)

            steps = self._conn_progress.get("steps") or []
            if mark_all_done:
                for st in steps:
                    st["status"] = "done"
            elif active_step_id and active_step_id in stage_order:
                target_idx = stage_order.index(active_step_id)
                for idx, st in enumerate(steps):
                    if idx < target_idx:
                        st["status"] = "done"
                    elif idx == target_idx:
                        st["status"] = "error" if mark_failed_step else "active"
                    else:
                        st["status"] = "pending"

    def get_connection_progress(self) -> dict[str, Any]:
        with self._progress_lock:
            snap = dict(self._conn_progress)
            snap["steps"] = [dict(s) for s in (self._conn_progress.get("steps") or [])]
            if self._conn_started_monotonic is not None and snap["state"] in ("connecting", "switching_model"):
                snap["elapsed_seconds"] = int(max(0.0, time.monotonic() - self._conn_started_monotonic))
                if self._vm_signal_monotonic is not None:
                    snap["signal_age_seconds"] = int(time.monotonic() - self._vm_signal_monotonic)
        # Uma recusa antiga deixa de representar o orçamento após reconciliação
        # ou quando o gasto sai da janela móvel. Preserve outros erros.
        result = snap.get("last_result") or {}
        reasons = result.get("reasons") or []
        if (snap["state"] == "failed" and snap["stage"] == "preflight"
                and result.get("blocked_by_budget") and len(reasons) == 1
                and reasons[0].startswith("Teto mensal do projeto atingido")
                and self.storage.get_cycle_consumed_ccu(account_ref=self.account_ref)
                < self.settings.budget.monthly_cap_ccu):
            snap = self._build_idle_progress()

        # Sincroniza com SQLite caso já exista uma sessão ativa real
        if snap["state"] == "idle":
            active = [s for s in self.storage.get_active_managed_sessions() if s.get("status") == "active"]
            if active:
                s0 = active[0]
                snap.update(
                    {
                        "state": "connected",
                        "stage": "ready",
                        "percent": 100.0,
                        "detail": f"Conectado à {s0.get('detected_gpu') or s0.get('requested_gpu')} ({s0.get('model_id')})",
                        "session_name": s0["session_name"],
                        "detected_gpu": s0.get("detected_gpu") or s0.get("requested_gpu"),
                        "vram_total_mib": s0.get("vram_total_mib"),
                        "vram_free_mib": s0.get("vram_free_mib"),
                        "model_id": s0.get("model_id"),
                        "transport": s0.get("transport"),
                    }
                )
        return sanitize_obj(snap)

    def note_vm_signal(self, machine: dict[str, int] | None = None) -> None:
        """A VM respondeu agora durante a preparação. `machine` traz o uso real de GPU e RAM."""
        with self._progress_lock:
            self._vm_signal_monotonic = time.monotonic()
            if machine:
                self._conn_progress["machine"] = machine

    def begin_switch(self, model_id: str) -> None:
        with self._progress_lock:
            self._conn_started_monotonic = time.monotonic()
            self._vm_signal_monotonic = None
        self._update_progress(state="switching_model", stage="pulling_model", percent=10.0,
                              detail=f"Iniciando a troca para {model_id}…", eta_seconds=None,
                              bytes_done=0, bytes_total=0, extra={"model_id": model_id, "machine": None})

    @staticmethod
    def _open_browser(url: str) -> bool:
        import webbrowser
        try:
            return bool(webbrowser.open(url))
        except Exception:
            return False

    def start_session_async(
        self,
        *,
        profile_name: str | None = None,
        gpu: str | None = None,
        model_id: str | None = None,
        high_mem: bool = False,
        custom_context_length: int | None = None,
        is_first_smoke: bool = False,
        wait_minutes: int | None = None,
    ) -> dict[str, Any]:
        with self._progress_lock:
            if self._conn_progress["state"] in ("connecting", "switching_model"):
                return {"ok": False, "error": "Já existe uma operação de conexão/download em andamento."}
            chosen_gpu = (gpu or "T4").upper()
            chosen_model = model_id or "qwen3.5:9b"
            # Evento novo por conexão: uma espera antiga cancelada continua cancelada.
            cancel = self._cancel_requested = threading.Event()
            self._conn_started_monotonic = time.monotonic()
            self._vm_signal_monotonic = None
            self._conn_progress = {
                **self._build_idle_progress(),
                "state": "connecting",
                "stage": "preflight",
                "percent": 3.0,
                "detail": "Consultando saldo oficial de CCUs e validando orçamento...",
                "eta_seconds": None,
                "requested_gpu": chosen_gpu,
                "model_id": chosen_model,
                "steps": self._make_steps_template(chosen_gpu, chosen_model),
            }
            self._conn_progress["steps"][0]["status"] = "active"

        def _worker() -> None:
            res = self.start_session(
                profile_name=profile_name,
                gpu=gpu,
                model_id=model_id,
                high_mem=high_mem,
                custom_context_length=custom_context_length,
                is_first_smoke=is_first_smoke,
                explicit_human_approval=True,
                install_and_pull_model=True,
                wait_minutes=self.settings.colab.gpu_wait_minutes if wait_minutes is None else wait_minutes,
            )
            if cancel is not self._cancel_requested:
                return  # outra conexão já começou; o andamento na tela é dela
            if not res.get("ok"):
                curr_stage = self._conn_progress.get("stage") or "allocating_vm"
                self._update_progress(
                    state="cancelled" if cancel.is_set() else "failed",
                    detail=res.get("error") or "; ".join(res.get("reasons") or ["Falha ao conectar."]),
                    eta_seconds=0,
                    active_step_id=curr_stage,
                    mark_failed_step=True,
                    extra={"last_result": res},
                )

        threading.Thread(target=_worker, name="aihub-connect-worker", daemon=True).start()
        return {"ok": True, "started_async": True, "progress": self.get_connection_progress()}

    def cancel_connection_and_stop(self) -> dict[str, Any]:
        """Sinaliza cancelamento imediato de uma conexão em andamento e libera eventual VM alocada."""
        self._cancel_requested.set()
        with self._progress_lock:
            sname = self._conn_progress.get("session_name")
        stop_res = self.stop_active_sessions(session_name=sname, reason="user_cancelled_connection")
        self._update_progress(
            state="cancelled",
            detail="Conexão cancelada pelo usuário; qualquer VM alocada foi liberada.",
            eta_seconds=0,
        )
        return stop_res

    def _load_or_create_gateway_token(self) -> str:
        token_file = self.settings.storage.state_dir / "gateway_session.token"
        if token_file.exists():
            existing = token_file.read_text(encoding="utf-8").strip()
            if len(existing) >= 24:
                return existing
        tok = secrets.token_urlsafe(32)
        token_file.write_text(tok, encoding="utf-8")
        return tok

    # --- Saldo e Amostragem ---

    def refresh_usage(self, session_name: str | None = None) -> dict[str, Any]:
        """Consulta `colab usage` + `colab sessions` (sem alocar VM) e integra no SQLite."""
        parsed: ParsedUsage = self.colab.fetch_usage()
        ok_sess, remote_sessions, _ = self.colab.list_sessions()
        managed_active = self.storage.get_active_managed_sessions()
        managed_names = {s["session_name"] for s in managed_active}

        if ok_sess:
            managed_remote_count = sum(1 for rs in remote_sessions if rs.name in managed_names)
            external_remote_count = sum(1 for rs in remote_sessions if rs.name not in managed_names)
        else:
            managed_remote_count = len(managed_active)
            external_remote_count = 0

        if not parsed.ok:
            self._consecutive_monitor_failures += 1
            self.storage.record_usage_sample(
                account_ref=self.account_ref,
                source="error",
                metric_kind="missing",
                balance_ccu=None,
                rate_ccu_per_hour=None,
                active_assignments=len(remote_sessions) if ok_sess else None,
                managed_sessions_count=managed_remote_count,
                external_sessions_count=external_remote_count,
                session_name=session_name,
                raw_excerpt=parsed.error_message or parsed.raw_excerpt,
            )
            self.storage.log_event(
                "WARNING",
                "budget",
                f"Falha ao consultar saldo oficial ({parsed.error_code}): {parsed.error_message}",
                session_name=session_name,
            )
            return {
                "ok": False,
                "error_code": parsed.error_code,
                "error_message": parsed.error_message,
                "consecutive_failures": self._consecutive_monitor_failures,
                "remote_sessions": [rs.__dict__ for rs in remote_sessions] if ok_sess else [],
            }

        self._consecutive_monitor_failures = 0
        prev = self.storage.get_latest_usage_sample(valid_only=True, account_ref=self.account_ref)
        prev_bal = Decimal(prev["balance_ccu"]) if (prev and prev.get("balance_ccu") is not None) else None
        prev_dt = (
            datetime.fromisoformat(prev["sampled_at_utc"].replace("Z", "+00:00"))
            if (prev and prev.get("sampled_at_utc"))
            else None
        )

        now_dt = parsed.sampled_at_utc
        integ = integrate_usage_interval(
            prev_balance=prev_bal,
            prev_time_utc=prev_dt,
            curr_balance=parsed.balance_ccu,
            curr_rate_ccu_per_hour=parsed.rate_ccu_per_hour,
            curr_time_utc=now_dt,
        )

        total_assign = parsed.active_assignments if parsed.active_assignments is not None else (
            len(remote_sessions) if ok_sess else 0
        )
        ext_count = max(0, total_assign - managed_remote_count)

        # O saldo pertence à conta inteira. Após uma lacuna maior que uma
        # sessão, duas leituras ociosas não demonstram uso pelo projeto.
        # Mantenha o saldo oficial e a diferença na auditoria, sem presumir
        # expiração nem dispensar a reserva ou os limites das sessões.
        if (prev and prev_dt and self.account_ref and prev["account_ref"] == self.account_ref
                and prev["source"] == parsed.source == "colab_cli"
                and now_dt - prev_dt > timedelta(minutes=self.settings.budget.session_max_minutes)
                and integ.delta_balance_ccu is not None and integ.delta_balance_ccu > 0
                and not session_name and not prev["session_name"] and not managed_active
                and ok_sess and not remote_sessions and parsed.active_assignments == 0
                and prev["active_assignments"] == prev["managed_sessions_count"] == prev["external_sessions_count"] == 0
                and parsed.rate_ccu_per_hour == 0 and prev["rate_ccu_per_hour"] is not None
                and Decimal(prev["rate_ccu_per_hour"]) == 0
                and not self.colab.list_unresolved_leases()
                and not self.storage.has_colab_activity_since(prev)):
            integ.metric_kind = "unattributed"
            integ.delta_balance_ccu = None

        self.storage.record_usage_sample(
            account_ref=self.account_ref,
            source="colab_cli",
            metric_kind=integ.metric_kind,
            balance_ccu=parsed.balance_ccu,
            rate_ccu_per_hour=parsed.rate_ccu_per_hour,
            active_assignments=total_assign,
            managed_sessions_count=managed_remote_count,
            external_sessions_count=ext_count,
            delta_balance_ccu=integ.delta_balance_ccu,
            estimated_interval_ccu=integ.estimated_interval_ccu,
            discrepancy_ccu=integ.discrepancy_ccu,
            session_name=session_name,
            raw_excerpt=parsed.raw_excerpt,
            sampled_at=now_dt,
        )

        # Atualiza consumo estimado da sessão gerenciada ativa, se houver
        if session_name and integ.estimated_interval_ccu > Decimal("0"):
            sess = self.storage.get_session(session_name)
            if sess:
                curr_est = Decimal(str(sess.get("estimated_ccu") or "0")) + integ.estimated_interval_ccu
                attr = "estimated_with_external_vms" if ext_count > 0 else "measured"
                self.storage.upsert_session(
                    {
                        "session_name": session_name,
                        "estimated_ccu": curr_est.quantize(Decimal("0.0001")),
                        "attribution_kind": attr,
                    }
                )

        return {
            "ok": True,
            "source": "colab_cli",
            "sampled_at_utc": to_utc_iso(now_dt),
            "sampled_at_local": format_local_time(to_utc_iso(now_dt), self.settings.hub.timezone_display),
            "balance_ccu": str(parsed.balance_ccu),
            "rate_ccu_per_hour": str(parsed.rate_ccu_per_hour) if parsed.rate_ccu_per_hour is not None else None,
            "active_assignments": total_assign,
            "managed_sessions_count": managed_remote_count,
            "external_sessions_count": ext_count,
            "metric_kind": integ.metric_kind,
            "unattributed_ccu": str(integ.discrepancy_ccu) if integ.metric_kind == "unattributed" else None,
            "delta_balance_ccu": str(integ.delta_balance_ccu) if integ.delta_balance_ccu is not None else None,
            "estimated_interval_ccu": str(integ.estimated_interval_ccu),
            "remote_sessions": [rs.__dict__ for rs in remote_sessions] if ok_sess else [],
        }

    def record_manual_usage(self, balance_ccu: Decimal, rate_ccu_per_hour: Decimal | None = None) -> dict[str, Any]:
        """Modo conservador manual caso `colab usage` esteja indisponível."""
        now_dt = utc_now()
        self.storage.record_usage_sample(
            account_ref=self.account_ref,
            source="manual",
            metric_kind="estimated",
            balance_ccu=balance_ccu,
            rate_ccu_per_hour=rate_ccu_per_hour,
            active_assignments=None,
            raw_excerpt="Entrada manual em modo conservador",
            sampled_at=now_dt,
        )
        self.storage.log_event(
            "INFO",
            "budget",
            f"Saldo manual registrado em modo conservador: {balance_ccu} CCU (taxa={rate_ccu_per_hour})",
        )
        return {
            "ok": True,
            "source": "manual",
            "sampled_at_utc": to_utc_iso(now_dt),
            "balance_ccu": str(balance_ccu),
            "rate_ccu_per_hour": str(rate_ccu_per_hour) if rate_ccu_per_hour is not None else None,
        }

    def get_budget_status(self, is_first_smoke: bool = False) -> dict[str, Any]:
        """Retorna visão consolidada de saldo, reserva, consumo do ciclo e limites."""
        latest = self.storage.get_latest_usage_sample(valid_only=True, account_ref=self.account_ref)
        bal = Decimal(latest["balance_ccu"]) if (latest and latest.get("balance_ccu") is not None) else None
        rate = (
            Decimal(latest["rate_ccu_per_hour"])
            if (latest and latest.get("rate_ccu_per_hour") is not None)
            else None
        )
        age_sec: float | None = None
        if latest and latest.get("sampled_at_utc"):
            sampled_dt = datetime.fromisoformat(latest["sampled_at_utc"].replace("Z", "+00:00"))
            age_sec = max(0.0, (utc_now() - sampled_dt).total_seconds())

        managed = self.storage.get_active_managed_sessions()
        cycle_consumed = self.storage.get_cycle_consumed_ccu(account_ref=self.account_ref)
        total_assign = latest.get("active_assignments") if latest else None

        ev: BudgetEvaluation = evaluate_budget_for_session(
            policy=self.settings.budget,
            observed_balance_ccu=bal,
            observed_rate_ccu_per_hour=rate,
            sample_age_seconds=age_sec,
            managed_active_sessions=len(managed),
            total_active_assignments=total_assign,
            cycle_consumed_ccu=cycle_consumed,
            is_first_smoke=is_first_smoke,
            explicit_human_approval=True,
            starting_new_session=False,
        )

        freshness = "ausente"
        if latest:
            freshness = "desatualizado" if (age_sec is not None and age_sec > 600) else "atualizado"

        return {
            "source": latest["source"] if latest else "none",
            "freshness": freshness,
            "sampled_at_utc": latest["sampled_at_utc"] if latest else None,
            "sampled_at_local": (
                format_local_time(latest["sampled_at_utc"], self.settings.hub.timezone_display)
                if latest
                else "-"
            ),
            "sample_age_seconds": round(age_sec, 1) if age_sec is not None else None,
            "observed_balance_ccu": str(bal) if bal is not None else None,
            "observed_rate_ccu_per_hour": str(rate) if rate is not None else None,
            "rate_is_known": ev.rate_is_known,
            "reserve_ccu": str(ev.reserve_ccu),
            "shutdown_margin_ccu": str(ev.shutdown_margin_ccu),
            "usable_balance_ccu": str(ev.usable_balance_ccu),
            "monthly_cap_ccu": str(self.settings.budget.monthly_cap_ccu),
            "cycle_consumed_ccu": str(cycle_consumed.quantize(Decimal("0.0001"))),
            "cycle_remaining_ccu": str(ev.cycle_remaining_ccu),
            "session_cap_ccu": str(ev.session_cap_ccu),
            "estimated_available_minutes": (
                str(ev.estimated_available_minutes) if ev.estimated_available_minutes is not None else None
            ),
            "max_session_minutes": ev.max_session_minutes,
            "external_vms_detected": ev.external_vms_detected,
            "active_managed_sessions": [s["session_name"] for s in managed],
            "warnings": ev.warnings,
            "daily_series": self.storage.get_daily_consumption_series(),
        }

    def plan_session(
        self,
        *,
        profile_name: str | None = None,
        gpu: str | None = None,
        model_id: str | None = None,
        duration_minutes: int = 60,
        is_first_smoke: bool = False,
        high_mem: bool = False,
    ) -> dict[str, Any]:
        """Simula sessão e valida compatibilidade modelo × VRAM sem alocar GPU."""
        prof_key = profile_name or self.settings.colab.default_profile
        prof = self.settings.profiles.get(prof_key)
        chosen_gpu = (gpu or (prof.preferred_gpus[0] if prof else "T4")).upper()
        chosen_model_id = model_id or (prof.preferred_models[0] if prof else "qwen3.5:9b")
        model_entry: ModelEntry | None = self.settings.get_model(chosen_model_id)

        latest = self.storage.get_latest_usage_sample(valid_only=True, account_ref=self.account_ref)
        bal = Decimal(latest["balance_ccu"]) if (latest and latest.get("balance_ccu") is not None) else None
        rate = (
            Decimal(latest["rate_ccu_per_hour"])
            if (latest and latest.get("rate_ccu_per_hour") is not None)
            else None
        )
        cycle_consumed = self.storage.get_cycle_consumed_ccu(account_ref=self.account_ref)

        sim = simulate_session_plan(
            policy=self.settings.budget,
            gpu=chosen_gpu,
            duration_minutes=duration_minutes,
            observed_balance_ccu=bal,
            observed_rate_ccu_per_hour=rate,
            cycle_consumed_ccu=cycle_consumed,
            is_first_smoke=is_first_smoke,
        )

        approx_gpu_vram_gib = GPU_VRAM.get(chosen_gpu, 15.0)
        model_compatible = True
        model_notes: list[str] = []
        if chosen_model_id in self.media:
            item = self.media[chosen_model_id]
            model_compatible = item["min_free_vram_gib"] <= approx_gpu_vram_gib
            if not model_compatible:
                model_notes.append(f"Escolha uma GPU com pelo menos {item['min_free_vram_gib']} GiB livres.")
            problem = ram_problem(item, chosen_gpu, high_mem)
            if problem:
                model_compatible = False
                model_notes.append(problem)
            if item.get("gated"):
                model_notes.append("Requer acesso no Hugging Face. O Studio confere token e licença antes de alocar a GPU.")
        elif model_entry:
            if chosen_gpu not in model_entry.compatible_gpus or model_entry.min_free_vram_gib > approx_gpu_vram_gib:
                model_compatible = False
                model_notes.append(
                    f"Modelo '{chosen_model_id}' exige ~{model_entry.min_free_vram_gib} GiB livres "
                    f"(estimativa típica {chosen_gpu}: ~{approx_gpu_vram_gib} GiB; VRAM real só é confirmada após probe)."
                )
        else:
            model_compatible = False
            model_notes.append(f"Modelo '{chosen_model_id}' não consta no catálogo verificado config/models.yaml.")

        sim.update(
            {
                "profile": prof_key,
                "model_id": chosen_model_id,
                "context_length": prof.context_length if prof else 8192,
                "max_output_tokens": prof.max_output_tokens if prof else 2048,
                "model_compatible_estimate": model_compatible,
                "model_notes": model_notes,
                "viable": bool(sim["viable"] and model_compatible),
                "gpu_wait_minutes": self.settings.colab.gpu_wait_minutes,
            }
        )
        return sim

    # --- Reconciliação de Sessões Órfãs / Pós-Reinício ---

    def reconcile_orphan_sessions(self, auto_stop_expired: bool = True) -> dict[str, Any]:
        """Reconcilia leases em disco com `colab sessions` após queda ou reinício do PC."""
        unresolved = self.colab.list_unresolved_leases()
        ok_list, remote_sessions, err = self.colab.list_sessions()
        actions: list[str] = []

        if not ok_list:
            return {"ok": False, "error": err, "actions": actions}

        remote_by_name = {r.name: r for r in remote_sessions}
        remote_by_ep = {r.endpoint: r for r in remote_sessions}

        for lease in unresolved:
            sname = lease["session_name"]
            ep = lease.get("endpoint", "")
            still_up = (sname in remote_by_name) or (bool(ep) and ep in remote_by_ep)
            if not still_up:
                self.colab.write_lease(sname, {**lease, "status": "stopped", "stopped_at_utc": to_utc_iso()})
                self.storage.upsert_session({"session_name": sname, "status": "stopped", "stopped_at_utc": to_utc_iso()})
                actions.append(f"Lease '{sname}' reconciliado como encerrado (ausente no servidor).")
                continue

            exp_iso = lease.get("lease_expires_at_utc")
            expired = False
            if exp_iso:
                exp_dt = datetime.fromisoformat(exp_iso.replace("Z", "+00:00"))
                expired = utc_now() >= exp_dt

            if auto_stop_expired and (expired or lease.get("status") in ("stopping", "unknown")):
                ok_stop, msg = self.colab.stop_managed_session(sname, reason="orphan_reconciliation")
                self.storage.upsert_session(
                    {
                        "session_name": sname,
                        "status": "stopped" if ok_stop else "unknown",
                        "stopped_at_utc": to_utc_iso() if ok_stop else None,
                        "stop_reason": "orphan_reconciliation",
                    }
                )
                actions.append(f"Encerramento de sessão órfã/expirada '{sname}': {msg}")

        return {"ok": True, "actions": actions, "remote_sessions": [r.__dict__ for r in remote_sessions]}

    # --- Ciclo de Vida Completo da Sessão Colab ---

    def _probe_media_hardware(self, name: str, script: Path, expires: str) -> str:
        # A primeira chamada ao kernel pode expirar mesmo com a GPU já alocada.
        # Repete somente a inspeção, nunca a alocação nem o download.
        deadline = datetime.fromisoformat(expires.replace("Z", "+00:00"))
        for attempt, limit in enumerate((30, 65)):
            remaining = (deadline - utc_now()).total_seconds()
            if self._cancel_requested.is_set() or remaining < 70:
                raise RuntimeError("Inspeção interrompida por cancelamento ou prazo insuficiente.")
            lease = self.colab.read_lease(name) or {}
            if lease.get("status") != "active":
                raise RuntimeError("A sessão não está mais ativa para inspecionar a GPU.")
            if attempt:
                self._update_progress(detail="A GPU foi alocada. Aguardando o kernel do Colab na mesma sessão…",
                                      percent=29, eta_seconds=None)
            try:
                ok, output, _ = self.colab.exec_script(name, script, timeout=min(limit, remaining - 60))
            except subprocess.TimeoutExpired:
                continue
            if ok:
                for line in reversed(output.splitlines()):
                    try:
                        doc = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(doc, dict) and "gpus" in doc:
                        if not doc["gpus"]:
                            raise RuntimeError("O Colab não detectou uma GPU NVIDIA na sessão alocada.")
                        return line
        raise RuntimeError("A GPU foi alocada, mas o kernel do Colab não confirmou o hardware após duas consultas. O download não começou.")

    def start_session(
        self,
        *,
        profile_name: str | None = None,
        gpu: str | None = None,
        model_id: str | None = None,
        high_mem: bool = False,
        custom_context_length: int | None = None,
        session_id_suffix: str | None = None,
        is_first_smoke: bool = False,
        explicit_human_approval: bool = False,
        install_and_pull_model: bool = True,
        wait_minutes: int = 0,
    ) -> dict[str, Any]:
        """Executa preflight de orçamento, aloca VM Colab, roda probe.py, sobe motor e transporte.

        `wait_minutes`: por quanto tempo insistir quando o Colab está sem vaga para a GPU.
        """
        cancel = self._cancel_requested
        self.reconcile_orphan_sessions(auto_stop_expired=True)
        prof_key = profile_name or self.settings.colab.default_profile
        prof = self.settings.profiles.get(prof_key)
        chosen_gpu = (gpu or (prof.preferred_gpus[0] if prof else "T4")).upper()
        chosen_model = model_id or (prof.preferred_models[0] if prof else "qwen3.5:9b")

        if ":cloud" in chosen_model.lower():
            return {"ok": False, "error": "Modelos ':cloud' são estritamente proibidos."}

        item = self.media.get(chosen_model)
        if not item and not self.settings.get_model(chosen_model):
            return {"ok": False, "error": "Modelo fora do catálogo."}
        try:
            self.require_model_allowed(chosen_model)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        # Padrão do Studio: só máquinas do Colab pagas com CCUs da conta logada.
        # Sem conta ou sem saldo, não conecta (o Colab só permite SSH com saldo positivo).
        if self.account.snapshot()["state"] in ("signed_out", "pending"):
            return {"ok": False, "error": "Entre na sua conta do Colab (botão Entrar no Colab) antes de conectar."}
        if item and item["min_free_vram_gib"] > GPU_VRAM.get(chosen_gpu, 0):
            return {"ok": False, "error": "Escolha uma GPU com mais VRAM para este modelo."}
        if item and ram_problem(item, chosen_gpu, high_mem):
            return {"ok": False, "error": ram_problem(item, chosen_gpu, high_mem)}
        # Modelos gated: confirma token e licença no PC antes de qualquer CCU.
        try:
            hf_access.require_access(self.settings, item)
        except RuntimeError as exc:
            return {"ok": False, "error": str(exc)}

        with self._progress_lock:
            if not self._conn_progress.get("steps"):
                self._conn_started_monotonic = time.monotonic()
                self._conn_progress["steps"] = self._make_steps_template(chosen_gpu, chosen_model)

        self._update_progress(
            state="connecting",
            stage="preflight",
            percent=6.0,
            detail="Verificando saldo oficial de CCUs e sessões ativas no Google Colab...",
            eta_seconds=90,
            active_step_id="preflight",
            extra={"requested_gpu": chosen_gpu, "model_id": chosen_model},
        )

        def _check_budget():
            usage_res = self.refresh_usage()

            latest = self.storage.get_latest_usage_sample(valid_only=True, account_ref=self.account_ref)
            bal = Decimal(latest["balance_ccu"]) if (latest and latest.get("balance_ccu") is not None) else None
            rate = (
                Decimal(latest["rate_ccu_per_hour"])
                if (latest and latest.get("rate_ccu_per_hour") is not None)
                else None
            )
            age_sec = 0.0 if usage_res.get("ok") else 9999.0
            managed_active = [s for s in self.storage.get_active_managed_sessions() if s.get("status") == "active"]
            cycle_consumed = self.storage.get_cycle_consumed_ccu(account_ref=self.account_ref)

            hint_rate = INDICATIVE_GPU_RATES_CCU_H.get(chosen_gpu)
            return usage_res, bal, evaluate_budget_for_session(
                policy=self.settings.budget,
                observed_balance_ccu=bal,
                observed_rate_ccu_per_hour=rate,
                sample_age_seconds=age_sec,
                managed_active_sessions=len(managed_active),
                total_active_assignments=usage_res.get("active_assignments"),
                cycle_consumed_ccu=cycle_consumed,
                is_first_smoke=is_first_smoke,
                explicit_human_approval=explicit_human_approval,
                expected_gpu_rate_hint=hint_rate,
                starting_new_session=True,
            )

        _, bal, ev = _check_budget()

        if not ev.allowed:
            self.storage.log_event(
                "WARNING",
                "session",
                f"Preflight bloqueou início de sessão ({chosen_gpu}/{chosen_model}): {'; '.join(ev.reasons)}",
            )
            return {
                "ok": False,
                "blocked_by_budget": True,
                "requires_human_approval": ev.requires_human_approval,
                "reasons": ev.reasons,
                "warnings": ev.warnings,
            }

        # Toda tentativa precisa de um registro próprio, inclusive no teste curto.
        suffix = session_id_suffix or (("smoke-" if is_first_smoke else "") + uuid.uuid4().hex[:8])
        session_name = f"{self.settings.colab.session_prefix}-{suffix}"
        if self.storage.get_session(session_name):
            return {"ok": False, "error": "Nome de sessão já usado. Escolha um nome exclusivo."}
        setup_t0 = time.monotonic()
        initial_lease_expires_iso = to_utc_iso(utc_now() + timedelta(minutes=max(5, ev.max_session_minutes)))

        self.storage.upsert_session(
            {
                "session_name": session_name,
                "profile": prof_key,
                "backend": "colab",
                "requested_gpu": chosen_gpu,
                "model_id": chosen_model,
                "engine": "diffusers" if item else "ollama",
                "status": "leased",
                "lease_expires_at_utc": initial_lease_expires_iso,
                "initial_balance_ccu": bal,
                "session_cap_ccu": ev.session_cap_ccu,
                "attribution_kind": ev.attribution_kind,
            }
        )

        self._update_progress(
            stage="allocating_vm",
            percent=14.0,
            detail=f"Solicitando máquina remota {chosen_gpu}" + (" (High-RAM)" if high_mem else "") + " ao Google Colab...",
            eta_seconds=None,
            active_step_id="allocating_vm",
            extra={"session_name": session_name},
        )

        # O Colab não informa o andamento da alocação: mostre só o tempo real de espera.
        stop_alloc_hb = threading.Event()
        attempts = 1
        alloc_t0 = time.monotonic()

        wait_reason = f"Sem vaga para a {chosen_gpu} no Colab."

        def _waited() -> str:
            return span(time.monotonic() - alloc_t0)

        def _others(sessions: list[Any]) -> str:
            return ", ".join(sorted({s.hardware or "GPU" for s in sessions}))

        def _alloc_hb() -> None:
            while not stop_alloc_hb.wait(1.2) and not cancel.is_set():
                self._update_progress(
                    detail=f"Aguardando o Google Colab entregar a GPU {chosen_gpu} há {_waited()}. O Colab não informa previsão."
                    if attempts == 1 else
                    f"{wait_reason} Tentativa {attempts}, há {_waited()}. "
                    f"O Studio tenta por até {span(wait_minutes * 60)}."
                    + ("" if others else " A espera não gasta CCUs."),
                )

        alloc_thr = threading.Thread(target=_alloc_hb, daemon=True)
        alloc_thr.start()
        uncertain_vm = False
        refusals, kind, others, blocked = 0, "", "", None
        budget_t = time.monotonic()
        try:
            listed, sessions_before, _ = self.colab.list_sessions() if wait_minutes else (False, [], "")
            known_vms, others = {s.endpoint for s in sessions_before}, _others(sessions_before)
            while True:
                created_ok, remote_info, err_msg = self.colab.create_session(
                    session_name=session_name,
                    gpu=chosen_gpu,
                    max_minutes=ev.max_session_minutes,
                    profile=prof_key,
                    session_cap_ccu=str(ev.session_cap_ccu),
                    high_mem=high_mem,
                )
                kind = "" if created_ok else refusal_kind(err_msg)
                refusals = refusals + 1 if kind == "refused" else 0
                if not kind or not listed or refusals >= MAX_REFUSALS:
                    break
                # Só pede de novo depois de confirmar que o pedido anterior não ligou uma máquina.
                confirmed = False
                while not confirmed:
                    elapsed = time.monotonic() - alloc_t0
                    pause = ALLOC_RETRY_PAUSE * (1 if elapsed < 1800 else 2)
                    if elapsed + pause >= wait_minutes * 60 or cancel.wait(pause):
                        break
                    confirmed, sessions_now, _ = self.colab.list_sessions()
                    if confirmed and time.monotonic() - budget_t > BUDGET_RECHECK:
                        usage_now, _, ev_now = _check_budget()
                        # Sem leitura de saldo confiável, espera sem pedir máquina.
                        confirmed = bool(usage_now.get("ok"))
                        if confirmed:
                            budget_t = time.monotonic()
                            if not ev_now.allowed:
                                blocked = ev_now
                                break
                            ev = ev_now
                if cancel.is_set() or blocked or not confirmed:
                    break
                if kind == "full" and any(
                        s.endpoint not in known_vms and chosen_gpu in s.hardware.upper() for s in sessions_now):
                    uncertain_vm = True
                    break
                # As outras recusas são definitivas: máquina nova na lista é de outro programa da conta.
                known_vms |= {s.endpoint for s in sessions_now}
                others = _others(sessions_now)
                wait_reason = {
                    "full": f"Sem vaga para a {chosen_gpu} no Colab.",
                    "busy": (f"Outra máquina está ligada na sua conta ({others}), e o Colab recusou a {chosen_gpu}. "
                             "Desligue a outra se não estiver em uso.") if others else
                            f"O Colab recusou a {chosen_gpu} por um limite temporário da conta.",
                    "refused": f"O Colab recusou a {chosen_gpu}. Pode ser passageiro.",
                }[kind]
                attempts += 1
                # O prazo da sessão conta a partir do pedido atendido, não do começo da espera.
                initial_lease_expires_iso = to_utc_iso(utc_now() + timedelta(minutes=max(5, ev.max_session_minutes)))
                self.storage.upsert_session({"session_name": session_name, "started_at_utc": to_utc_iso(),
                                             "lease_expires_at_utc": initial_lease_expires_iso,
                                             "session_cap_ccu": ev.session_cap_ccu})
        except Exception as exc:
            created_ok, remote_info, err_msg = False, None, sanitize_text(str(exc))
        finally:
            stop_alloc_hb.set()
            alloc_thr.join(timeout=1.0)

        if created_ok and attempts > 1:
            setup_t0 = time.monotonic()  # A espera não conta como preparo.

        if cancel.is_set():
            if created_ok:
                self.colab.stop_managed_session(session_name, reason="user_cancelled_connection")
            self.storage.upsert_session({"session_name": session_name, "status": "stopped", "stop_reason": "user_cancelled"})
            return {"ok": False, "error": "Conexão cancelada pelo usuário."}

        if not created_ok:
            self.storage.upsert_session(
                {"session_name": session_name, "status": "failed", "stop_reason": err_msg[:300]}
            )
            self.storage.log_event("ERROR", "session", f"Falha ao alocar {chosen_gpu}: {err_msg}", session_name)

            fallback_hierarchy = {"H100": ["A100", "L4", "T4"], "A100": ["L4", "T4"], "G4": ["L4", "T4"], "L4": ["T4"], "T4": []}
            suggested_gpus = fallback_hierarchy.get(chosen_gpu, ["T4"])
            is_entitlement_err = kind == "refused"
            tries = f" após {attempts} tentativas em {_waited()}" if attempts > 1 else ""
            if blocked:
                suggested_gpus = []
                pt_reason = "O Studio parou de esperar pela GPU. " + " ".join(blocked.reasons)
            elif uncertain_vm:
                suggested_gpus = []
                pt_reason = (f"Apareceu no Colab uma {chosen_gpu} que o Studio não reconhece. Ele parou de tentar para não "
                             "ligar duas máquinas. Confira as sessões em colab.research.google.com antes de conectar de novo.")
            elif is_entitlement_err:
                pt_reason = f"O Colab recusou a GPU {chosen_gpu} por cota ou permissão da conta{tries}."
            elif kind == "busy":
                suggested_gpus = []  # As outras GPUs recebem a mesma recusa.
                pt_reason = (f"Outra máquina está ligada na sua conta do Colab ({others}), e ele recusou a {chosen_gpu}{tries}. "
                             "Desligue a outra máquina e conecte de novo.") if others else (
                             f"O Colab recusou a {chosen_gpu}{tries}. Pode haver outra máquina ligada na sua conta ou um "
                             "limite temporário. Confira as sessões em colab.research.google.com.")
            elif kind == "full":
                pt_reason = (f"O Colab está sem vaga para a {chosen_gpu}" + (" (HTTP 503)" if "503" in err_msg else "")
                             + tries + ". Tente mais tarde ou escolha outra GPU.")
            else:
                pt_reason = f"Falha ao solicitar a GPU {chosen_gpu} ao Colab. Confira a conexão e a disponibilidade."
            alts: list[dict[str, Any]] = []
            if chosen_gpu == "A100" and high_mem and not is_entitlement_err:
                suggested_gpus = ["A100", *suggested_gpus]
            chat_defaults = {"A100": "qwen3-coder:30b", "L4": "qwen3.8:27b", "T4": "qwen3.5:9b"}
            for g in suggested_gpus:
                if item and item["min_free_vram_gib"] > GPU_VRAM[g]:
                    continue
                # Sugere High-RAM quando só ela comporta os pesos.
                high = bool(item and ram_problem(item, g, False))
                if high and ram_problem(item, g, True):
                    continue
                alternative = chosen_model if item else chat_defaults[g]
                label = item["name"] if item else alternative
                alts.append({"gpu": g, "model_id": alternative, "high_mem": high,
                             "context_length": 16384,
                             "label": f"NVIDIA {g} · {'High-RAM' if high or g == 'L4' else 'RAM padrão'} · {label}"})

            return {
                "ok": False,
                "error_code": "gpu_rejected_by_colab" if is_entitlement_err else "allocation_failed",
                "requested_gpu": chosen_gpu,
                "session_name": session_name,
                "error": pt_reason,
                "raw_cli_error": err_msg,
                "suggested_alternatives": alts,
            }

        try:
            # Fase C: Probe real de GPU/VRAM/RAM/Disco dentro da VM
            self._update_progress(
                stage="probing_hardware",
                percent=27.0,
                detail=f"Máquina '{session_name}' alocada! Inspecionando placa de vídeo, VRAM e disco...",
                eta_seconds=None,
                active_step_id="probing_hardware",
            )
            probe_script = self.settings.root_dir / "colab" / "probe.py"
            hardware_doc: dict[str, Any] = {}
            detected_gpu = remote_info.hardware if remote_info else chosen_gpu
            vram_total_mib: int | None = None
            vram_free_mib: int | None = None
            ram_total_mib: int | None = None
            disk_free_gib: float | None = None

            if probe_script.exists():
                if item:
                    probe_out = self._probe_media_hardware(session_name, probe_script, initial_lease_expires_iso)
                    ok_probe = True
                else:
                    ok_probe, probe_out, _ = self.colab.exec_script(session_name, probe_script, timeout=90.0)
                if ok_probe:
                    for line in reversed(probe_out.splitlines()):
                        line_s = line.strip()
                        if line_s.startswith("{") and line_s.endswith("}"):
                            try:
                                hardware_doc = json.loads(line_s)
                                gpus_found = hardware_doc.get("gpus") or []
                                if gpus_found:
                                    detected_gpu = gpus_found[0].get("name", detected_gpu)
                                    vram_total_mib = int(gpus_found[0].get("memory_total_mib", 0))
                                    vram_free_mib = int(gpus_found[0].get("memory_free_mib", 0))
                                ram_total_mib = hardware_doc.get("ram_total_mib")
                                disk_free_gib = hardware_doc.get("disk_free_gib")
                                break
                            except Exception:
                                pass

            vram_label = f"{round((vram_free_mib or 0)/1024, 1)} GiB livres" if vram_free_mib else "detectada"
            self._update_progress(
                percent=32.0,
                detail=f"GPU confirmada: {detected_gpu} ({vram_label}). Preparando o motor...",
                extra={
                    "detected_gpu": detected_gpu,
                    "vram_total_mib": vram_total_mib,
                    "vram_free_mib": vram_free_mib,
                },
            )

            # Ajusta modelo automaticamente caso a VRAM livre real seja menor que o mínimo exigido pelo modelo
            model_spec = self.settings.get_model(chosen_model)
            if vram_free_mib and model_spec:
                free_gib = vram_free_mib / 1024.0
                if free_gib < model_spec.min_free_vram_gib:
                    fallback = next(
                        (
                            m
                            for m in self.settings.models
                            if m.min_free_vram_gib <= free_gib and m.supports_tools
                        ),
                        None,
                    )
                    if fallback:
                        self.storage.log_event(
                            "WARNING",
                            "model",
                            f"VRAM livre real ({free_gib:.1f} GiB) insuficiente para {chosen_model}; ajustando para {fallback.id}.",
                            session_name,
                        )
                        chosen_model = fallback.id
                        self._update_progress(extra={"model_id": chosen_model})

            ctx_len = int(custom_context_length) if custom_context_length else (prof.context_length if prof else 16384)
            transport = "none"
            if item:
                if not install_and_pull_model or not vram_free_mib or vram_free_mib < item["min_free_vram_gib"] * 1024:
                    raise RuntimeError("Não foi possível confirmar VRAM suficiente para este modelo.")
                self._update_progress(stage="installing_ollama", percent=34, active_step_id="installing_ollama",
                                      detail="Preparando o ambiente de mídia na GPU…")
                multimedia.prepare(self, session_name, item, initial_lease_expires_iso)
                current = self.storage.get_session(session_name)
                if not current or current.get("status") != "leased":
                    return {"ok": False, "session_name": session_name, "error": "Sessão encerrada durante a preparação."}
                if cancel.is_set():
                    raise RuntimeError("Preparação cancelada.")
                transport = "colab_exec"
            elif install_and_pull_model:
                install_script = self.settings.root_dir / "colab" / "install_engine.py"
                if install_script.exists():
                    self._update_progress(
                        stage="installing_ollama",
                        percent=33.0,
                        detail="Instalando e iniciando servidor Ollama em loopback na máquina remota...",
                        active_step_id="installing_ollama",
                    )

                    def _on_vm_progress(pdoc: dict[str, Any]) -> None:
                        self.note_vm_signal()
                        st_id = str(pdoc.get("stage") or "pulling_model")
                        self._update_progress(
                            stage=st_id,
                            percent=float(pdoc.get("percent", 45.0)),
                            detail=str(pdoc.get("detail") or "Preparando modelo..."),
                            eta_seconds=pdoc.get("eta_seconds"),
                            bytes_done=int(pdoc.get("bytes_done") or 0),
                            bytes_total=int(pdoc.get("bytes_total") or 0),
                            speed_mbps=float(pdoc.get("speed_mbps") or 0.0),
                            active_step_id=st_id,
                        )

                    exec_fn = getattr(self.colab, "exec_script_streaming", None)
                    if callable(exec_fn) and type(self.colab).__name__ == "ColabBackend":
                        ok_eng, eng_out, eng_err = self.colab.exec_script_streaming(
                            session_name,
                            install_script,
                            env_vars={
                                "AIHUB_ENGINE": "ollama",
                                "AIHUB_MODEL": chosen_model,
                                "AIHUB_CONTEXT_LENGTH": str(ctx_len),
                            },
                            timeout=900.0,
                            on_progress=_on_vm_progress,
                            cancel_check=cancel.is_set,
                        )
                    else:
                        ok_eng, eng_out, eng_err = self.colab.exec_script(
                            session_name,
                            install_script,
                            env_vars={
                                "AIHUB_ENGINE": "ollama",
                                "AIHUB_MODEL": chosen_model,
                                "AIHUB_CONTEXT_LENGTH": str(ctx_len),
                            },
                            timeout=900.0,
                        )

                    if not ok_eng:
                        self.colab.stop_managed_session(session_name, reason="engine_install_failed")
                        self.storage.upsert_session(
                            {
                                "session_name": session_name,
                                "status": "stopped",
                                "stopped_at_utc": to_utc_iso(),
                                "stop_reason": f"engine_install_failed: {eng_err or sanitize_text(eng_out)[:200]}",
                            }
                        )
                        return {
                            "ok": False,
                            "session_name": session_name,
                            "error": f"Falha ao preparar motor/modelo na VM (sessão encerrada preventivamente): {eng_err or sanitize_text(eng_out)[:300]}",
                        }

                self._update_progress(
                    stage="warming_vram",
                    percent=98.0,
                    detail="Estabelecendo túnel SSH loopback autenticado entre seu PC e a GPU Colab...",
                    eta_seconds=None,
                    active_step_id="warming_vram",
                )
                pref_tr = self.settings.colab.preferred_transport
                if pref_tr in ("auto", "ssh_tunnel"):
                    tun_ok, _ = self.colab.start_loopback_ssh_tunnel(session_name)
                    transport = "ssh_tunnel" if tun_ok else "colab_exec"
                else:
                    transport = "colab_exec"
        except Exception as exc:
            err_clean = sanitize_text(str(exc))
            released, _ = self.colab.stop_managed_session(session_name, reason="unexpected_setup_exception")
            if not released:
                err_clean = ("ESTADO DESCONHECIDO. Confira e encerre a sessão no Colab. " + err_clean)
            self.storage.upsert_session(
                {
                    "session_name": session_name,
                    "status": "failed" if released else "unknown",
                    "stopped_at_utc": to_utc_iso() if released else None,
                    "stop_reason": err_clean[:300],
                }
            )
            return {"ok": False, "session_name": session_name, "error": f"Erro durante configuração da sessão: {err_clean}"}

        setup_elapsed = round(time.monotonic() - setup_t0, 2)
        self._last_activity_monotonic = time.monotonic()

        hardware_doc["configured_context_length"] = ctx_len
        hardware_doc["high_mem_requested"] = high_mem
        lease_doc = self.colab.read_lease(session_name) or {}
        self.colab.write_lease(
            session_name,
            {**lease_doc, "transport": transport, "model_id": chosen_model, "context_length": ctx_len, "high_mem": high_mem},
        )
        self.storage.upsert_session(
            {
                "session_name": session_name,
                "detected_gpu": detected_gpu,
                "vram_total_mib": vram_total_mib,
                "vram_free_mib": vram_free_mib,
                "ram_total_mib": ram_total_mib,
                "disk_free_gib": disk_free_gib,
                "model_id": chosen_model,
                "transport": transport,
                "status": "active",
                "started_at_utc": to_utc_iso(),
                "lease_expires_at_utc": lease_doc.get("lease_expires_at_utc") or initial_lease_expires_iso,
                "setup_seconds": setup_elapsed,
                "hardware_json": json.dumps(sanitize_obj(hardware_doc), ensure_ascii=False),
            }
        )
        self.refresh_usage(session_name=session_name)
        self.storage.log_event(
            "INFO",
            "session",
            f"Sessão '{session_name}' ativa ({detected_gpu}, modelo={chosen_model}, transporte={transport}).",
            session_name,
        )
        result_payload = {
            "ok": True,
            "session_name": session_name,
            "detected_gpu": detected_gpu,
            "vram_total_mib": vram_total_mib,
            "vram_free_mib": vram_free_mib,
            "model_id": chosen_model,
            "transport": transport,
            "setup_seconds": setup_elapsed,
            "gateway_base_url": f"http://127.0.0.1:{self.settings.hub.gateway_port}/v1",
        }
        self._update_progress(
            state="connected",
            stage="ready",
            percent=100.0,
            detail=f"Conectado à {detected_gpu} ({chosen_model} pronto via {transport})!",
            eta_seconds=0,
            mark_all_done=True,
            extra={"transport": transport, "last_result": result_payload},
        )
        return result_payload

    def stop_active_sessions(self, session_name: str | None = None, reason: str = "user_stop") -> dict[str, Any]:
        """Encerra sessão gerenciada, confirma liberação e atualiza saldo oficial."""
        # Parar durante a conexão também encerra a espera: nenhuma GPU pode ligar depois.
        with self._progress_lock:
            connecting = self._conn_progress.get("state") == "connecting"
            if connecting and session_name in (None, self._conn_progress.get("session_name")):
                self._cancel_requested.set()
        targets = (
            [self.storage.get_session(session_name)]
            if session_name
            else self.storage.get_active_managed_sessions()
        )
        targets = [t for t in targets if t is not None]
        if not targets:
            # Verifica também leases em disco
            for lease in self.colab.list_unresolved_leases():
                if not session_name or lease["session_name"] == session_name:
                    targets.append({"session_name": lease["session_name"], "initial_balance_ccu": None})

        if not targets:
            return {"ok": True, "stopped": [], "message": "Nenhuma sessão gerenciada ativa."}

        results: list[dict[str, Any]] = []
        for sess in targets:
            sname = sess["session_name"]
            ok_stop, msg = self.colab.stop_managed_session(sname, reason=reason)
            usage_after = self.refresh_usage()
            final_bal = Decimal(usage_after["balance_ccu"]) if usage_after.get("ok") and usage_after.get("balance_ccu") else None
            init_bal = Decimal(sess["initial_balance_ccu"]) if sess.get("initial_balance_ccu") else None
            obs_delta: Decimal | None = None
            if init_bal is not None and final_bal is not None and init_bal >= final_bal:
                obs_delta = (init_bal - final_bal).quantize(Decimal("0.0001"))

            self.storage.upsert_session(
                {
                    "session_name": sname,
                    "status": "stopped" if ok_stop else "unknown",
                    "stopped_at_utc": to_utc_iso() if ok_stop else None,
                    "final_balance_ccu": final_bal,
                    "observed_delta_ccu": obs_delta,
                    "stop_reason": reason,
                }
            )
            self.storage.log_event(
                "INFO" if ok_stop else "ERROR",
                "session",
                f"Parada de '{sname}' (motivo={reason}): {msg}",
                sname,
            )
            results.append({"session_name": sname, "ok": ok_stop, "message": msg})

        all_ok = all(r["ok"] for r in results)
        with self._progress_lock:
            self._conn_progress = self._build_idle_progress()
            self._conn_started_monotonic = None
        return {"ok": all_ok, "stopped": results}

    def hold_for_generation(self, session_name: str) -> dict[str, float | None]:
        """Mantém o prazo da sessão à frente da geração em curso. Devolve a taxa e o saldo para a tela."""
        sess = self.storage.get_session(session_name) or {}
        ahead = utc_now() + timedelta(minutes=15)
        lease = self.colab.read_lease(session_name)
        if lease and lease.get("status") == "active" and sess.get("status") == "active":
            ends = datetime.fromisoformat(sess["lease_expires_at_utc"].replace("Z", "+00:00"))
            if ends < ahead:
                until = to_utc_iso(ahead + timedelta(minutes=15))
                self.colab.write_lease(session_name, {**lease, "lease_expires_at_utc": until})
                self.storage.upsert_session({"session_name": session_name, "lease_expires_at_utc": until})
        latest = self.storage.get_latest_usage_sample(valid_only=True, account_ref=self.account_ref) or {}
        rate = Decimal(latest.get("rate_ccu_per_hour") or "0")
        # A taxa da conta só vale para esta máquina quando não há outra ligada.
        if rate <= 0 or latest.get("session_name") != session_name or latest.get("external_sessions_count"):
            gpu = str(sess.get("detected_gpu") or sess.get("requested_gpu") or "").upper()
            rate = next((v for k, v in INDICATIVE_GPU_RATES_CCU_H.items() if k in gpu), Decimal("0"))
        balance = latest.get("balance_ccu")
        return {"ccu_rate": float(rate) or None, "ccu_balance": float(balance) if balance is not None else None}

    def monitor_tick(self) -> dict[str, Any]:
        """Executado periodicamente (60 s padrão) apenas quando há sessão gerenciada ativa."""
        active_list = self.storage.get_active_managed_sessions()
        if not active_list:
            return {"active": False}

        sess = active_list[0]
        sname = sess["session_name"]

        # Na preparação de mídia a VM já alocada consome CCUs. Só a ociosidade é suspensa.
        if sess.get("status") == "leased":
            self._last_activity_monotonic = time.monotonic()
            lease = self.colab.read_lease(sname) or {}
            if sess.get("engine") != "diffusers" or lease.get("status") != "active":
                return {"active": True, "bootstrapping": True, "session_name": sname}

        usage = self.refresh_usage(session_name=sname)

        latest = self.storage.get_latest_usage_sample(valid_only=True, account_ref=self.account_ref)
        bal = Decimal(latest["balance_ccu"]) if (latest and latest.get("balance_ccu") is not None) else None
        rate = (
            Decimal(latest["rate_ccu_per_hour"])
            if (latest and latest.get("rate_ccu_per_hour") is not None)
            else None
        )

        started_iso = sess.get("started_at_utc") or sess.get("created_at_utc")
        started_dt = datetime.fromisoformat(started_iso.replace("Z", "+00:00"))
        elapsed_min = max(0.0, (utc_now() - started_dt).total_seconds() / 60.0)

        lease_iso = sess.get("lease_expires_at_utc") or to_utc_iso()
        lease_dt = datetime.fromisoformat(lease_iso.replace("Z", "+00:00"))
        lease_rem_sec = (lease_dt - utc_now()).total_seconds()

        idle_sec = 0.0 if self._active_inferences > 0 else max(0.0, time.monotonic() - self._last_activity_monotonic)
        idle_min = idle_sec / 60.0

        self.storage.upsert_session(
            {"session_name": sname, "idle_seconds": round(float(sess.get("idle_seconds") or 0) + (idle_sec if idle_sec < 120 else 60.0), 1)}
        )

        decision = check_preventive_stop(
            policy=self.settings.budget,
            observed_balance_ccu=bal,
            observed_rate_ccu_per_hour=rate,
            session_consumed_ccu=Decimal(str(sess.get("estimated_ccu") or "0")),
            session_cap_ccu=Decimal(str(sess.get("session_cap_ccu") or self.settings.budget.session_cap_ccu)),
            cycle_consumed_ccu=self.storage.get_cycle_consumed_ccu(account_ref=self.account_ref),
            elapsed_minutes=elapsed_min,
            lease_remaining_seconds=lease_rem_sec,
            idle_minutes=idle_min,
            consecutive_monitor_failures=self._consecutive_monitor_failures,
        )

        # A geração em curso vai até o fim. Os limites voltam a valer quando ela termina.
        if decision.should_stop and not self.generating:
            stop_res = self.stop_active_sessions(session_name=sname, reason=decision.reason)
            return {"active": False, "auto_stopped": True, "reason": decision.reason, "stop_result": stop_res}

        return {
            "active": True,
            "session_name": sname,
            "elapsed_minutes": round(elapsed_min, 1),
            "idle_minutes": round(idle_min, 1),
            "usage_ok": usage.get("ok", False),
        }

    # --- Gateway Budget Guard & Roteamento de Inferência ---

    def preflight_inference_guard(self) -> tuple[dict[str, Any], ProfileSpecSnapshot]:
        """Valida sessão, saúde do monitor e saldo ANTES de permitir qualquer chamada de inferência."""
        if self._consecutive_monitor_failures >= self.settings.budget.max_consecutive_monitor_failures:
            raise GatewayPolicyError(
                503,
                "monitor_unhealthy",
                "Monitor de CCUs falhou consecutivamente; novas inferências estão bloqueadas por segurança.",
            )

        active_sessions = self.storage.get_active_managed_sessions()
        if active_sessions:
            sess = active_sessions[0]
            if sess["status"] != "active":
                raise GatewayPolicyError(
                    503,
                    "session_not_ready",
                    f"Sessão '{sess['session_name']}' não está pronta para inferência (status={sess['status']}).",
                )

            latest = self.storage.get_latest_usage_sample(valid_only=True, account_ref=self.account_ref)
            bal = Decimal(latest["balance_ccu"]) if (latest and latest.get("balance_ccu") is not None) else None
            rate = (
                Decimal(latest["rate_ccu_per_hour"])
                if (latest and latest.get("rate_ccu_per_hour") is not None)
                else None
            )

            started_iso = sess.get("started_at_utc") or sess.get("created_at_utc")
            started_dt = datetime.fromisoformat(started_iso.replace("Z", "+00:00"))
            elapsed_min = max(0.0, (utc_now() - started_dt).total_seconds() / 60.0)
            lease_dt = datetime.fromisoformat(sess["lease_expires_at_utc"].replace("Z", "+00:00"))
            lease_rem = (lease_dt - utc_now()).total_seconds()

            stop_check = check_preventive_stop(
                policy=self.settings.budget,
                observed_balance_ccu=bal,
                observed_rate_ccu_per_hour=rate,
                session_consumed_ccu=Decimal(str(sess.get("estimated_ccu") or "0")),
                session_cap_ccu=Decimal(str(sess.get("session_cap_ccu") or self.settings.budget.session_cap_ccu)),
                cycle_consumed_ccu=self.storage.get_cycle_consumed_ccu(account_ref=self.account_ref),
                elapsed_minutes=elapsed_min,
                lease_remaining_seconds=lease_rem,
                idle_minutes=0.0,
                consecutive_monitor_failures=self._consecutive_monitor_failures,
            )
            if stop_check.should_stop and self.generating:
                raise GatewayPolicyError(
                    402,
                    "budget_or_lease_exceeded",
                    "A sessão atingiu um limite de tempo ou de CCUs. A geração em andamento vai até o fim, "
                    "e este novo pedido precisa de outra sessão.",
                )
            if stop_check.should_stop:
                self.stop_active_sessions(session_name=sess["session_name"], reason=stop_check.reason)
                raise GatewayPolicyError(
                    402,
                    "budget_or_lease_exceeded",
                    f"Sessão encerrada preventivamente pelo guard de orçamento: {stop_check.reason}",
                )

            prof = self.settings.profiles.get(sess["profile"])
            custom_ctx = None
            try:
                hw = json.loads(sess.get("hardware_json") or "{}")
                if hw.get("configured_context_length"):
                    custom_ctx = int(hw["configured_context_length"])
            except Exception:
                pass
            snap = ProfileSpecSnapshot(
                backend="colab",
                session_name=sess["session_name"],
                transport=sess.get("transport") or "colab_exec",
                allowed_model=sess.get("model_id"),
                max_context_length=custom_ctx or (prof.context_length if prof else 16384),
                max_output_tokens=prof.max_output_tokens if prof else 2048,
            )
            return sess, snap

        # Sem VM do Colab: só usa outro motor se a pessoa escolheu nos Ajustes (nunca automático).
        engine = engines.load_engine(self.settings)
        if engine.get("target") in ("local", "ssh", "api") and engine.get("model"):
            target = engine["target"]
            snap = ProfileSpecSnapshot(
                backend=target,
                session_name=None,
                transport={"local": "local_http", "ssh": "ssh_own_server", "api": "provider_api"}[target],
                allowed_model=engine["model"],
                max_context_length=32768 if target == "api" else 8192,
                max_output_tokens=4096 if target == "api" else 2048,
            )
            return {"session_name": None, "backend": target, "provider": engine.get("provider", "")}, snap

        # Compatibilidade: backend local antigo habilitado pelo settings.toml
        if self.settings.hub.enable_local_backend:
            health = self.local.check_health()
            if health.get("reachable"):
                snap = ProfileSpecSnapshot(
                    backend="local",
                    session_name=None,
                    transport="local_http",
                    allowed_model=None,
                    max_context_length=8192,
                    max_output_tokens=2048,
                )
                return {"session_name": None, "backend": "local"}, snap

        raise GatewayPolicyError(
            503,
            "no_active_session",
            "Nenhuma sessão de inferência ativa no AI Hub (sem fallback para cloud paga). Inicie uma sessão com `aihub session start`.",
        )

    async def forward_inference_request(
        self,
        *,
        method: str,
        remote_path: str,
        json_body: dict[str, Any] | None,
        agent_name: str = "unknown",
        cancelled=None,
        expected_session=None,
        on_partial=None,
    ) -> tuple[int, Any, float]:
        """Encaminha requisição validada com semáforo de concorrência=1 e telemetria sem salvar prompts."""
        _, snap = self.preflight_inference_guard()

        if snap.allowed_model in self.media:
            raise GatewayPolicyError(409, "media_session", "Este modelo gera mídia no Studio. Selecione um modelo de código para o agente.")
        while not await asyncio.to_thread(self._inference_lock.acquire, True, 0.25):
            if cancelled and cancelled():
                return 499, {}, 0.0
        try:
            if cancelled and cancelled():
                return 499, {}, 0.0
            _, current = self.preflight_inference_guard()
            original = expected_session or snap
            if (current.backend, current.session_name, current.allowed_model) != (
                    original.backend, original.session_name, original.allowed_model):
                raise RuntimeError("Sessão ou modelo mudou durante a espera. Reenvie a mensagem.")
            snap = current
            self._active_inferences += 1
            self._last_activity_monotonic = time.monotonic()
            t0 = time.monotonic()
            try:
                if snap.backend in ("local", "ssh", "api"):
                    headers: dict[str, str] = {}
                    path = remote_path
                    body = json_body
                    if snap.backend == "local":
                        base_url = self.settings.local.ollama_base_url.rstrip("/")
                    elif snap.backend == "ssh":
                        engine = engines.load_engine(self.settings)
                        await asyncio.to_thread(self.ssh_tunnel.ensure, engine["ssh"])
                        base_url = f"http://127.0.0.1:{engines.SSH_LOCAL_PORT}"
                    else:
                        engine = engines.load_engine(self.settings)
                        base_url, headers = engines.api_request_parts(self.settings, engine["provider"])
                        path = remote_path.removeprefix("/v1")
                        # Parâmetros só do Ollama/Studio ficam de fora da API do provedor.
                        if isinstance(json_body, dict):
                            body = {k: v for k, v in json_body.items() if k not in ("reasoning_effort", "options", "keep_alive")}
                    async with httpx.AsyncClient(timeout=self.settings.hub.request_timeout_seconds) as client:
                        if on_partial and snap.backend != "api":
                            status, result = await stream_chat(client, f"{base_url}{path}", body, headers, on_partial, cancelled)
                            return status, result, round((time.monotonic() - t0) * 1000, 1)
                        resp = await client.request(method, f"{base_url}{path}", json=body, headers=headers)
                        latency_ms = round((time.monotonic() - t0) * 1000.0, 1)
                        try:
                            return resp.status_code, resp.json(), latency_ms
                        except Exception:
                            return resp.status_code, resp.text, latency_ms

                # Backend Colab: ssh_tunnel primário ou colab_exec oficial
                if snap.transport in ("ssh_tunnel", "auto") and snap.session_name:
                    if self.colab._tunnel_proc is None or self.colab._tunnel_proc.poll() is not None:
                        await asyncio.to_thread(self.colab.start_loopback_ssh_tunnel, snap.session_name)
                if snap.transport == "ssh_tunnel" or (self.colab._tunnel_proc is not None and self.colab._tunnel_proc.poll() is None):
                    tun_url = f"http://127.0.0.1:{self.settings.colab.tunnel_local_port}"
                    try:
                        async with httpx.AsyncClient(timeout=self.settings.hub.request_timeout_seconds) as client:
                            if on_partial:
                                status, result = await stream_chat(client, f"{tun_url}{remote_path}", json_body, {}, on_partial, cancelled)
                                return status, result, round((time.monotonic() - t0) * 1000, 1)
                            resp = await client.request(method, f"{tun_url}{remote_path}", json=json_body)
                            latency_ms = round((time.monotonic() - t0) * 1000.0, 1)
                            try:
                                return resp.status_code, resp.json(), latency_ms
                            except Exception:
                                return resp.status_code, resp.text, latency_ms
                    except httpx.RequestError:
                        if on_partial:
                            raise
                        # Fallback transparente para ponte oficial colab_exec se túnel cair
                        pass

                assert snap.session_name is not None
                relay = self.colab.relay_http_via_colab_exec
                streaming = getattr(relay, "__func__", None) is ColabBackend.relay_http_via_colab_exec
                status_code, body = await asyncio.to_thread(
                    relay,
                    snap.session_name,
                    method,
                    remote_path,
                    json_body,
                    float(self.settings.hub.request_timeout_seconds),
                    **({"on_partial": on_partial} if streaming and on_partial else {}),
                )
                latency_ms = round((time.monotonic() - t0) * 1000.0, 1)
                return status_code, body, latency_ms
            finally:
                elapsed_sec = time.monotonic() - t0
                self._active_inferences = max(0, self._active_inferences - 1)
                self._last_activity_monotonic = time.monotonic()
                if snap.session_name:
                    sess = self.storage.get_session(snap.session_name)
                    if sess:
                        self.storage.upsert_session(
                            {
                                "session_name": snap.session_name,
                                "active_seconds": round(float(sess.get("active_seconds") or 0) + elapsed_sec, 2),
                            }
                        )
        finally:
            self._inference_lock.release()


class ProfileSpecSnapshot:
    def __init__(
        self,
        *,
        backend: str,
        session_name: str | None,
        transport: str,
        allowed_model: str | None,
        max_context_length: int,
        max_output_tokens: int,
    ) -> None:
        self.backend = backend
        self.session_name = session_name
        self.transport = transport
        self.allowed_model = allowed_model
        self.max_context_length = max_context_length
        self.max_output_tokens = max_output_tokens
