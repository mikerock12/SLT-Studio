"""Servidores FastAPI em loopback (127.0.0.1): Painel de Controle em Português + Gateway de Inferência com Budget Guard."""

from __future__ import annotations

import asyncio
import hmac
import hashlib
import json
import secrets
import threading
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any, AsyncIterator, Literal

import httpx
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field

from aihub.agents.registry import AgentRegistry, validate_workspace_path
from aihub import ai_memory, engines, hf_access, preferences
from aihub.mobile import MobileGateway
from aihub.progress import public as public_progress
from aihub.integrations import IntegrationsManager
from aihub.providers.ollama import GatewayPolicyError, enforce_ollama_request_limits
from aihub.providers.openai_compatible import (
    chat_response_to_responses_object,
    inspect_chat_completion_metrics,
    responses_object_to_sse_stream,
    responses_request_to_chat_request,
    validate_and_normalize_chat_request,
)
from aihub.settings import AppSettings, load_settings, sanitize_obj, sanitize_text
from aihub.studio import (
    StudioEngine,
    _resolve_inside_workspace,
    get_workspace_git_info,
    list_discovered_projects,
    list_workspace_files,
    open_native_folder_dialog,
    read_workspace_file,
)
from aihub.supervisor import HubSupervisor
from aihub.telemetry import get_disk_usage_gb

ALLOWED_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "testserver"}
STUDIO_APP_ID = "SLT AI Hub Studio"


def _is_valid_loopback_host(host_header: str) -> bool:
    if not host_header:
        return False
    host_only = host_header.split(":", 1)[0].strip().lower()
    return host_only in ALLOWED_LOOPBACK_HOSTS


def _is_valid_loopback_origin(origin: str) -> bool:
    low = origin.strip().lower()
    return (
        low.startswith("http://127.0.0.1:")
        or low == "http://127.0.0.1"
        or low.startswith("http://localhost:")
        or low == "http://localhost"
        or low.startswith("http://testserver")
    )


class PlanRequest(BaseModel):
    profile: str = "equilibrado"
    gpu: str | None = None
    model_id: str | None = None
    duration_minutes: int = 60
    is_first_smoke: bool = False


class StartSessionRequest(BaseModel):
    drive_cache: bool = False
    profile: str = "equilibrado"
    gpu: str | None = None
    model_id: str | None = None
    high_mem: bool = False
    context_length: int | None = None
    is_first_smoke: bool = False
    confirmed: bool = False


class WorkspaceInspectRequest(BaseModel):
    workspace: str
    allow_protected: bool = False


class WorkspaceReadFileRequest(BaseModel):
    workspace: str
    path: str
    allow_protected: bool = False


class WorkspaceSaveFileRequest(BaseModel):
    workspace: str
    path: str
    content: str
    allow_protected: bool = False


class Generation(BaseModel):
    temperature: float = Field(default=0.1, ge=0, le=2)
    top_p: float = Field(default=0.95, ge=0.01, le=1)
    max_tokens: int | None = Field(default=None, ge=64, le=32768)


class CreateThreadRequest(BaseModel):
    private: bool = False
    parent_id: str | None = None
    workspace: str
    title: str = "Nova Conversa"


class RenameThreadRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=100)


class ModelSettingsRequest(BaseModel):
    model_id: str = Field(..., max_length=128)
    values: dict[str, int | float] = Field(default_factory=dict, max_length=20)


class MediaRequest(BaseModel):
    reference: str | None = Field(default=None, max_length=2_800_000)
    reference_mode: Literal["preserve", "reinterpret"] = "preserve"
    model_id: str
    params: dict[str, int | float] = Field(default_factory=dict)


class ColabCodeRequest(BaseModel):
    code: str = Field(..., min_length=10, max_length=512)


class EngineSelectRequest(BaseModel):
    target: Literal["colab", "local", "ssh", "api"]
    model: str = Field("", max_length=128)
    provider: str = Field("", max_length=32)
    ssh_host: str = Field("", max_length=253)
    ssh_user: str = Field("", max_length=32)
    ssh_port: int = 22
    ssh_key: str = Field("", max_length=400)


class ApiKeyRequest(BaseModel):
    provider: str = Field(..., max_length=32)
    key: str = Field(..., min_length=8, max_length=512)


class MemoryEnableRequest(BaseModel):
    enabled: bool


class MemoryInstallRequest(BaseModel):
    confirmed: bool = False


class AdultPreferenceRequest(BaseModel):
    enabled: bool


class AdultPasswordRequest(BaseModel):
    new: str = Field("", max_length=128)
    current: str = Field("", max_length=128)


class AdultUnlockRequest(BaseModel):
    password: str = Field(..., max_length=128)


class ProfileRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=80)
    birth_date: str = Field(..., min_length=10, max_length=10)


class HFTokenRequest(BaseModel):
    token: str = Field(min_length=10, max_length=120)


class StudioChatRequest(BaseModel):
    image: str | None = Field(default=None, max_length=2_800_000)
    media: MediaRequest | None = None
    generation: Generation = Field(default_factory=Generation)
    thread_id: str
    message: str
    workspace: str
    allow_protected: bool = False


class ResolveActionRequest(BaseModel):
    approve: bool


class SwitchModelRequest(BaseModel):
    drive_cache: bool = False
    model_id: str
    context_length: int = 16384


class IntegrationAuthRequest(BaseModel):
    provider: str


class GithubCloneRequest(BaseModel):
    repo_slug: str
    target_parent: str = ""


class StopSessionRequest(BaseModel):
    session_name: str | None = None
    reason: str = "dashboard_user_stop"


class ManualUsageRequest(BaseModel):
    balance_ccu: float
    rate_ccu_per_hour: float | None = None


class PrepareAgentRequest(BaseModel):
    agent: str
    workspace: str
    allow_protected: bool = False


def create_dashboard_app(
    settings: AppSettings | None = None,
    supervisor: HubSupervisor | None = None,
    enable_background_monitor: bool = True,
) -> FastAPI:
    """Cria aplicação FastAPI do Painel Local em 127.0.0.1 com proteção Host/Origin/CSRF/Token."""
    cfg = settings or load_settings()
    if cfg.hub.bind_host != "127.0.0.1":
        raise RuntimeError("Painel recusado: bind_host deve ser estritamente 127.0.0.1.")

    sup = supervisor or HubSupervisor(cfg)
    registry = AgentRegistry(cfg)
    studio = StudioEngine(cfg, sup)
    integrations = IntegrationsManager(cfg, sup)
    mobile = MobileGateway(cfg, sup, studio)

    # --- PC e celular juntos pela pasta oculta do app no Google Drive (mesma conta) ---
    def _sync_snapshot() -> dict[str, Any]:
        from aihub.device_sync import public_job

        budget = sup.get_budget_status()
        mirror = preferences.load(cfg)["sync"]["mirror_chats"]
        active = [s for s in sup.storage.get_active_managed_sessions() if s.get("status") == "active"]
        with studio._lock:
            turns = {k: public_progress(v) for k, v in studio._turns.items() if not k.startswith("tmp_")}
        jobs = [public_job(k, v) for k, v in turns.items() if v.get("active") or v.get("resumable")]
        return {
            "name": "PC",
            "colab": {"account": {k: v for k, v in sup.account.snapshot().items() if k in ("state", "email_masked")},
                      "balance_ccu": budget.get("observed_balance_ccu"),
                      "session": ({"name": active[0]["session_name"], "gpu": active[0].get("detected_gpu") or active[0].get("requested_gpu"),
                                   "model": active[0].get("model_id")} if active else None)},
            "connection": mobile.connection(),
            "jobs": jobs[-20:],
            # Os uncensored aparecem apenas se a trava estiver aberta neste PC.
            "models": [{k: m[k] for k in ("id", "name", "category", "min_free_vram_gib")}
                       for m in mobile.catalog()][:60],
            "mirror_chats": mirror,
            "threads": [{"id": t["id"], "title": t["title"] if mirror else "Chat " + t["id"][-6:],
                         "updated_at_utc": t["updated_at_utc"]} for t in studio.list_threads()[:30]],
        }

    def _sync_chats() -> list[dict[str, Any]] | None:
        """Texto dos chats recentes, só com a opção ligada. Privados, arquivos, ações e mídias ficam no PC."""
        if not preferences.load(cfg)["sync"]["mirror_chats"]:
            return None
        chats = []
        for t in studio.list_threads()[:12]:
            messages = studio.get_thread_detail(t["id"])["messages"][-12:]
            chats.append({"id": t["id"], "title": t["title"], "updated_at_utc": t["updated_at_utc"],
                          "messages": [{"role": m["role"], "content": sanitize_text(m["content"])[:3000],
                                        "media": (m.get("metrics") or {}).get("media")} for m in messages]})
        return chats

    def _sync_execute(cmd: dict[str, Any]) -> dict[str, Any]:
        a, args = cmd["action"], cmd["args"]
        if a in ("resume_job", "stop_job", "send_message", "rename_chat", "delete_chat") and not args.get("thread_id", "").startswith("thr_"):
            return {"ok": False}
        if a == "resume_job":
            asyncio.run(studio.resume_chat(args["thread_id"], args.get("request_id", ""), from_drive=True))
            return {"ok": True}
        if a == "stop_job":
            return studio.cancel_active_chat(args.get("thread_id", ""))
        if a == "stop_session":
            return sup.stop_active_sessions(reason="Pedido do celular sincronizado")
        if a == "refresh_usage":
            return {"ok": bool(sup.refresh_usage().get("ok"))}
        if a == "send_message":
            asyncio.run(studio.send_message(args["thread_id"], args.get("message", ""), from_drive=True))
            return {"ok": True}
        if a == "switch_model":
            # Em segundo plano: o download não pode parar a sincronização, que mostra o andamento.
            return mobile.switch_model(args.get("model_id", ""))
        if a == "new_chat":
            # O chat novo usa a mesma pasta de projeto do chat escolhido no celular, sem enviar caminhos ao Drive.
            base = args.get("thread_id", "")
            folder = studio.get_thread_detail(base)["thread"].get("workspace_path") if base.startswith("thr_") else ""
            return {"ok": True, "data": {"thread_id": studio.create_thread(folder or "", args.get("message") or "Criado no celular")["id"]}}
        if a == "rename_chat":
            studio.rename_thread(args["thread_id"], args.get("message", ""))
            return {"ok": True}
        if a == "delete_chat":
            studio.delete_thread(args["thread_id"])
            return {"ok": True}
        if a == "cancel_connect":
            return sup.cancel_connection_and_stop()
        if a == "plan_session":
            return {"ok": True, "data": mobile.plan(args.get("gpu", ""), args.get("model_id", ""))}
        if a == "start_session":
            return mobile.start_planned(args.get("plan_id", ""), confirmed=True, origin="pela conta Google")
        return {"ok": False, "error": "Pedido desconhecido."}

    sync: dict[str, Any] = {"loop": None}

    def _sync_start() -> bool:
        from aihub.device_sync import DeviceSync, DriveAppData
        if sync["loop"] or not sup.google.snapshot()["signed_in"]:
            return bool(sync["loop"])
        loop = DeviceSync(DriveAppData(sup.google.access_token), snapshot=_sync_snapshot, execute=_sync_execute, chats=_sync_chats,
                          log=lambda m: sup.storage.log_event("INFO", "sync", m))
        loop.start()
        sync["loop"] = loop
        return True

    def _sync_stop() -> None:
        loop, sync["loop"] = sync["loop"], None
        if loop:
            loop.stop()
    media_file = cfg.root_dir / "config" / "media.json"
    media = json.loads(media_file.read_text(encoding="utf-8")) if media_file.is_file() else []
    csrf_token = secrets.token_urlsafe(32)
    session_cookie_secret = secrets.token_urlsafe(32)
    web_dir = Path(__file__).resolve().parent / "web"
    agents_cache: dict[str, Any] = {"ts": 0.0, "data": []}

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        task: asyncio.Task[None] | None = None
        if enable_background_monitor:
            async def _monitor_loop() -> None:
                while True:
                    await asyncio.sleep(max(10, cfg.budget.poll_active_seconds))
                    try:
                        await asyncio.to_thread(sup.monitor_tick)
                    except Exception:
                        pass

            task = asyncio.create_task(_monitor_loop())
        # A ponte móvel só religa sozinha se a pessoa a deixou ligada no Studio.
        if mobile.config().get("enabled"):
            try:
                await asyncio.to_thread(mobile.start, False)
            except Exception as exc:
                sup.storage.log_event("WARNING", "mobile", sanitize_text(str(exc)))
        if enable_background_monitor and preferences.load(cfg)["sync"]["enabled"]:
            await asyncio.to_thread(_sync_start)
        try:
            yield
        finally:
            if task:
                task.cancel()
            await asyncio.to_thread(_sync_stop)
            await asyncio.to_thread(mobile.stop, False)

    app = FastAPI(
        title="Smells Like Tech AI Hub — Painel Local",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.supervisor = sup
    app.state.mobile = mobile
    mobile.panel = app
    app.state.csrf_token = csrf_token
    app.state.session_secret = session_cookie_secret

    @app.middleware("http")
    async def loopback_and_csrf_guard(request: Request, call_next: Any) -> Response:
        host_hdr = request.headers.get("host", "")
        if not _is_valid_loopback_host(host_hdr):
            return JSONResponse(
                status_code=403,
                content={"error": "host_forbidden", "message": "Acesso permitido exclusivamente via loopback 127.0.0.1."},
            )

        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            origin = request.headers.get("origin")
            referer = request.headers.get("referer")
            if origin and not _is_valid_loopback_origin(origin):
                return JSONResponse(
                    status_code=403,
                    content={"error": "origin_forbidden", "message": " Cabeçalho Origin externo bloqueado (proteção CSRF)."},
                )
            if not origin and referer and not _is_valid_loopback_origin(referer):
                return JSONResponse(
                    status_code=403,
                    content={"error": "referer_forbidden", "message": "Cabeçalho Referer externo bloqueado."},
                )

            cookie_tok = request.cookies.get("aihub_session", "")
            hdr_csrf = request.headers.get("x-csrf-token", "")
            if not cookie_tok or not hmac.compare_digest(cookie_tok, session_cookie_secret):
                return JSONResponse(
                    status_code=403,
                    content={"error": "invalid_session_token", "message": "Sessão local ausente ou expirada. Recarregue o painel."},
                )
            if not hdr_csrf or not hmac.compare_digest(hdr_csrf, csrf_token):
                return JSONResponse(
                    status_code=403,
                    content={"error": "csrf_validation_failed", "message": "Token CSRF inválido ou ausente."},
                )

        response: Response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self'; img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self';"
        )
        return response

    @app.get("/", response_class=HTMLResponse)
    async def index() -> HTMLResponse:
        html_path = web_dir / "index.html"
        raw_html = html_path.read_text(encoding="utf-8")
        rendered = raw_html.replace("__CSRF_TOKEN__", csrf_token)
        resp = HTMLResponse(content=rendered)
        resp.set_cookie(
            key="aihub_session",
            value=session_cookie_secret,
            httponly=True,
            samesite="strict",
            secure=False,
        )
        return resp

    @app.get("/static/{filename}")
    async def static_asset(filename: str) -> FileResponse:
        if "/" in filename or "\\" in filename or ".." in filename:
            raise HTTPException(status_code=400, detail="Nome de arquivo inválido.")
        target = (web_dir / filename).resolve()
        if target.parent != web_dir.resolve() or not target.exists():
            raise HTTPException(status_code=404, detail="Recurso não encontrado.")
        media = "text/css" if filename.endswith(".css") else ("application/javascript" if filename.endswith(".js") else "text/plain")
        return FileResponse(target, media_type=media)

    @app.get("/api/hello")
    async def api_hello() -> dict[str, Any]:
        # Identifica o Studio para o app desktop não abrir outro programa que ocupe a porta.
        from aihub import __version__
        return {"app": STUDIO_APP_ID, "version": __version__}

    @app.get("/api/overview")
    async def api_overview(refresh_agents: bool = False) -> dict[str, Any]:
        import time as _time

        budget_status = sup.get_budget_status()
        active_managed = [s for s in sup.storage.get_active_managed_sessions() if s.get("status") == "active"]

        # Cache de inspeção de binários por 300s para carregamento instantâneo (<50ms) na abertura da janela
        now_m = _time.monotonic()
        if refresh_agents or not agents_cache["data"] or (now_m - agents_cache["ts"] > 300.0):
            # Leitura rápida de existência de binário sem travar a UI com dezenas de subprocessos
            quick_agents = []
            for key, entry in cfg.agents.items():
                bpath = registry._resolve_binary(entry)
                quick_agents.append(
                    {
                        "name": key,
                        "display_name": entry.display_name,
                        "priority": entry.priority,
                        "installed": bool(bpath) and key != "openhands",
                        "binary_path": sanitize_text(bpath),
                        "version": "",
                        "license": entry.license,
                        "profile_dir": str(entry.profile_dir),
                        "status": "ready" if (bpath and key != "openhands") else ("blocked_prerequisite" if key == "openhands" else "missing"),
                    }
                )
            agents_cache["data"] = quick_agents
            agents_cache["ts"] = now_m

        adult_ok = sup.adult_visible()
        models_info = [m.model_dump() for m in cfg.models if adult_ok or not m.adult]
        media_visible = [m for m in media if adult_ok or not m.get("adult")]
        profiles_info = {k: v.model_dump() for k, v in cfg.profiles.items()}
        events = sup.storage.list_events(limit=40)
        sessions_hist = sup.storage.list_sessions(limit=15)
        disks = {"C:": get_disk_usage_gb("C:/"), "D:": get_disk_usage_gb("D:/")}

        return sanitize_obj(
            {
                "budget": budget_status,
                "active_session": active_managed[0] if active_managed else None,
                "external_vms": [],
                "profiles": profiles_info,
                "models": models_info,
                "media": media_visible,
                "model_settings": preferences.load(cfg)["models"],
                "adult_enabled": adult_ok,
                "adult": preferences.public_view(cfg)["adult_content"],
                "google_account": sup.google.snapshot(),
                "agents": agents_cache["data"],
                "events": events,
                "recent_sessions": sessions_hist,
                "connection_progress": sup.get_connection_progress(),
                "colab_account": {k: v for k, v in sup.account.snapshot().items() if k != "login_url"},
                "host": {
                    "disks": disks,
                    "gateway_url": f"http://127.0.0.1:{cfg.hub.gateway_port}/v1",
                },
            }
        )

    # --- Conta do Google Colab (login oficial do CLI, por botão) ---

    @app.get("/api/colab/account")
    async def api_colab_account() -> dict[str, Any]:
        return sup.account.snapshot()

    @app.get("/api/colab/account/stats")
    async def api_colab_account_stats(hours: int = 48) -> dict[str, Any]:
        """O que a fonte oficial (`colab usage`) informa, mais o histórico local por hora.

        O CLI oficial não informa o nome do plano (Pro, Pro+, AI Pro); o painel diz isso.
        """
        hours = max(1, min(hours, 24 * 14))
        ref = sup.account_ref
        latest = sup.storage.get_latest_usage_sample(valid_only=True, account_ref=ref)
        balance = latest.get("balance_ccu") if latest else None
        return sanitize_obj({
            "account": {k: v for k, v in sup.account.snapshot().items() if k != "login_url"},
            "colab_access": bool(latest),
            "plan_name": None,
            "plan_note": "O Google não informa o nome do plano pelo Colab CLI. Saldo de CCUs pagos indica plano pago ou pacote de CCUs.",
            "has_paid_ccus": bool(balance) and Decimal(str(balance)) > 0,
            "balance_ccu": balance,
            "rate_ccu_per_hour": latest.get("rate_ccu_per_hour") if latest else None,
            "active_machines": latest.get("active_assignments") if latest else None,
            "sampled_at_utc": latest.get("sampled_at_utc") if latest else None,
            "hourly": sup.storage.get_hourly_usage_series(hours=hours, account_ref=ref),
            "cycle_consumed_ccu": str(sup.storage.get_cycle_consumed_ccu(account_ref=ref)),
        })

    @app.post("/api/colab/account/check")
    async def api_colab_account_check() -> dict[str, Any]:
        return await asyncio.to_thread(sup.account.check)

    @app.post("/api/colab/login/start")
    async def api_colab_login_start() -> dict[str, Any]:
        snap = await asyncio.to_thread(sup.account.start_login)
        if snap.get("login_url"):
            snap["opened"] = await asyncio.to_thread(sup._open_browser, snap["login_url"])
        elif snap.get("state") == "signed_in":
            await asyncio.to_thread(sup.refresh_usage)
        return snap

    @app.post("/api/colab/login/code")
    async def api_colab_login_code(req: ColabCodeRequest) -> JSONResponse:
        try:
            snap = await asyncio.to_thread(sup.account.submit_code, req.code)
        except (ValueError, RuntimeError) as exc:
            return JSONResponse(status_code=400, content={"ok": False, "error": str(exc)})
        if snap.get("state") == "signed_in":
            sup.storage.log_event("INFO", "account", "Conta do Google Colab conectada pelo Studio.")
            await asyncio.to_thread(sup.refresh_usage)
        return JSONResponse(content={"ok": snap.get("state") == "signed_in", **snap})

    @app.post("/api/colab/login/cancel")
    async def api_colab_login_cancel() -> dict[str, Any]:
        await asyncio.to_thread(sup.account.cancel_login)
        return sup.account.snapshot()

    @app.post("/api/colab/logout")
    async def api_colab_logout() -> JSONResponse:
        try:
            snap = await asyncio.to_thread(sup.account.logout)
        except RuntimeError as exc:
            return JSONResponse(status_code=409, content={"ok": False, "error": str(exc)})
        return JSONResponse(content={"ok": True, **snap})

    # --- Onde o modelo roda: Colab (padrão), este PC, servidor próprio ou API paga ---

    @app.get("/api/engines")
    async def api_engines() -> dict[str, Any]:
        models = [m for m in cfg.models if not m.adult or sup.adult_visible()]
        return await asyncio.to_thread(engines.describe, cfg, models)

    @app.post("/api/engines/select")
    async def api_engines_select(req: EngineSelectRequest) -> JSONResponse:
        try:
            if req.target != "colab":
                sup.require_model_allowed(req.model.strip())
            engine = engines.save_engine(cfg, req.target, model=req.model, provider=req.provider,
                                         ssh_host=req.ssh_host, ssh_user=req.ssh_user,
                                         ssh_port=req.ssh_port, ssh_key=req.ssh_key)
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"ok": False, "error": str(exc)})
        if req.target != "ssh":
            await asyncio.to_thread(sup.ssh_tunnel.stop)
        sup.storage.log_event("INFO", "engine", f"Motor escolhido: {req.target}.")
        return JSONResponse(content={"ok": True, "engine": engine})

    @app.post("/api/engines/api-key")
    async def api_engines_key(req: ApiKeyRequest) -> JSONResponse:
        try:
            info = await asyncio.to_thread(engines.save_api_key, cfg, req.provider, req.key)
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"ok": False, "error": str(exc)})
        sup.storage.log_event("INFO", "engine", f"Chave de API salva neste PC (DPAPI): {req.provider}.")
        return JSONResponse(content={"ok": True, **info})

    @app.delete("/api/engines/api-key")
    async def api_engines_key_delete(provider: str) -> JSONResponse:
        try:
            removed = await asyncio.to_thread(engines.delete_api_key, cfg, provider)
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"ok": False, "error": str(exc)})
        return JSONResponse(content={"ok": True, "removed": removed})

    @app.get("/api/engines/provider-models")
    async def api_engines_provider_models(provider: str) -> JSONResponse:
        try:
            models = await asyncio.to_thread(engines.list_provider_models, cfg, provider)
        except (ValueError, RuntimeError) as exc:
            return JSONResponse(status_code=400, content={"ok": False, "error": str(exc)})
        return JSONResponse(content={"ok": True, "models": models})

    @app.post("/api/engines/keys-page")
    async def api_engines_keys_page(provider: str) -> JSONResponse:
        info = engines.PROVIDERS.get(provider)
        if not info:
            return JSONResponse(status_code=400, content={"ok": False, "error": "Provedor desconhecido."})
        opened = await asyncio.to_thread(sup._open_browser, info["keys_page"])
        return JSONResponse(content={"ok": True, "opened": opened})

    # --- Conta Google do Studio (sincronização PC/celular e confirmação de 18+) ---

    @app.get("/api/google/account")
    async def api_google_account() -> dict[str, Any]:
        return sup.google.snapshot()

    @app.post("/api/google/login")
    async def api_google_login() -> JSONResponse:
        try:
            doc = await asyncio.to_thread(sup.google.start_login)
        except RuntimeError as exc:
            return JSONResponse(status_code=400, content={"ok": False, "error": str(exc)})
        return JSONResponse(content={"ok": True, **doc})

    @app.post("/api/google/login/poll")
    async def api_google_login_poll() -> JSONResponse:
        try:
            doc = await asyncio.to_thread(sup.google.poll_login)
        except RuntimeError as exc:
            return JSONResponse(status_code=400, content={"ok": False, "error": str(exc)})
        if doc.get("state") == "signed_in" and preferences.load(cfg)["sync"]["enabled"]:
            await asyncio.to_thread(_sync_start)
        return JSONResponse(content={"ok": True, **doc})

    @app.get("/api/sync/status")
    async def api_sync_status() -> dict[str, Any]:
        loop = sync["loop"]
        return {**preferences.load(cfg)["sync"], "running": bool(loop and not loop.paused),
                "google": sup.google.snapshot(),
                "phone": loop.peer_status() if loop else {"online": False, "state": {}, "last_error": ""}}

    @app.post("/api/sync/enable")
    async def api_sync_enable(req: MemoryEnableRequest) -> JSONResponse:
        preferences.update(cfg, "sync", {**preferences.load(cfg)["sync"], "enabled": bool(req.enabled)})
        if req.enabled:
            started = await asyncio.to_thread(_sync_start)
            if not started:
                return JSONResponse(content={"ok": True, "running": False,
                                             "message": "Entre com a conta Google do Studio para sincronizar."})
        else:
            await asyncio.to_thread(_sync_stop)
        return JSONResponse(content={"ok": True, "running": bool(sync["loop"])})

    @app.post("/api/sync/mirror")
    async def api_sync_mirror(req: MemoryEnableRequest) -> dict[str, Any]:
        """Títulos e textos dos chats salvos na pasta oculta do Drive. Desligar apaga o que foi enviado."""
        preferences.update(cfg, "sync", {**preferences.load(cfg)["sync"], "mirror_chats": bool(req.enabled)})
        return {"ok": True, "mirror_chats": bool(req.enabled)}

    @app.post("/api/google/logout")
    async def api_google_logout() -> dict[str, Any]:
        preferences.update(cfg, "sync", {"enabled": False})
        await asyncio.to_thread(_sync_stop)
        return await asyncio.to_thread(sup.google.logout)

    # --- Cadastro local (nome e data de nascimento), só neste aparelho ---

    @app.post("/api/profile")
    async def api_profile_save(req: ProfileRequest) -> JSONResponse:
        try:
            data = await asyncio.to_thread(preferences.save_profile, cfg, req.name, req.birth_date)
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"ok": False, "error": str(exc)})
        return JSONResponse(content={"ok": True, **data})

    @app.delete("/api/profile")
    async def api_profile_delete() -> dict[str, Any]:
        return await asyncio.to_thread(preferences.delete_profile, cfg)

    # --- Sobre e atualização pelo portal de apps ---

    from aihub.updates import Updater
    updater = Updater(cfg, has_active_sessions=lambda: any(
        s.get("status") == "active" for s in sup.storage.get_active_managed_sessions()))

    @app.get("/api/about")
    async def api_about() -> dict[str, Any]:
        return updater.about()

    @app.post("/api/about/portal")
    async def api_about_portal() -> JSONResponse:
        from aihub.updates import PAGE_URL
        return JSONResponse(content={"ok": True, "opened": await asyncio.to_thread(sup._open_browser, PAGE_URL)})

    @app.post("/api/update/check")
    async def api_update_check() -> JSONResponse:
        try:
            return JSONResponse(content={"ok": True, **await asyncio.to_thread(updater.check)})
        except (ValueError, httpx.HTTPError) as exc:
            return JSONResponse(status_code=502, content={"ok": False, "error": f"Não consegui consultar o portal: {exc}"[:300]})

    @app.post("/api/update/download")
    async def api_update_download() -> JSONResponse:
        def _run() -> None:
            try:
                updater.download()
            except Exception as exc:  # O erro fica em updater.state para a tela mostrar.
                sup.storage.log_event("WARN", "update", str(exc)[:300])
        rel = updater.release
        if not rel:
            return JSONResponse(status_code=409, content={"ok": False, "error": "Busque atualização primeiro."})
        threading.Thread(target=_run, daemon=True).start()
        return JSONResponse(content={"ok": True, **updater.about()})

    @app.post("/api/update/install")
    async def api_update_install() -> JSONResponse:
        try:
            st = await asyncio.to_thread(updater.install)
        except ValueError as exc:
            return JSONResponse(status_code=409, content={"ok": False, "error": str(exc)})
        sup.storage.log_event("INFO", "update", "Instalador da atualização iniciado; o Studio vai reiniciar.")
        return JSONResponse(content={"ok": True, **st})

    # --- ai-memory (Fábio Akita): memória compartilhada entre agentes e projetos ---

    @app.get("/api/memory/status")
    async def api_memory_status() -> dict[str, Any]:
        return await asyncio.to_thread(ai_memory.status, cfg)

    @app.post("/api/memory/enable")
    async def api_memory_enable(req: MemoryEnableRequest) -> JSONResponse:
        try:
            st = await asyncio.to_thread(ai_memory.set_enabled, cfg, req.enabled)
        except ValueError as exc:
            return JSONResponse(status_code=409, content={"ok": False, "error": str(exc)})
        return JSONResponse(content={"ok": True, **st})

    @app.post("/api/memory/install")
    async def api_memory_install(req: MemoryInstallRequest) -> JSONResponse:
        if not req.confirmed:
            return JSONResponse(status_code=400, content={"ok": False, "error": "Confirme a instalação."})
        try:
            res = await asyncio.to_thread(ai_memory.install_release)
        except RuntimeError as exc:
            return JSONResponse(status_code=400, content={"ok": False, "error": str(exc)})
        sup.storage.log_event("INFO", "memory", "ai-memory instalado da release oficial (SHA-256 conferido).")
        return JSONResponse(content=res)

    @app.post("/api/memory/setup")
    async def api_memory_setup() -> JSONResponse:
        import os as _os
        import subprocess as _sp
        if _os.name != "nt":
            return JSONResponse(status_code=400, content={"ok": False, "error": "Disponível só no Windows."})
        try:
            cmd = ai_memory.setup_command()
        except RuntimeError as exc:
            return JSONResponse(status_code=400, content={"ok": False, "error": str(exc)})
        # Janela visível: o próprio `ai-memory setup` mostra e pergunta o que vai configurar.
        _sp.Popen(["pwsh.exe", "-NoExit", "-Command", "& $args[0] $args[1]", *cmd])
        return JSONResponse(content={"ok": True})

    @app.get("/api/preferences")
    async def api_preferences() -> dict[str, Any]:
        return preferences.public_view(cfg)

    @app.post("/api/preferences/models")
    async def api_preferences_models(req: ModelSettingsRequest) -> dict[str, Any]:
        if not cfg.get_model(req.model_id) and req.model_id not in sup.media:
            raise HTTPException(404, "Modelo fora do catálogo.")
        try:
            return {"model_settings": preferences.set_model(cfg, req.model_id, req.values)}
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.post("/api/preferences/adult")
    async def api_preferences_adult(req: AdultPreferenceRequest) -> JSONResponse:
        try:
            data = preferences.set_adult(cfg, req.enabled)
        except ValueError as exc:
            return JSONResponse(status_code=409, content={"ok": False, "code": "profile", "error": str(exc)})
        sup.storage.log_event("INFO", "preferences", "Modelos uncensored " + ("ligados pelo cadastro local (autodeclarado)." if req.enabled else "desligados."))
        return JSONResponse(content={"ok": True, **data})

    @app.post("/api/preferences/adult/password")
    async def api_preferences_adult_password(req: AdultPasswordRequest) -> JSONResponse:
        try:
            data = await asyncio.to_thread(preferences.set_adult_password, cfg, req.new, req.current)
        except (ValueError, PermissionError) as exc:
            return JSONResponse(status_code=400, content={"ok": False, "error": str(exc)})
        sup.storage.log_event("INFO", "preferences", "Senha dos modelos uncensored " + ("definida." if req.new else "removida."))
        return JSONResponse(content={"ok": True, **data})

    @app.post("/api/preferences/adult/unlock")
    async def api_preferences_adult_unlock(req: AdultUnlockRequest) -> JSONResponse:
        try:
            ok = await asyncio.to_thread(preferences.unlock_adult, cfg, req.password)
        except PermissionError as exc:
            return JSONResponse(status_code=429, content={"ok": False, "error": str(exc)})
        if not ok:
            return JSONResponse(status_code=403, content={"ok": False, "error": "Senha incorreta."})
        return JSONResponse(content={"ok": True, **preferences.public_view(cfg)})

    @app.post("/api/preferences/adult/lock")
    async def api_preferences_adult_lock() -> dict[str, Any]:
        preferences.lock_adult()
        return preferences.public_view(cfg)

    @app.post("/api/usage/refresh")
    async def api_usage_refresh() -> dict[str, Any]:
        res = await asyncio.to_thread(sup.refresh_usage)
        return sanitize_obj({"refresh": res, "budget": sup.get_budget_status()})

    @app.post("/api/usage/manual")
    async def api_usage_manual(req: ManualUsageRequest) -> dict[str, Any]:
        if req.balance_ccu < 0:
            raise HTTPException(status_code=400, detail="Saldo não pode ser negativo.")
        rate_dec = Decimal(str(req.rate_ccu_per_hour)) if req.rate_ccu_per_hour is not None else None
        res = sup.record_manual_usage(Decimal(str(req.balance_ccu)), rate_dec)
        return sanitize_obj({"manual": res, "budget": sup.get_budget_status()})

    @app.post("/api/session/plan")
    async def api_session_plan(req: PlanRequest) -> dict[str, Any]:
        plan = sup.plan_session(
            profile_name=req.profile,
            gpu=req.gpu,
            model_id=req.model_id,
            duration_minutes=req.duration_minutes,
            is_first_smoke=req.is_first_smoke,
        )
        return sanitize_obj(plan)

    @app.post("/api/session/start")
    async def api_session_start(req: StartSessionRequest) -> JSONResponse:
        if not req.confirmed:
            return JSONResponse(
                status_code=400,
                content={
                    "ok": False,
                    "error": "confirmation_required",
                    "message": "Confirmação explícita obrigatória antes de iniciar runtime GPU no Google Colab.",
                },
            )
        res = await asyncio.to_thread(
            sup.start_session,
            profile_name=req.profile,
            gpu=req.gpu,
            model_id=req.model_id,
            high_mem=req.high_mem,
            drive_cache=req.drive_cache,
            custom_context_length=req.context_length,
            is_first_smoke=req.is_first_smoke,
            explicit_human_approval=True,
        )
        code = 200 if res.get("ok") else 400
        return JSONResponse(status_code=code, content=sanitize_obj(res))

    @app.post("/api/session/start-async")
    async def api_session_start_async(req: StartSessionRequest) -> JSONResponse:
        if not req.confirmed:
            return JSONResponse(
                status_code=400,
                content={
                    "ok": False,
                    "error": "confirmation_required",
                    "message": "Confirmação explícita obrigatória antes de iniciar runtime GPU no Google Colab.",
                },
            )
        res = sup.start_session_async(
            profile_name=req.profile,
            gpu=req.gpu,
            model_id=req.model_id,
            high_mem=req.high_mem,
            drive_cache=req.drive_cache,
            custom_context_length=req.context_length,
            is_first_smoke=req.is_first_smoke,
        )
        return JSONResponse(status_code=202 if res.get("ok") else 409, content=sanitize_obj(res))

    @app.get("/api/session/progress")
    async def api_session_progress() -> dict[str, Any]:
        return sup.get_connection_progress()

    @app.post("/api/session/drive-confirm")
    async def api_drive_confirm(attempt: str):
        if not sup.confirm_drive(attempt):
            raise HTTPException(409, "Esta solicitação de montagem já expirou.")
        return {"ok": True}

    @app.post("/api/session/drive-open")
    async def api_drive_open(attempt: str):
        if not sup.drive_link(attempt):
            raise HTTPException(404, "Esta solicitação de montagem já expirou.")
        await asyncio.to_thread(sup.open_drive_link, attempt)
        return {"ok": True}

    @app.post("/api/session/drive-link")
    async def api_drive_link(attempt: str):
        url = sup.drive_link(attempt)
        if not url:
            raise HTTPException(404, "Esta solicitação de montagem já expirou.")
        return {"url": url}

    @app.post("/api/session/drive-decision")
    async def api_drive_decision(attempt: str, choice: str):
        if not sup.decide_drive(attempt, choice):
            raise HTTPException(404, "Esta solicitação já expirou.")
        return {"ok": True}

    def _media_item(model_id: str) -> dict[str, Any]:
        item = sup.media.get(model_id)
        if not item:
            raise HTTPException(404, "Modelo fora do catálogo de mídia.")
        return item

    @app.get("/api/hf/status")
    async def api_hf_status(model_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(hf_access.status, cfg, _media_item(model_id))

    @app.post("/api/hf/token")
    async def api_hf_token(req: HFTokenRequest) -> JSONResponse:
        token = req.token.strip()
        state = await asyncio.to_thread(hf_access.validate_token, token)
        if state != "ok":
            return JSONResponse(status_code=400, content={"ok": False, "state": state,
                                                          "error": hf_access.MESSAGES[state]})
        await asyncio.to_thread(hf_access.save_token, cfg, token)
        sup.storage.log_event("INFO", "huggingface", "Token de leitura do Hugging Face salvo (DPAPI).")
        return JSONResponse(content={"ok": True})

    @app.delete("/api/hf/token")
    async def api_hf_token_delete() -> dict[str, Any]:
        removed = await asyncio.to_thread(hf_access.delete_token, cfg)
        if removed:
            sup.storage.log_event("INFO", "huggingface", "Token do Hugging Face removido deste PC.")
        return {"ok": True, "removed": removed}

    @app.post("/api/hf/open")
    async def api_hf_open(model_id: str, target: str = "model") -> dict[str, Any]:
        item = _media_item(model_id)
        if target not in ("model", "tokens"):
            raise HTTPException(400, "Destino inválido.")
        url = hf_access.TOKENS_PAGE if target == "tokens" else item.get("official_source", "")
        if not url.startswith("https://huggingface.co/"):
            raise HTTPException(400, "Página oficial indisponível para este modelo.")
        opened = await asyncio.to_thread(sup._open_browser, url)
        return {"ok": True, "opened": opened, "url": url}

    @app.get("/api/mobile/status")
    async def api_mobile_status() -> dict[str, Any]:
        return await asyncio.to_thread(mobile.status)

    @app.post("/api/mobile/enable")
    async def api_mobile_enable() -> JSONResponse:
        try:
            return JSONResponse(content=await asyncio.to_thread(mobile.start))
        except Exception as exc:
            return JSONResponse(status_code=400, content={"ok": False, "error": sanitize_text(str(exc))})

    @app.post("/api/mobile/disable")
    async def api_mobile_disable() -> dict[str, Any]:
        return await asyncio.to_thread(mobile.stop)

    @app.post("/api/mobile/pair-code")
    async def api_mobile_pair_code() -> dict[str, Any]:
        if not mobile.status()["running"]:
            raise HTTPException(409, "Ligue a ponte do celular primeiro.")
        return await asyncio.to_thread(mobile.new_pairing_code)

    @app.delete("/api/mobile/devices/{device_id}")
    async def api_mobile_revoke(device_id: str) -> dict[str, Any]:
        if not await asyncio.to_thread(mobile.revoke, device_id):
            raise HTTPException(404, "Aparelho não encontrado.")
        sup.storage.log_event("INFO", "mobile", "Pareamento de celular revogado.")
        return {"ok": True}

    @app.post("/api/session/cancel-connect")
    async def api_session_cancel_connect() -> dict[str, Any]:
        res = await asyncio.to_thread(sup.cancel_connection_and_stop)
        return sanitize_obj(res)

    @app.post("/api/session/stop")
    async def api_session_stop(req: StopSessionRequest) -> dict[str, Any]:
        res = await asyncio.to_thread(
            sup.stop_active_sessions, session_name=req.session_name, reason=req.reason
        )
        return sanitize_obj(res)

    @app.post("/api/session/emergency-stop")
    async def api_emergency_stop() -> dict[str, Any]:
        res = await asyncio.to_thread(
            sup.stop_active_sessions, session_name=None, reason="emergency_stop_button"
        )
        await asyncio.to_thread(sup.reconcile_orphan_sessions, True)
        return sanitize_obj(res)

    @app.post("/api/session/colab-url")
    async def api_colab_url() -> JSONResponse:
        active = sup.storage.get_active_managed_sessions()
        if not active:
            return JSONResponse(
                status_code=404,
                content={"ok": False, "message": "Nenhuma sessão ativa do Hub para abrir no Colab."},
            )
        sname = active[0]["session_name"]
        ok, url_or_err = await asyncio.to_thread(sup.colab.get_session_browser_url, sname, False)
        return JSONResponse(
            status_code=200 if ok else 400,
            content=sanitize_obj({"ok": ok, "session_name": sname, "url": url_or_err if ok else "", "error": "" if ok else url_or_err}),
        )

    @app.post("/api/agents/prepare")
    async def api_prepare_agent(req: PrepareAgentRequest) -> JSONResponse:
        active = sup.storage.get_active_managed_sessions()
        model_id = active[0]["model_id"] if (active and active[0].get("model_id")) else "qwen3.5:9b"
        prof_name = active[0]["profile"] if active else cfg.colab.default_profile
        prof = cfg.profiles.get(prof_name)
        ctx = prof.context_length if prof else 8192
        max_out = prof.max_output_tokens if prof else 2048
        try:
            argv, _, safe_ws = registry.build_launch_command(
                req.agent,
                workspace=Path(req.workspace),
                model_id=model_id,
                context_length=ctx,
                max_output_tokens=max_out,
                gateway_token=sup.gateway_token,
                allow_protected=req.allow_protected,
            )
            cli_hint = f'aihub launch {req.agent} --workspace "{safe_ws}"'
            return JSONResponse(
                content=sanitize_obj(
                    {
                        "ok": True,
                        "agent": req.agent,
                        "workspace": str(safe_ws),
                        "model_id": model_id,
                        "launch_command": cli_hint,
                        "resolved_argv_preview": argv[0],
                    }
                )
            )
        except Exception as exc:
            return JSONResponse(
                status_code=400,
                content={"ok": False, "error": sanitize_text(str(exc))},
            )

    @app.get("/api/export/json")
    async def api_export_json() -> JSONResponse:
        rows = sup.storage.export_audit_rows()
        return JSONResponse(content={"exported_rows": len(rows), "records": rows})

    @app.get("/api/export/csv")
    async def api_export_csv() -> PlainTextResponse:
        csv_data = sup.storage.export_csv()
        return PlainTextResponse(
            content=csv_data,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="aihub-audit.csv"'},
        )

    # --- Rotas do Desktop Studio (Projetos, Arquivos, Chat Agêntico, Hot-Swap e Integrações) ---

    @app.get("/api/studio/projects")
    async def api_studio_projects() -> dict[str, Any]:
        projects = await asyncio.to_thread(list_discovered_projects, cfg)
        return {"projects": projects}

    @app.post("/api/studio/pick-folder")
    async def api_studio_pick_folder() -> dict[str, Any]:
        chosen = await asyncio.to_thread(open_native_folder_dialog)
        return {"ok": bool(chosen), "path": chosen}

    @app.post("/api/studio/workspace/inspect")
    async def api_workspace_inspect(req: WorkspaceInspectRequest) -> JSONResponse:
        try:
            safe_ws = validate_workspace_path(
                Path(req.workspace), settings=cfg, allow_protected=req.allow_protected
            )
            files = await asyncio.to_thread(list_workspace_files, safe_ws)
            git_info = await asyncio.to_thread(get_workspace_git_info, safe_ws)
            return JSONResponse(
                content={
                    "ok": True,
                    "workspace": str(safe_ws),
                    "name": safe_ws.name,
                    "files": files,
                    "git": git_info,
                }
            )
        except Exception as exc:
            return JSONResponse(status_code=400, content={"ok": False, "error": sanitize_text(str(exc))})

    @app.post("/api/studio/workspace/read-file")
    async def api_workspace_read_file(req: WorkspaceReadFileRequest) -> JSONResponse:
        try:
            safe_ws = validate_workspace_path(
                Path(req.workspace), settings=cfg, allow_protected=req.allow_protected
            )
            doc = await asyncio.to_thread(read_workspace_file, safe_ws, req.path, 1, 1200)
            return JSONResponse(content={"ok": True, **doc})
        except Exception as exc:
            return JSONResponse(status_code=400, content={"ok": False, "error": sanitize_text(str(exc))})

    @app.post("/api/studio/workspace/save-file")
    async def api_workspace_save_file(req: WorkspaceSaveFileRequest) -> JSONResponse:
        try:
            safe_ws = validate_workspace_path(
                Path(req.workspace), settings=cfg, allow_protected=req.allow_protected
            )
            target = _resolve_inside_workspace(safe_ws, req.path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(req.content, encoding="utf-8")
            return JSONResponse(content={"ok": True, "path": req.path})
        except Exception as exc:
            return JSONResponse(status_code=400, content={"ok": False, "error": sanitize_text(str(exc))})

    def view(request: Request, tid: str = "", required=False):
        key = request.headers.get("x-studio-view", "")
        # A ponte do celular identifica o aparelho dentro do processo. Nenhum cliente HTTP alcança este campo.
        owner = request.scope.get("slt_mobile_owner") or (
            hashlib.sha256(key.encode()).hexdigest()[:24] if len(key) >= 32 else "")
        if required and not owner:
            raise HTTPException(400, "Janela privada inválida.")
        if tid.startswith("tmp_") and (not owner or not tid.startswith(f"tmp_{owner}_")):
            raise HTTPException(404, "Chat privado indisponível.")
        return owner

    @app.get("/api/studio/threads")
    async def api_studio_list_threads(request: Request):
        return {"threads": studio.list_threads(view(request))}

    @app.post("/api/studio/private/close")
    async def close_private(request: Request):
        studio.discard_private(view(request, required=True))
        return {"ok": True}

    @app.post("/api/studio/threads")
    async def api_studio_create_thread(req: CreateThreadRequest, request: Request):
        owner = view(request, req.parent_id or "", req.private)
        try:
            return studio.create_thread(req.workspace, req.title, parent_id=req.parent_id,
                                        owner=owner if req.private else "")
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.get("/api/studio/threads/{thread_id}")
    async def api_studio_get_thread(thread_id: str, request: Request):
        view(request, thread_id)
        try:
            return studio.get_thread_detail(thread_id)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.patch("/api/studio/threads/{thread_id}")
    async def change_project(thread_id: str, req: WorkspaceInspectRequest, request: Request):
        view(request, thread_id)
        try:
            return studio.change_workspace(thread_id, req.workspace, req.allow_protected)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/studio/threads/{thread_id}/rename")
    async def rename_chat(thread_id: str, req: RenameThreadRequest, request: Request):
        view(request, thread_id)
        try:
            return studio.rename_thread(thread_id, req.title)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.post("/api/studio/threads/{thread_id}/save")
    async def save_chat(thread_id: str, request: Request):
        view(request, thread_id)
        try:
            return studio.save_private(thread_id)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.delete("/api/studio/threads/{thread_id}")
    async def api_studio_delete_thread(thread_id: str, request: Request):
        view(request, thread_id)
        try:
            studio.delete_thread(thread_id)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"ok": True}

    @app.get("/api/studio/chat-progress")
    async def api_studio_chat_progress(request: Request, thread_id: str = ""):
        view(request, thread_id)
        return sanitize_obj(studio.get_chat_progress(thread_id))

    @app.post("/api/studio/chat-cancel")
    async def api_studio_chat_cancel(request: Request, thread_id: str):
        view(request, thread_id)
        return studio.cancel_active_chat(thread_id)

    @app.post("/api/studio/chat-resume")
    async def api_studio_resume(request: Request, thread_id: str, request_id: str):
        view(request, thread_id)
        try:
            return await studio.resume_chat(thread_id, request_id)
        except GatewayPolicyError as exc:
            return JSONResponse(status_code=exc.status_code, content={"ok": False, "error": exc.message})
        except (ValueError, RuntimeError) as exc:
            return JSONResponse(status_code=409, content={"ok": False, "error": sanitize_text(str(exc))})

    @app.get("/api/studio/threads/{thread_id}/media/{message_id}")
    def studio_artifact(thread_id: str, message_id: int, request: Request):
        view(request, thread_id)
        if request.headers.get("x-csrf-token") != app.state.csrf_token:
            raise HTTPException(403, "Acesso restrito à janela do Studio.")
        try:
            data, ext = studio.artifact(thread_id, message_id)
        except KeyError:
            raise HTTPException(404, "Mídia indisponível.") from None
        return Response(data, media_type="video/mp4" if ext == "mp4" else "image/png",
                        headers={"Cache-Control":"no-store", "Content-Disposition": f'inline; filename="studio-{message_id}.{ext}"'})

    @app.post("/api/studio/chat-async")
    async def api_studio_chat_async(req: StudioChatRequest, request: Request) -> JSONResponse:
        view(request, req.thread_id)
        try:
            res = await studio.start_chat_turn_async(
                thread_id=req.thread_id,
                user_message=req.message,
                generation=req.generation.model_dump(exclude_none=True),
                image=req.image,
                media_request=req.media.model_dump() if req.media else None,
                workspace_path=req.workspace,
                allow_protected=req.allow_protected,
            )
            return JSONResponse(status_code=202, content=sanitize_obj(res))
        except GatewayPolicyError as exc:
            return JSONResponse(status_code=exc.status_code, content={"ok": False, "error": exc.message, "code": exc.code})
        except Exception as exc:
            return JSONResponse(status_code=400, content={"ok": False, "error": sanitize_text(str(exc))})

    @app.post("/api/studio/chat")
    async def api_studio_chat(req: StudioChatRequest, request: Request) -> JSONResponse:
        view(request, req.thread_id)
        try:
            detail = await studio.send_chat_turn(
                thread_id=req.thread_id,
                user_message=req.message,
                generation=req.generation.model_dump(exclude_none=True),
                image=req.image,
                media_request=req.media.model_dump() if req.media else None,
                workspace_path=req.workspace,
                allow_protected=req.allow_protected,
            )
            return JSONResponse(content=detail)
        except GatewayPolicyError as exc:
            return JSONResponse(status_code=exc.status_code, content={"ok": False, "error": exc.message, "code": exc.code})
        except Exception as exc:
            return JSONResponse(status_code=400, content={"ok": False, "error": sanitize_text(str(exc))})

    @app.post("/api/studio/actions/{action_id}/resolve")
    async def api_studio_resolve_action(action_id: str, req: ResolveActionRequest) -> JSONResponse:
        try:
            act = await asyncio.to_thread(studio.resolve_pending_action, action_id, req.approve)
            return JSONResponse(content={"ok": True, "action": act})
        except Exception as exc:
            return JSONResponse(status_code=400, content={"ok": False, "error": sanitize_text(str(exc))})

    @app.post("/api/studio/remote/switch-model-async")
    async def api_studio_switch_model_async(req: SwitchModelRequest) -> JSONResponse:
        import threading as _threading

        if sup.get_connection_progress()["state"] in ("connecting", "switching_model"):
            raise HTTPException(409, "Já existe uma operação de conexão em andamento.")
        sup.begin_switch(req.model_id)

        def _swap_worker() -> None:
            try:
                studio.switch_remote_model(req.model_id, req.context_length, req.drive_cache)
                sup._update_progress(
                    state="connected",
                    stage="ready",
                    percent=100.0,
                    detail=f"Modelo {req.model_id} carregado e pronto!",
                    eta_seconds=0,
                )
            except Exception as exc:
                sup._update_progress(
                    state="failed",
                    detail=sanitize_text(str(exc)),
                    eta_seconds=0,
                )

        _threading.Thread(target=_swap_worker, name="aihub-hotswap-worker", daemon=True).start()
        return JSONResponse(status_code=202, content={"ok": True, "progress": sup.get_connection_progress()})

    @app.post("/api/studio/remote/switch-model")
    async def api_studio_switch_model(req: SwitchModelRequest) -> JSONResponse:
        try:
            res = await asyncio.to_thread(studio.switch_remote_model, req.model_id, req.context_length, req.drive_cache)
            return JSONResponse(content=sanitize_obj(res))
        except Exception as exc:
            return JSONResponse(status_code=400, content={"ok": False, "error": sanitize_text(str(exc))})

    @app.post("/api/studio/remote/telemetry")
    async def api_studio_remote_telemetry() -> JSONResponse:
        res = await asyncio.to_thread(studio.inspect_live_remote_telemetry)
        return JSONResponse(content=sanitize_obj(res))

    @app.get("/api/integrations/status")
    async def api_integrations_status() -> dict[str, Any]:
        return await asyncio.to_thread(integrations.get_status_all)

    @app.get("/api/integrations/github/repos")
    async def api_integrations_github_repos() -> dict[str, Any]:
        repos = await asyncio.to_thread(integrations.list_github_repos, 200)
        return {"repos": repos}

    @app.post("/api/integrations/github/clone")
    async def api_integrations_github_clone(req: GithubCloneRequest) -> JSONResponse:
        try:
            res = await asyncio.to_thread(integrations.clone_github_repo, req.repo_slug, req.target_parent)
            return JSONResponse(content=res)
        except Exception as exc:
            return JSONResponse(status_code=400, content={"ok": False, "error": sanitize_text(str(exc))})

    @app.post("/api/integrations/auth")
    async def api_integrations_auth(req: IntegrationAuthRequest) -> JSONResponse:
        try:
            res = await asyncio.to_thread(integrations.trigger_interactive_auth, req.provider)
            return JSONResponse(content=res)
        except Exception as exc:
            return JSONResponse(status_code=400, content={"ok": False, "error": sanitize_text(str(exc))})

    @app.post("/api/integrations/launch-agent")
    async def api_integrations_launch_agent(req: PrepareAgentRequest) -> JSONResponse:
        try:
            res = await asyncio.to_thread(
                integrations.launch_external_agent_window,
                req.agent,
                req.workspace,
                req.allow_protected,
            )
            return JSONResponse(content=res)
        except Exception as exc:
            return JSONResponse(status_code=400, content={"ok": False, "error": sanitize_text(str(exc))})

    return app


def create_gateway_app(
    settings: AppSettings | None = None,
    supervisor: HubSupervisor | None = None,
) -> FastAPI:
    """Cria Gateway local em 127.0.0.1 com token obrigatório, budget guard, concorrência 1 e tradução Responses API."""
    cfg = settings or load_settings()
    if cfg.hub.bind_host != "127.0.0.1":
        raise RuntimeError("Gateway recusado: bind_host deve ser estritamente 127.0.0.1.")

    sup = supervisor or HubSupervisor(cfg)
    gw = FastAPI(
        title="Smells Like Tech AI Hub — Loopback Inference Gateway",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    gw.state.supervisor = sup

    def _verify_gateway_auth(request: Request) -> str:
        host_hdr = request.headers.get("host", "")
        if not _is_valid_loopback_host(host_hdr):
            raise GatewayPolicyError(403, "host_forbidden", "Gateway restrito a loopback 127.0.0.1.")

        auth_hdr = request.headers.get("authorization", "")
        token = ""
        if auth_hdr.lower().startswith("bearer "):
            token = auth_hdr[7:].strip()
        elif request.headers.get("x-aihub-token"):
            token = request.headers["x-aihub-token"].strip()

        if not token or not hmac.compare_digest(token, sup.gateway_token):
            raise GatewayPolicyError(
                401,
                "invalid_gateway_token",
                "Token local do gateway ausente ou inválido. Inicie o agente via `aihub launch`.",
            )
        return request.headers.get("x-aihub-agent", request.headers.get("user-agent", "local-agent"))[:64]

    @gw.exception_handler(GatewayPolicyError)
    async def handle_policy_error(_req: Request, exc: GatewayPolicyError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": {
                    "code": exc.code,
                    "type": "aihub_policy_error",
                    "message": exc.message,
                }
            },
        )

    @gw.get("/health")
    async def health() -> dict[str, Any]:
        active = sup.storage.get_active_managed_sessions()
        return {
            "ok": True,
            "active_session": active[0]["session_name"] if active else None,
            "model": active[0]["model_id"] if active else None,
        }

    @gw.get("/v1/models")
    async def v1_models(request: Request) -> dict[str, Any]:
        _verify_gateway_auth(request)
        _, snap = sup.preflight_inference_guard()
        models_list = [snap.allowed_model] if snap.allowed_model else [m.id for m in cfg.models]
        return {
            "object": "list",
            "data": [{"id": mid, "object": "model", "owned_by": "slt-aihub"} for mid in models_list if mid],
        }

    @gw.get("/api/tags")
    async def api_tags(request: Request) -> JSONResponse:
        agent_name = _verify_gateway_auth(request)
        status_code, body, _ = await sup.forward_inference_request(
            method="GET", remote_path="/api/tags", json_body=None, agent_name=agent_name
        )
        return JSONResponse(status_code=status_code, content=body if isinstance(body, dict) else {"raw": body})

    @gw.post("/v1/chat/completions")
    async def v1_chat_completions(request: Request) -> JSONResponse:
        agent_name = _verify_gateway_auth(request)
        sess, snap = sup.preflight_inference_guard()
        payload = await request.json()
        normalized = validate_and_normalize_chat_request(
            payload,
            allowed_model=snap.allowed_model,
            max_context_length=snap.max_context_length,
            max_output_tokens=snap.max_output_tokens,
        )
        # No MVP serial via ponte segura, normalizamos stream=False quando transporte é colab_exec
        if snap.transport == "colab_exec":
            normalized["stream"] = False

        status_code, body, latency_ms = await sup.forward_inference_request(
            method="POST",
            remote_path="/v1/chat/completions",
            json_body=normalized,
            agent_name=agent_name,
        )

        if status_code == 200 and normalized.get("stream") and isinstance(body, str):
            sup.storage.record_job(
                {
                    "session_name": sess.get("session_name"),
                    "agent_name": sanitize_text(agent_name),
                    "model_id": normalized["model"],
                    "finished_at_utc": None,
                    "status": "succeeded_stream",
                    "latency_ms": latency_ms,
                }
            )
            return Response(content=body, media_type="text/event-stream")

        metrics: dict[str, Any] = {}
        if status_code == 200 and isinstance(body, dict):
            metrics = inspect_chat_completion_metrics(body)

        sup.storage.record_job(
            {
                "session_name": sess.get("session_name"),
                "agent_name": sanitize_text(agent_name),
                "model_id": normalized["model"],
                "finished_at_utc": None,
                "status": "succeeded" if status_code == 200 else f"http_{status_code}",
                "latency_ms": latency_ms,
                **metrics,
            }
        )
        return JSONResponse(
            status_code=status_code,
            content=body if isinstance(body, dict) else {"error": {"message": sanitize_text(str(body))}},
        )

    @gw.post("/v1/responses")
    async def v1_responses(request: Request) -> Response:
        agent_name = _verify_gateway_auth(request)
        sess, snap = sup.preflight_inference_guard()
        payload = await request.json()
        wants_stream = bool(payload.get("stream", False))

        chat_req = responses_request_to_chat_request(payload)
        normalized = validate_and_normalize_chat_request(
            chat_req,
            allowed_model=snap.allowed_model,
            max_context_length=snap.max_context_length,
            max_output_tokens=snap.max_output_tokens,
        )
        normalized["stream"] = False

        status_code, body, latency_ms = await sup.forward_inference_request(
            method="POST",
            remote_path="/v1/chat/completions",
            json_body=normalized,
            agent_name=agent_name,
        )
        if status_code != 200 or not isinstance(body, dict):
            return JSONResponse(
                status_code=status_code,
                content=body if isinstance(body, dict) else {"error": {"message": sanitize_text(str(body))}},
            )

        metrics = inspect_chat_completion_metrics(body)
        sup.storage.record_job(
            {
                "session_name": sess.get("session_name"),
                "agent_name": sanitize_text(agent_name),
                "model_id": normalized["model"],
                "status": "succeeded",
                "latency_ms": latency_ms,
                **metrics,
            }
        )

        resp_obj = chat_response_to_responses_object(body, model=normalized["model"])
        if wants_stream:
            sse_text = responses_object_to_sse_stream(resp_obj)
            return Response(content=sse_text, media_type="text/event-stream")
        return JSONResponse(status_code=200, content=resp_obj)

    @gw.post("/api/chat")
    async def ollama_api_chat(request: Request) -> JSONResponse:
        agent_name = _verify_gateway_auth(request)
        sess, snap = sup.preflight_inference_guard()
        payload = await request.json()
        normalized = enforce_ollama_request_limits(
            payload,
            allowed_model=snap.allowed_model,
            max_context_length=snap.max_context_length,
            max_output_tokens=snap.max_output_tokens,
        )
        normalized["stream"] = False
        status_code, body, latency_ms = await sup.forward_inference_request(
            method="POST",
            remote_path="/api/chat",
            json_body=normalized,
            agent_name=agent_name,
        )
        sup.storage.record_job(
            {
                "session_name": sess.get("session_name"),
                "agent_name": sanitize_text(agent_name),
                "model_id": normalized["model"],
                "status": "succeeded" if status_code == 200 else f"http_{status_code}",
                "latency_ms": latency_ms,
            }
        )
        return JSONResponse(
            status_code=status_code,
            content=body if isinstance(body, dict) else {"error": sanitize_text(str(body))},
        )

    @gw.post("/api/generate")
    async def ollama_api_generate(request: Request) -> JSONResponse:
        agent_name = _verify_gateway_auth(request)
        sess, snap = sup.preflight_inference_guard()
        payload = await request.json()
        normalized = enforce_ollama_request_limits(
            payload,
            allowed_model=snap.allowed_model,
            max_context_length=snap.max_context_length,
            max_output_tokens=snap.max_output_tokens,
        )
        normalized["stream"] = False
        status_code, body, latency_ms = await sup.forward_inference_request(
            method="POST",
            remote_path="/api/generate",
            json_body=normalized,
            agent_name=agent_name,
        )
        sup.storage.record_job(
            {
                "session_name": sess.get("session_name"),
                "agent_name": sanitize_text(agent_name),
                "model_id": normalized["model"],
                "status": "succeeded" if status_code == 200 else f"http_{status_code}",
                "latency_ms": latency_ms,
            }
        )
        return JSONResponse(
            status_code=status_code,
            content=body if isinstance(body, dict) else {"error": sanitize_text(str(body))},
        )

    return gw
