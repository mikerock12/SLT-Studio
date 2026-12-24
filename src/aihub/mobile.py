"""Ponte móvel do Studio: controle pelo celular na rede local.

Separada do painel (que continua só em 127.0.0.1). Escuta HTTPS apenas no IP
privado do PC, aceita somente clientes de redes privadas e exige um token por
aparelho, emitido em um pareamento com código de uso único exibido no PC.

O código nunca trafega: o celular prova que o conhece com
HMAC-SHA256(código, "slt-pair-v1|" + impressão SHA-256 do certificado visto na
mesma conexão TLS). Um intermediário com outro certificado não completa o
pareamento. Depois, o app fixa essa impressão em todas as conexões.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import re
import secrets
import socket
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

import httpx
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from aihub import benchmarks, preferences
from aihub.settings import sanitize_obj, sanitize_text
from aihub.storage import apply_local_user_acl, to_utc_iso

DEFAULT_PORT = 8766
PAIR_SECONDS = 180
PAIR_ATTEMPTS = 5
CODE_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"  # Crockford, sem I, L, O, U
PROOF_LABEL = "slt-pair-v1|"


def normalize_code(code: str) -> str:
    table = str.maketrans({"I": "1", "L": "1", "O": "0"})
    return "".join(ch for ch in code.upper().translate(table) if ch in CODE_ALPHABET)


def pairing_proof(code: str, fingerprint_hex: str) -> str:
    return hmac.new(normalize_code(code).encode(), (PROOF_LABEL + fingerprint_hex.lower()).encode(),
                    hashlib.sha256).hexdigest()


def client_allowed(host: str | None) -> bool:
    """Somente redes privadas/locais. Nunca endereços públicos."""
    try:
        ip = ipaddress.ip_address(host or "")
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_private or ip.is_loopback or ip.is_link_local


def detect_lan_ip() -> str | None:
    """IP da interface de saída padrão. UDP connect não envia pacotes."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            ip = s.getsockname()[0]
    except OSError:
        return None
    addr = ipaddress.ip_address(ip)
    return ip if addr.is_private and not addr.is_loopback else None


class MobileGateway:
    """Estado da ponte: certificado, aparelhos pareados, código ativo e servidor."""

    def __init__(self, settings, supervisor, studio):
        self.settings = settings
        self.sup = supervisor
        self.studio = studio
        self.dir = Path(settings.storage.state_dir) / "mobile"
        self.lock = threading.Lock()
        self._pairing: dict[str, Any] | None = None
        self._server = None
        self._thread: threading.Thread | None = None
        self.host: str | None = None
        self.port = DEFAULT_PORT
        self.plans: dict[str, tuple[float, dict[str, Any]]] = {}
        self.panel = None  # app do painel, usado pelas rotas liberadas em PANEL_ROUTES

    # --- arquivos locais ------------------------------------------------------------
    def _path(self, name: str) -> Path:
        self.dir.mkdir(parents=True, exist_ok=True)
        try:
            apply_local_user_acl(self.dir)
        except Exception:
            pass
        return self.dir / name

    def _read(self, name: str, default):
        path = self.dir / name
        try:
            return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else default
        except (OSError, ValueError):
            return default

    def _write(self, name: str, data) -> None:
        path = self._path(name)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)

    # --- certificado ------------------------------------------------------------------
    def ensure_certificate(self) -> tuple[Path, Path]:
        cert, key = self._path("tls-cert.pem"), self._path("tls-key.pem")
        if cert.is_file() and key.is_file():
            return cert, key
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import NameOID

        private = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "SLT AI Hub Studio")])
        now = datetime.now(timezone.utc)
        certificate = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
                       .public_key(private.public_key()).serial_number(x509.random_serial_number())
                       .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=3650))
                       .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
                       .sign(private, hashes.SHA256()))
        key.write_bytes(private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                              serialization.NoEncryption()))
        cert.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
        for path in (cert, key):
            try:
                apply_local_user_acl(path)
            except Exception:
                pass
        return cert, key

    @property
    def fingerprint(self) -> str:
        from cryptography import x509
        from cryptography.hazmat.primitives import serialization
        cert, _ = self.ensure_certificate()
        der = x509.load_pem_x509_certificate(cert.read_bytes()).public_bytes(serialization.Encoding.DER)
        return hashlib.sha256(der).hexdigest()

    # --- aparelhos --------------------------------------------------------------------
    @staticmethod
    def private_owner(device_id: str) -> str:
        """Dono dos chats privados deste aparelho (só hex: seguro para o GLOB do SQLite)."""
        return "m" + hashlib.sha256(f"mobile:{device_id}".encode()).hexdigest()[:23]

    def discard_private(self, device_id: str) -> None:
        self.studio.discard_private(self.private_owner(device_id))

    def devices(self) -> list[dict[str, Any]]:
        return [{k: d[k] for k in ("id", "name", "paired_at_utc", "last_seen_utc") if k in d}
                for d in self._read("devices.json", [])]

    def revoke(self, device_id: str) -> bool:
        with self.lock:
            items = self._read("devices.json", [])
            kept = [d for d in items if d["id"] != device_id]
            self._write("devices.json", kept)
        self.discard_private(device_id)
        return len(kept) != len(items)

    def authenticate(self, token: str) -> dict[str, Any] | None:
        if not token:
            return None
        digest = hashlib.sha256(token.encode()).hexdigest()
        with self.lock:
            items = self._read("devices.json", [])
            for d in items:
                if hmac.compare_digest(d["token_sha256"], digest):
                    if not d.get("last_seen_utc") or d["last_seen_utc"][:16] != to_utc_iso()[:16]:
                        d["last_seen_utc"] = to_utc_iso()
                        self._write("devices.json", items)
                    return d
        return None

    # --- pareamento -------------------------------------------------------------------
    def new_pairing_code(self) -> dict[str, Any]:
        raw = "".join(secrets.choice(CODE_ALPHABET) for _ in range(10))
        with self.lock:
            self._pairing = {"code": raw, "expires": time.monotonic() + PAIR_SECONDS, "attempts": 0}
        return {"code": raw[:5] + "-" + raw[5:], "expires_in": PAIR_SECONDS,
                "address": f"{self.host}:{self.port}" if self.host else None,
                "fingerprint": self.short_fingerprint()}

    def pairing_open(self) -> bool:
        with self.lock:
            return bool(self._pairing and time.monotonic() < self._pairing["expires"])

    def pair(self, proof: str, device_name: str) -> dict[str, Any]:
        with self.lock:
            p = self._pairing
            if not p or time.monotonic() >= p["expires"]:
                self._pairing = None
                raise PermissionError("Nenhum código ativo. Gere um novo código no Studio do PC.")
            p["attempts"] += 1
            expected = pairing_proof(p["code"], self.fingerprint)
            if not hmac.compare_digest(expected, proof.lower()):
                if p["attempts"] >= PAIR_ATTEMPTS:
                    self._pairing = None
                raise PermissionError("Código incorreto ou conexão não confiável.")
            self._pairing = None  # uso único
            token = secrets.token_urlsafe(32)
            device = {"id": uuid.uuid4().hex[:12], "name": device_name[:60] or "Celular",
                      "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
                      "paired_at_utc": to_utc_iso(), "last_seen_utc": to_utc_iso()}
            items = self._read("devices.json", [])
            items.append(device)
            self._write("devices.json", items)
        self.sup.storage.log_event("INFO", "mobile", f"Celular pareado: {sanitize_text(device['name'])}.")
        return {"device_id": device["id"], "token": token, "fingerprint": self.fingerprint}

    def short_fingerprint(self) -> str:
        fp = self.fingerprint.upper()
        return " ".join(fp[i:i + 4] for i in range(0, 16, 4))

    # --- planos de sessão confirmados pelo celular -----------------------------------
    def remember_plan(self, plan: dict[str, Any]) -> str:
        plan_id = secrets.token_urlsafe(12)
        now = time.monotonic()
        with self.lock:
            self.plans = {k: v for k, v in self.plans.items() if now - v[0] < 300}
            self.plans[plan_id] = (now, plan)
        return plan_id

    def take_plan(self, plan_id: str) -> dict[str, Any] | None:
        with self.lock:
            item = self.plans.pop(plan_id, None)
        if not item or time.monotonic() - item[0] > 300:
            return None
        return item[1]

    # --- sessão e catálogo, iguais na rede local e pela conta Google ------------------
    def connection(self) -> dict[str, Any]:
        progress = self.sup.get_connection_progress()
        return sanitize_obj({k: progress.get(k) for k in (
            "state", "stage", "percent", "detail", "eta_seconds", "bytes_done", "bytes_total", "speed_mbps",
            "download_phase", "model_id", "requested_gpu", "detected_gpu", "elapsed_seconds", "signal_age_seconds",
            "machine", "steps")})

    def catalog(self) -> list[dict[str, Any]]:
        # Modelos uncensored só aparecem depois da confirmação de maioridade feita no PC.
        adult_ok = self.sup.adult_visible()
        common = ("id", "min_free_vram_gib", "min_ram_gib", "download_size_gb", "license", "commercial_use", "quantization", "note", "adult")
        measured = benchmarks.summary(self.sup.storage)
        media, chat = [], []
        for m in self.sup.media.values():
            if m.get("adult") and not adult_ok:
                continue
            ref = {} if m.get("adult") else m.get("reference") or {}
            media.append({**{k: m.get(k) for k in common}, "category": m["category"], "gated": bool(m.get("gated")),
                          "name": m["name"] + (" · uncensored" if m.get("adult") else ""), "defaults": m["defaults"],
                          "benchmarks": m.get("benchmarks") or [], "durations": m.get("durations") or [], "audio": bool(m.get("audio")), "segment_frames": m.get("segment_frames"),
                          "quick": m.get("quick"),
                          "local_benchmarks": measured.get(m["id"], []), "reference": bool(ref), "first_frame": bool(ref.get("first_frame"))})
        for m in self.settings.models:
            if m.adult and not adult_ok:
                continue
            chat.append({**{k: getattr(m, k, None) for k in common}, "category": "Chat", "vision": m.vision,
                         "name": (m.display_name or m.id) + (" · uncensored" if m.adult else ""),
                         "defaults": {"temperature": 0.1, "top_p": 0.95, "max_tokens": 4096, "context": 16384}})
        return media + chat

    def plan(self, gpu: str, model_id: str, minutes: int = 60, high_mem: bool = False) -> dict[str, Any]:
        """Simula o custo e devolve um plano de uso único, que a pessoa precisa confirmar."""
        result = sanitize_obj(self.sup.plan_session(gpu=gpu, model_id=model_id, duration_minutes=minutes,
                                                  high_mem=high_mem))
        result["plan_id"] = self.remember_plan({"gpu": gpu, "model_id": model_id, "high_mem": high_mem,
                                                "viable": result.get("viable")})
        return result

    def start_planned(self, plan_id: str, *, confirmed: bool, origin: str = "pelo celular",
                      wait_minutes: int | None = None) -> dict[str, Any]:
        plan = self.take_plan(plan_id)
        if not confirmed or not plan:
            raise ValueError("Simule o custo e confirme no celular antes de alocar a GPU.")
        if not plan["viable"]:
            raise ValueError("O plano não cabe no orçamento ou na GPU escolhida.")
        saved = preferences.load(self.settings)["models"].get(plan["model_id"]) or {}
        extra = {"custom_context_length": int(saved["context"])} if saved.get("context") else {}
        if wait_minutes is not None:
            extra["wait_minutes"] = wait_minutes
        res = self.sup.start_session_async(gpu=plan["gpu"], model_id=plan["model_id"], high_mem=plan["high_mem"], **extra)
        self.sup.storage.log_event("INFO", "mobile", f"Sessão {plan['gpu']} solicitada {origin}.")
        return res

    def switch_model(self, model_id: str) -> dict[str, Any]:
        sup = self.sup
        if sup.get_connection_progress()["state"] in ("connecting", "switching_model"):
            return {"ok": False, "error": "Já existe uma conexão em andamento."}
        saved = preferences.load(self.settings)["models"].get(model_id) or {}
        sup.begin_switch(model_id)

        def worker():
            try:
                self.studio.switch_remote_model(model_id, int(saved.get("context") or 16384))
                sup._update_progress(state="connected", stage="ready", percent=100.0,
                                     detail=f"Modelo {model_id} pronto.", eta_seconds=0)
            except Exception as exc:
                sup._update_progress(state="failed", detail=sanitize_text(str(exc)), eta_seconds=0)

        threading.Thread(target=worker, name="aihub-mobile-switch", daemon=True).start()
        return {"ok": True}

    # --- servidor ---------------------------------------------------------------------
    def config(self) -> dict[str, Any]:
        return self._read("config.json", {"enabled": False, "port": DEFAULT_PORT})

    def status(self) -> dict[str, Any]:
        running = bool(self._thread and self._thread.is_alive())
        return {"enabled": self.config().get("enabled", False), "running": running,
                "address": f"{self.host}:{self.port}" if running else None,
                "fingerprint": self.short_fingerprint() if running else None,
                "pairing_open": self.pairing_open(), "devices": self.devices()}

    def start(self, persist: bool = True) -> dict[str, Any]:
        import uvicorn

        if self._thread and self._thread.is_alive():
            return self.status()
        host = detect_lan_ip()
        if not host:
            raise RuntimeError("Não encontrei um IP de rede local privado. Conecte o PC ao Wi-Fi/rede de casa.")
        port = int(self.config().get("port", DEFAULT_PORT))
        cert, key = self.ensure_certificate()
        app = create_mobile_app(self)
        cfg = uvicorn.Config(app, host=host, port=port, ssl_certfile=str(cert), ssl_keyfile=str(key),
                             log_level="warning", access_log=False, proxy_headers=False,
                             server_header=False, date_header=False)
        server = uvicorn.Server(cfg)
        server.install_signal_handlers = lambda: None  # thread secundária
        self._server, self.host, self.port = server, host, port
        self._thread = threading.Thread(target=server.run, name="aihub-mobile", daemon=True)
        self._thread.start()
        for _ in range(50):
            if server.started or not self._thread.is_alive():
                break
            time.sleep(0.1)
        if not server.started:
            self._thread = None
            raise RuntimeError(f"A porta {port} não pôde ser aberta em {host}. Feche o outro programa ou mude a porta.")
        if persist:
            self._write("config.json", {**self.config(), "enabled": True, "port": port})
        self.sup.storage.log_event("INFO", "mobile", f"Ponte móvel ativa em {host}:{port} (HTTPS, rede local).")
        return self.status()

    def stop(self, persist: bool = True) -> dict[str, Any]:
        if self._server:
            self._server.should_exit = True
        if self._thread:
            self._thread.join(timeout=5)
        self._server = self._thread = None
        with self.lock:
            self._pairing = None
        for d in self._read("devices.json", []):
            self.discard_private(d["id"])
        if persist:
            self._write("config.json", {**self.config(), "enabled": False})
            self.sup.storage.log_event("INFO", "mobile", "Ponte móvel desligada.")
        return self.status()


# --- Painel espelhado ---------------------------------------------------------------------
# O celular pareado usa as mesmas rotas do painel, mas só as desta lista. Ficam de fora:
# leitura e gravação livre de arquivos, chaves e tokens, cadastro 18+, contas Google,
# pareamento, instalação de programas, atualização do Studio e início de GPU sem simulação.
PANEL_ROUTES = {
    "GET": (r"session/progress", r"studio/threads", r"studio/threads/\w+", r"studio/chat-progress", r"studio/projects",
            r"engines", r"engines/provider-models", r"preferences", r"memory/status", r"hf/status", r"sync/status",
            r"colab/account/stats", r"integrations/status"),
    "POST": (r"usage/manual", r"studio/threads", r"studio/threads/\w+/(rename|save)", r"studio/threads/\w+/media/\d+/rating",
             r"studio/chat-(cancel|resume)", r"studio/actions/[\w-]+/resolve", r"studio/remote/telemetry",
             r"engines/select", r"preferences/models", r"memory/enable", r"sync/(enable|mirror)"),
    "PATCH": (r"studio/threads/\w+",),
    "DELETE": (r"studio/threads/\w+",),
}


def panel_allowed(method: str, path: str) -> bool:
    return any(re.fullmatch(rule, path, re.ASCII) for rule in PANEL_ROUTES.get(method, ()))


# --- API móvel ----------------------------------------------------------------------------

class PairRequest(BaseModel):
    proof: str = Field(pattern=r"^[0-9a-fA-F]{64}$")
    device_name: str = Field(default="Celular", max_length=60)


class MobilePlanRequest(BaseModel):
    gpu: str
    model_id: str
    duration_minutes: int = Field(default=60, ge=10, le=240)
    high_mem: bool = False


class MobileStartRequest(BaseModel):
    plan_id: str
    confirmed: bool = False
    wait_minutes: int | None = Field(default=None, ge=0, le=240)


class MobileSwitchRequest(BaseModel):
    model_id: str


class MobileThreadRequest(BaseModel):
    title: str = Field(default="Criado no celular", max_length=80)
    private: bool = False
    workspace: str = Field(default="", max_length=400)
    parent_id: str | None = Field(default=None, max_length=64)


class MobileChatRequest(BaseModel):
    thread_id: str
    # Mídia continua limitada a 4.000 caracteres; no chat cabe também um arquivo de texto de 32 KiB.
    message: str = Field(min_length=1, max_length=40_000)
    allow_protected: bool = False
    reference: str | None = Field(default=None, max_length=2_800_000)
    reference_mode: Literal["preserve", "reinterpret"] = "preserve"


def create_mobile_app(gw: MobileGateway) -> FastAPI:
    sup, studio, cfg = gw.sup, gw.studio, gw.settings
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    open_paths = {"/m/hello", "/m/pair"}

    @app.middleware("http")
    async def guard(request: Request, call_next):
        if not client_allowed(request.client.host if request.client else None):
            return JSONResponse(status_code=403, content={"error": "Somente rede local."})
        if request.url.path not in open_paths:
            auth = request.headers.get("authorization", "")
            token = auth[7:] if auth.lower().startswith("bearer ") else ""
            device = await asyncio.to_thread(gw.authenticate, token)
            if not device:
                return JSONResponse(status_code=401, content={"error": "Aparelho não pareado. Pareie de novo."})
            request.state.device = device
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.get("/m/hello")
    async def hello():
        # api 2: lista de chats com privados por aparelho (Studio 1.3.1).
        # api 3: painel espelhado, andamento detalhado e exclusão de chats (Studio 1.5.0).
        return {"app": "SLT AI Hub Studio", "api": 3, "pairing_open": gw.pairing_open()}

    @app.post("/m/pair")
    async def pair(req: PairRequest):
        try:
            return await asyncio.to_thread(gw.pair, req.proof, req.device_name)
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from None

    @app.get("/m/status")
    async def status():
        budget = await asyncio.to_thread(sup.get_budget_status)
        active = [s for s in sup.storage.get_active_managed_sessions() if s.get("status") == "active"]
        session = active[0] if active else None
        keep = ("observed_balance_ccu", "observed_rate_ccu_per_hour", "freshness", "sampled_at_local",
                "usable_balance_ccu", "reserve_ccu", "source", "cycle_consumed_ccu", "monthly_cap_ccu")
        return sanitize_obj({
            "budget": {k: budget.get(k) for k in keep},
            "session": {**{k: session.get(k) for k in ("session_name", "model_id", "status",
                                                        "lease_expires_at_utc", "started_at_utc", "transport",
                                                        "vram_total_mib", "vram_free_mib", "ram_total_mib")},
                        "gpu": session.get("detected_gpu") or session.get("requested_gpu") or "GPU"} if session else None,
            "progress": gw.connection(),
        })

    @app.post("/m/usage/refresh")
    async def refresh_usage():
        res = await asyncio.to_thread(sup.refresh_usage)
        return {"ok": bool(res.get("ok")), "error": sanitize_text(res.get("error") or "")}

    @app.get("/m/models")
    async def models():
        return {"models": gw.catalog(), "gpus": ["T4", "L4", "G4", "A100", "H100"],
                "settings": preferences.load(cfg)["models"]}

    @app.post("/m/session/plan")
    async def plan(req: MobilePlanRequest):
        return await asyncio.to_thread(gw.plan, req.gpu, req.model_id, req.duration_minutes, req.high_mem)

    @app.post("/m/session/start")
    async def start(req: MobileStartRequest):
        try:
            res = gw.start_planned(req.plan_id, confirmed=req.confirmed, wait_minutes=req.wait_minutes)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        return JSONResponse(status_code=202 if res.get("ok") else 409, content=sanitize_obj(res))

    @app.post("/m/session/switch")
    async def switch(req: MobileSwitchRequest):
        res = gw.switch_model(req.model_id)
        return JSONResponse(status_code=202 if res["ok"] else 409, content=res)

    @app.post("/m/session/cancel")
    async def cancel():
        return sanitize_obj(await asyncio.to_thread(sup.cancel_connection_and_stop))

    @app.post("/m/session/stop")
    async def stop():
        return sanitize_obj(await asyncio.to_thread(sup.stop_active_sessions, session_name=None,
                                                    reason="mobile_user_stop"))

    @app.post("/m/session/emergency")
    async def emergency():
        res = await asyncio.to_thread(sup.stop_active_sessions, session_name=None, reason="mobile_emergency_stop")
        await asyncio.to_thread(sup.reconcile_orphan_sessions, True)
        return sanitize_obj(res)

    def owner(request: Request) -> str:
        return gw.private_owner(request.state.device["id"])

    @app.get("/m/threads")
    async def threads(request: Request):
        mine = f"tmp_{owner(request)}_"
        items = []
        for t in studio.list_threads(owner(request)):
            tid = str(t.get("id", ""))
            if tid.startswith("tmp_") and not tid.startswith(mine):
                continue
            items.append({"id": tid, "title": t.get("title") or "Conversa", "private": tid.startswith("tmp_"),
                          "updated_at_utc": t.get("updated_at_utc"), "active": bool(t.get("active")),
                          "workspace": bool(t.get("workspace_path")), "parent_id": t.get("parent_id"),
                          "project": re.split(r"[\\/]", t.get("workspace_path") or "")[-1], "job": t.get("job")})
        return {"threads": sanitize_obj(items[:80])}

    @app.post("/m/threads")
    async def new_thread(req: MobileThreadRequest, request: Request):
        try:
            if req.parent_id:
                _thread(request, req.parent_id)
            t = studio.create_thread(req.workspace, req.title, parent_id=req.parent_id,
                                     owner=owner(request) if req.private else "")
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        return {**t, "private": req.private}

    @app.post("/m/threads/{thread_id}/save")
    async def save_private(thread_id: str, request: Request):
        _thread(request, thread_id)
        try:
            return studio.save_private(thread_id)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None

    @app.delete("/m/threads/{thread_id}")
    async def discard(thread_id: str, request: Request):
        _thread(request, thread_id)
        try:
            studio.delete_thread(thread_id, closing=thread_id.startswith("tmp_"))
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        return {"ok": True}

    @app.post("/m/private/close")
    async def close_private(request: Request):
        gw.discard_private(request.state.device["id"])
        return {"ok": True}

    @app.post("/m/unpair")
    async def unpair(request: Request):
        await asyncio.to_thread(gw.revoke, request.state.device["id"])
        return {"ok": True}

    def _thread(request: Request, thread_id: str) -> dict[str, Any]:
        if thread_id.startswith("tmp_") and not thread_id.startswith(f"tmp_{owner(request)}_"):
            raise HTTPException(404, "Chat indisponível.")
        try:
            return studio.get_thread_detail(thread_id)
        except KeyError:
            raise HTTPException(404, "Chat não encontrado.") from None

    @app.get("/m/threads/{thread_id}")
    async def thread(thread_id: str, request: Request):
        detail = _thread(request, thread_id)
        messages = [{"id": m.get("id"), "role": m.get("role"), "content": m.get("content", ""),
                     "media": (m.get("metrics") or {}).get("media"),
                     "error": bool((m.get("metrics") or {}).get("media_error")),
                     "attachment": (m.get("metrics") or {}).get("attachment"),
                     "reasoning": m.get("reasoning") or "", "model_id": m.get("model_id"),
                     "tools": [e.get("label", "") for e in m.get("tool_events") or []],
                     "actions": m.get("actions") or [],
                     "metrics": {k: (m.get("metrics") or {}).get(k)
                                 for k in ("tokens_per_second", "wall_seconds", "estimated_ccu", "benchmark")},
                     "created_at_utc": m.get("created_at_utc")}
                    for m in detail.get("messages", []) if m.get("role") in ("user", "assistant")]
        info = detail.get("thread") or {}
        progress = detail.get("progress") or {}
        return sanitize_obj({"thread": {"id": thread_id, "title": info.get("title"),
                                        "private": thread_id.startswith("tmp_"),
                                        "updated_at_utc": info.get("updated_at_utc"),
                                        "active": bool(progress.get("active")),
                                        "workspace": bool(info.get("workspace_path")),
                                        "workspace_path": info.get("workspace_path") or ""},
                             "progress": progress, "messages": messages[-80:]})

    @app.get("/m/threads/{thread_id}/media/{message_id}")
    def media(thread_id: str, message_id: int, request: Request):
        _thread(request, thread_id)
        try:
            data, ext = studio.artifact(thread_id, message_id)
        except KeyError:
            raise HTTPException(404, "Mídia indisponível.") from None
        return Response(data, media_type="video/mp4" if ext == "mp4" else "image/png")

    @app.post("/m/chat")
    async def chat(req: MobileChatRequest, request: Request):
        _thread(request, req.thread_id)
        try:
            sup.preflight_inference_guard()
        except Exception as exc:
            raise HTTPException(409, sanitize_text(str(exc)) or "Conecte uma GPU primeiro.") from None
        try:
            res = await studio.send_message(req.thread_id, req.message, image=req.reference,
                                            image_mode=req.reference_mode, allow_protected=req.allow_protected)
        except Exception as exc:
            raise HTTPException(400, sanitize_text(str(exc))) from None
        return JSONResponse(status_code=202, content=sanitize_obj(res))

    @app.get("/m/chat/progress")
    async def chat_progress(thread_id: str, request: Request):
        _thread(request, thread_id)
        return sanitize_obj(studio.get_chat_progress(thread_id))

    @app.post("/m/chat/cancel")
    async def chat_cancel(thread_id: str, request: Request):
        _thread(request, thread_id)
        return studio.cancel_active_chat(thread_id)

    @app.api_route("/m/pc/{path:path}", methods=["GET", "POST", "PATCH", "DELETE"])
    async def panel(path: str, request: Request):
        if gw.panel is None or not panel_allowed(request.method, path):
            raise HTTPException(404, "Recurso disponível só no PC.")
        body = await request.body()
        if len(body) > 64 * 1024:
            raise HTTPException(413, "Pedido grande demais.")
        me = owner(request)

        async def inside(scope, receive, send):
            await gw.panel({**scope, "slt_mobile_owner": me}, receive, send)

        # Chamada dentro do processo: nada passa pela rede e o token do celular não chega ao painel.
        state = gw.panel.state
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=inside), base_url="http://127.0.0.1") as client:
            res = await client.request(request.method, "/api/" + path, params=request.query_params, content=body or None,
                                       cookies={"aihub_session": state.session_secret}, timeout=120,
                                       headers={"X-CSRF-Token": state.csrf_token, "Content-Type": "application/json"})
        return Response(res.content, status_code=res.status_code, media_type="application/json")

    return app
