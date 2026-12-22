"""Testes de integração offline: Painel CSRF/Host/Origin, Gateway Responses API e Ciclo de Vida / Falhas do Supervisor."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from aihub.api import create_dashboard_app, create_gateway_app
from aihub.backends.colab import ColabBackend, RemoteSessionInfo
from aihub.budget import ParsedUsage
from aihub.settings import AppSettings, load_settings
from aihub.storage import HubStorage, to_utc_iso, utc_now
from aihub.supervisor import HubSupervisor


class FakeColabBackend(ColabBackend):
    """Mock determinístico do Colab CLI para simular falhas de rede, reinício, órfãs e inferência."""

    def __init__(self, settings: AppSettings) -> None:
        super().__init__(settings)
        self.balance = Decimal("195.00")
        self.rate = Decimal("0.00")
        self.remote_sessions: dict[str, RemoteSessionInfo] = {}
        self.fail_usage = False
        self.fail_stop_network = False
        self.mock_chat_response: dict[str, Any] = {
            "id": "chatcmpl-mock",
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "call_abc123",
                                "type": "function",
                                "function": {
                                    "name": "read_file",
                                    "arguments": '{"path": "calc.py"}',
                                },
                            }
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": {"prompt_tokens": 42, "completion_tokens": 18, "total_tokens": 60},
        }

    def fetch_usage(self, max_retries: int = 2) -> ParsedUsage:
        if self.fail_usage:
            return ParsedUsage(ok=False, source="error", error_code="network_error", error_message="Simulated offline")
        return ParsedUsage(
            ok=True,
            source="colab_cli",
            balance_ccu=self.balance,
            rate_ccu_per_hour=self.rate,
            active_assignments=len(self.remote_sessions),
        )

    def list_sessions(self) -> tuple[bool, list[RemoteSessionInfo], str]:
        if self.fail_stop_network:
            return False, [], "Simulated network drop"
        return True, list(self.remote_sessions.values()), ""

    def create_session(
        self,
        *,
        session_name: str,
        gpu: str,
        max_minutes: int,
        profile: str,
        session_cap_ccu: str,
        high_mem: bool = False,
    ) -> tuple[bool, RemoteSessionInfo | None, str]:
        if self.has_unknown_state_lease():
            return False, None, "ESTADO DESCONHECIDO pendente"
        now = utc_now()
        exp = now + timedelta(minutes=max_minutes)
        info = RemoteSessionInfo(
            name=session_name,
            endpoint=f"m-s-{session_name}",
            hardware=gpu,
            shape="Standard",
            variant="GPU",
        )
        self.remote_sessions[session_name] = info
        self.rate = Decimal("1.96")
        self.write_lease(
            session_name,
            {
                "status": "active",
                "gpu_requested": gpu,
                "profile": profile,
                "session_cap_ccu": session_cap_ccu,
                "created_at_utc": to_utc_iso(now),
                "lease_expires_at_utc": to_utc_iso(exp),
                "endpoint": info.endpoint,
            },
        )
        return True, info, ""

    def exec_script(
        self,
        session_name: str,
        script_path: Path,
        *,
        env_vars: dict[str, str] | None = None,
        timeout: float = 300.0,
    ) -> tuple[bool, str, str]:
        if script_path.name == "probe.py":
            return (
                True,
                '{"gpus":[{"name":"Tesla T4","memory_total_mib":15360,"memory_free_mib":14900}],"ram_total_mib":12980,"disk_free_gib":78.5}',
                "",
            )
        return True, '{"ok": true, "tool_calling_verified": true}', ""

    def start_loopback_ssh_tunnel(self, session_name: str) -> tuple[bool, str]:
        # Simula fallback limpo para ponte oficial colab_exec
        return False, "SSH port-forward disabled in mock"

    def relay_http_via_colab_exec(
        self,
        session_name: str,
        method: str,
        remote_path: str,
        json_body: dict[str, Any] | None = None,
        timeout: float = 180.0,
    ) -> tuple[int, dict[str, Any] | str]:
        if remote_path == "/api/tags":
            return 200, {"models": [{"name": "qwen3.5:9b"}]}
        return 200, self.mock_chat_response

    def stop_managed_session(self, session_name: str, reason: str = "user_stop") -> tuple[bool, str]:
        lease = self.read_lease(session_name) or {}
        if self.fail_stop_network:
            self.write_lease(session_name, {**lease, "status": "unknown", "stop_reason": reason})
            return False, "ESTADO DESCONHECIDO: queda de rede simulada"
        self.remote_sessions.pop(session_name, None)
        self.rate = Decimal("0.00")
        self.write_lease(session_name, {**lease, "status": "stopped", "stop_reason": reason})
        return True, "Encerrada com sucesso"


def _make_isolated_supervisor(tmp_path: Path) -> tuple[AppSettings, HubSupervisor, FakeColabBackend]:
    settings = load_settings()
    settings.storage.state_dir = tmp_path / "state"
    settings.storage.sqlite_path = tmp_path / "state" / "db" / "test.sqlite3"
    settings.storage.logs_dir = tmp_path / "state" / "logs"
    settings.storage.leases_dir = tmp_path / "state" / "leases"
    settings.colab.sessions_config_path = tmp_path / "state" / "colab" / "sessions.json"
    storage = HubStorage(settings.storage.sqlite_path, settings.storage.logs_dir)
    fake_colab = FakeColabBackend(settings)
    sup = HubSupervisor(settings=settings, storage=storage, colab_backend=fake_colab)
    return settings, sup, fake_colab


def test_engine_selection_respects_profile_and_lock(tmp_path: Path, monkeypatch) -> None:
    settings, sup, _ = _make_isolated_supervisor(tmp_path)
    monkeypatch.setattr("aihub.engines.detect_local_gpus", lambda: [])
    app = create_dashboard_app(settings, sup, enable_background_monitor=False)
    model = next(m.id for m in settings.models if m.adult)
    selection = {"model": model, "target": "local"}
    with TestClient(app) as client:
        client.get("/")
        client.headers.update({"X-CSRF-Token": app.state.csrf_token})
        assert model not in {m["id"] for m in client.get("/api/engines").json()["local_fit"]}
        assert client.post("/api/engines/select", json=selection).status_code == 400
        assert client.post("/api/profile", json={"name": "Pessoa fictícia", "birth_date": "1990-05-08"}).is_success
        assert client.post("/api/preferences/adult", json={"enabled": True}).is_success
        assert client.post("/api/preferences/adult/password", json={"new": "ficticia"}).is_success
        locked = client.post("/api/engines/select", json=selection)
        assert locked.status_code == 400 and "senha" in locked.json()["error"]
        assert client.post("/api/preferences/adult/unlock", json={"password": "ficticia"}).is_success
        assert client.post("/api/engines/select", json=selection).is_success
        assert client.post("/api/preferences/adult/lock").is_success


def test_dashboard_csrf_host_origin_and_no_arbitrary_shell(tmp_path: Path) -> None:
    settings, sup, _ = _make_isolated_supervisor(tmp_path)
    app = create_dashboard_app(settings=settings, supervisor=sup, enable_background_monitor=False)
    client = TestClient(app)

    # 1. Host externo bloqueado (anti-DNS rebinding)
    r_bad_host = client.get("/api/overview", headers={"Host": "evil.attacker.com"})
    assert r_bad_host.status_code == 403

    # 2. POST sem CSRF/cookie bloqueado
    r_no_csrf = client.post("/api/usage/refresh")
    assert r_no_csrf.status_code == 403

    # 3. Obtém cookie HttpOnly + CSRF token legítimos na home
    r_home = client.get("/")
    assert r_home.status_code == 200
    csrf = app.state.csrf_token

    # 4. Origin externo bloqueado mesmo com cookie/CSRF
    r_bad_origin = client.post(
        "/api/usage/refresh",
        headers={"X-CSRF-Token": csrf, "Origin": "https://malicious.site"},
    )
    assert r_bad_origin.status_code == 403

    # 5. Requisição legítima loopback funciona
    r_ok = client.post(
        "/api/usage/refresh",
        headers={"X-CSRF-Token": csrf, "Origin": "http://127.0.0.1:8765"},
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["budget"]["observed_balance_ccu"] == "195.00"

    # 6. Iniciar sessão sem confirmed=True é rejeitado
    r_unconfirmed = client.post(
        "/api/session/start",
        headers={"X-CSRF-Token": csrf},
        json={"profile": "economico", "confirmed": False},
    )
    assert r_unconfirmed.status_code == 400

    # 7. Nenhum endpoint de shell arbitrário existe
    assert client.post("/api/shell", headers={"X-CSRF-Token": csrf}).status_code == 404
    assert client.post("/api/exec", headers={"X-CSRF-Token": csrf}).status_code == 404


def test_gateway_auth_budget_guard_responses_api_and_auto_stop(tmp_path: Path) -> None:
    settings, sup, fake_colab = _make_isolated_supervisor(tmp_path)
    gw = create_gateway_app(settings=settings, supervisor=sup)
    client = TestClient(gw)
    auth_headers = {"Authorization": f"Bearer {sup.gateway_token}"}

    # 1. Sem token -> 401
    assert client.get("/v1/models").status_code == 401

    # 2. Sem sessão ativa (zero fallback pago!) -> 503
    r_no_sess = client.post(
        "/v1/chat/completions",
        headers=auth_headers,
        json={"model": "qwen3.5:9b", "messages": [{"role": "user", "content": "oi"}]},
    )
    assert r_no_sess.status_code == 503

    # 3. Inicia sessão autorizada
    start_res = sup.start_session(
        profile_name="economico",
        gpu="T4",
        model_id="qwen3.5:9b",
        is_first_smoke=True,
        explicit_human_approval=True,
    )
    assert start_res["ok"] is True
    sname = start_res["session_name"]

    # 4. Bloqueia tag :cloud e contexto excedido no gateway
    r_cloud = client.post(
        "/v1/chat/completions",
        headers=auth_headers,
        json={"model": "qwen3.5:9b-cloud", "messages": [{"role": "user", "content": "oi"}]},
    )
    assert r_cloud.status_code == 403

    huge_text = "A" * 60000
    r_ctx = client.post(
        "/v1/chat/completions",
        headers=auth_headers,
        json={"model": "qwen3.5:9b", "messages": [{"role": "user", "content": huge_text}]},
    )
    assert r_ctx.status_code == 400
    assert r_ctx.json()["error"]["code"] == "context_exceeded"

    # 5. Tradução completa Responses API (/v1/responses) com tool call válida + SSE stream
    r_resp = client.post(
        "/v1/responses",
        headers=auth_headers,
        json={
            "model": "qwen3.5:9b",
            "instructions": "Use ferramentas.",
            "input": "Leia calc.py",
            "tools": [
                {
                    "type": "function",
                    "name": "read_file",
                    "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
                }
            ],
        },
    )
    assert r_resp.status_code == 200
    doc = r_resp.json()
    assert doc["object"] == "response"
    fc_items = [i for i in doc["output"] if i["type"] == "function_call"]
    assert len(fc_items) == 1
    assert fc_items[0]["name"] == "read_file"

    r_sse = client.post(
        "/v1/responses",
        headers=auth_headers,
        json={"model": "qwen3.5:9b", "input": "Leia calc.py", "stream": True},
    )
    assert r_sse.status_code == 200
    assert "event: response.completed" in r_sse.text

    # Verifica que auditoria exportada NÃO contém prompts nem tokens
    csv_audit = sup.storage.export_csv()
    assert "Leia calc.py" not in csv_audit
    assert sup.gateway_token not in csv_audit

    # 6. Simula 2 falhas consecutivas no monitor -> parada preventiva automática!
    fake_colab.fail_usage = True
    sup.refresh_usage(session_name=sname)
    tick_res = sup.monitor_tick()
    assert tick_res.get("auto_stopped") is True
    assert "monitor_failures_exceeded" in tick_res["reason"]
    assert sname not in fake_colab.remote_sessions

    # 7. Stop repetido é idempotente e não reabre GPU
    stop_again = sup.stop_active_sessions(session_name=sname)
    assert stop_again["ok"] is True


def test_network_drop_on_stop_marks_unknown_state_and_blocks_new_vm_until_reconciled(tmp_path: Path) -> None:
    _, sup, fake_colab = _make_isolated_supervisor(tmp_path)
    res = sup.start_session(
        profile_name="economico",
        gpu="T4",
        model_id="qwen3.5:9b",
        is_first_smoke=True,
        explicit_human_approval=True,
    )
    sname = res["session_name"]

    # Queda de rede durante o stop -> ESTADO DESCONHECIDO
    fake_colab.fail_stop_network = True
    stop_failed = sup.stop_active_sessions(session_name=sname)
    assert stop_failed["ok"] is False
    assert fake_colab.has_unknown_state_lease() is True

    # Tentativa de abrir nova VM enquanto houver ESTADO DESCONHECIDO é bloqueada!
    ok_create, _, err_msg = fake_colab.create_session(
        session_name="slt-aihub-second",
        gpu="T4",
        max_minutes=30,
        profile="economico",
        session_cap_ccu="2.0",
    )
    assert ok_create is False
    assert "ESTADO DESCONHECIDO" in err_msg

    # Rede volta -> reconciliação encerra a órfã e destrava estado
    fake_colab.fail_stop_network = False
    rec = sup.reconcile_orphan_sessions(auto_stop_expired=True)
    assert rec["ok"] is True
    assert sname not in fake_colab.remote_sessions
    assert fake_colab.has_unknown_state_lease() is False


def test_monitor_tick_does_not_kill_session_while_bootstrapping_model_pull(tmp_path: Path) -> None:
    _, sup, _ = _make_isolated_supervisor(tmp_path)
    sup.storage.upsert_session(
        {
            "session_name": "slt-aihub-a100pull",
            "profile": "potencia",
            "backend": "colab",
            "requested_gpu": "A100",
            "model_id": "qwen3-coder:30b",
            "status": "leased",
            "session_cap_ccu": "12.0",
        }
    )
    tick = sup.monitor_tick()
    assert tick["active"] is True
    assert tick.get("bootstrapping") is True
    assert sup.storage.get_session("slt-aihub-a100pull")["status"] == "leased"


def _idle_balance_gap(tmp_path, age_hours=72):
    from types import SimpleNamespace

    settings, sup, colab = _make_isolated_supervisor(tmp_path)
    sup.account = SimpleNamespace(account_ref="teste-local")
    sup.storage.record_usage_sample(
        account_ref=sup.account_ref, source="colab_cli", metric_kind="measured",
        sampled_at=utc_now() - timedelta(hours=age_hours), balance_ccu=Decimal("580"),
        rate_ccu_per_hour=Decimal("0"), active_assignments=0, delta_balance_ccu=Decimal("3"),
    )
    colab.balance = Decimal("200")
    return sup, colab


def test_idle_balance_gap_keeps_balance_and_audit_without_project_charge(tmp_path):
    sup, _ = _idle_balance_gap(tmp_path)
    result = sup.refresh_usage()
    assert result["metric_kind"] == "unattributed"
    assert Decimal(result["unattributed_ccu"]) == 380
    assert result["delta_balance_ccu"] is None
    sup.refresh_usage()
    status = sup.get_budget_status()
    assert Decimal(status["observed_balance_ccu"]) == 200
    assert Decimal(status["cycle_consumed_ccu"]) == 3
    assert Decimal(status["cycle_remaining_ccu"]) == 177
    hours = sup.storage.get_hourly_usage_series(account_ref=sup.account_ref)
    assert Decimal(hours[-1]["unattributed_ccu"]) == 380
    assert Decimal(hours[-1]["observed_ccu"]) == 0
    assert sup.plan_session(gpu="T4", model_id="qwen2.5-coder:7b", duration_minutes=10)["viable"]


def test_idle_balance_gap_still_respects_reserve(tmp_path):
    sup, colab = _idle_balance_gap(tmp_path)
    colab.balance = Decimal("15")
    assert sup.refresh_usage()["metric_kind"] == "unattributed"
    assert not sup.plan_session(gpu="T4", model_id="qwen2.5-coder:7b", duration_minutes=10)["viable"]


def test_gap_with_session_still_enforces_monthly_cap(tmp_path):
    sup, _ = _idle_balance_gap(tmp_path)
    sup.storage.upsert_session({"session_name": "teste", "backend": "colab", "status": "stopped",
                                "created_at_utc": to_utc_iso(utc_now() - timedelta(hours=2))})
    assert sup.refresh_usage()["metric_kind"] == "measured"
    assert not sup.plan_session(gpu="T4", model_id="qwen2.5-coder:7b", duration_minutes=10)["viable"]


def test_short_interval_and_missing_session_check_remain_conservative(tmp_path):
    sup, _ = _idle_balance_gap(tmp_path / "curto", 1)
    assert sup.refresh_usage()["metric_kind"] == "measured"
    sup, colab = _idle_balance_gap(tmp_path / "rede")
    colab.fail_stop_network = True
    assert sup.refresh_usage()["metric_kind"] == "measured"


def test_only_stale_monthly_limit_warning_is_cleared(tmp_path):
    sup, _ = _idle_balance_gap(tmp_path)
    sup.refresh_usage()
    reason = "Teto mensal do projeto atingido (383/180 CCUs)."
    sup._conn_progress.update(state="failed", stage="preflight", detail=reason,
        last_result={"blocked_by_budget": True, "reasons": [reason]})
    assert sup.get_connection_progress()["state"] == "idle"
    sup._conn_progress["last_result"]["reasons"].append("Outro bloqueio")
    assert sup.get_connection_progress()["state"] == "failed"
    sup._conn_progress["last_result"]["reasons"] = [reason]
    sup.storage.record_usage_sample(account_ref=sup.account_ref, source="colab_cli",
        metric_kind="measured", balance_ccu=Decimal("10"), rate_ccu_per_hour=Decimal(1),
        active_assignments=1, delta_balance_ccu=Decimal("190"))
    assert sup.get_connection_progress()["state"] == "failed"
