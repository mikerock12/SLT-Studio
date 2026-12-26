"""PC e celular juntos pela pasta oculta do app no Google Drive da mesma conta.

Sem servidor e sem porta aberta: cada aparelho grava o próprio estado num arquivo
JSON na ``appDataFolder`` (só o SLT Studio, com a conta da própria pessoa, enxerga
essa pasta) e lê o arquivo do outro. Arquivos:

* ``device-pc.json`` e ``device-android.json``: ligado/desligado (pela hora da última
  gravação), máquina do Colab, modelo, saldo e trabalhos em andamento.
* ``commands-pc.json``: pedidos que o celular faz ao PC (parar um trabalho, parar a
  máquina, mandar mensagem num chat, trocar de modelo, simular e confirmar uma GPU). O PC executa pelas mesmas
  travas do painel (orçamento, uncensored, bloqueio de menores) e registra a resposta.
* ``chats-pc.json``: títulos e textos dos chats salvos recentes. Só existe com a opção
  "Mostrar os chats no celular" ligada no PC; desligar esvazia o arquivo.

Um aparelho conta como desligado quando não grava há mais de ``OFFLINE_AFTER_S``.
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable

import httpx

FILES_URI = "https://www.googleapis.com/drive/v3/files"
UPLOAD_URI = "https://www.googleapis.com/upload/drive/v3/files"
HEARTBEAT_S = 20
OFFLINE_AFTER_S = 90
MAX_COMMANDS = 50
DRIVE_PAUSE = ("Sincronização pausada. Confira o acesso e a cota gratuita do Drive. "
               "Para tentar novamente, desligue e ligue a sincronização.")
ALLOWED_ACTIONS = {"stop_job", "resume_job", "stop_session", "send_message", "switch_model", "refresh_usage",
                   "new_chat", "rename_chat", "delete_chat", "plan_session", "start_session", "cancel_connect"}
MAX_CHATS_BYTES = 400 * 1024


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def public_job(thread_id: str, progress: dict[str, Any]) -> dict[str, Any]:
    """Reconstrói o andamento sem exportar caminhos, argumentos de ferramentas ou texto do modelo."""
    step, total = progress.get("step", 0), progress.get("max_steps", 0)
    pct = progress.get("percent")
    if progress.get("resumable"):
        detail = "Pedido interrompido"
    elif progress.get("cancelled"):
        detail = "Interrompendo"
    elif not progress.get("active"):
        detail = "Encerrado"
    elif progress.get("phase_label"):
        # Texto fixo do Studio (etapa em execução), sem nomes de arquivos nem argumentos.
        detail = str(progress["phase_label"])[:90]
    elif progress.get("media") and not step:
        detail = "Gerando mídia"
    elif step and total:
        detail = f"Etapa {step} de {total}"
    else:
        detail = "Aguardando"
    return {"thread_id": thread_id, "active": bool(progress.get("active")), "detail": detail,
            "resumable": bool(progress.get("resumable")), "attempts": progress.get("attempts", 1),
            "request_id": progress.get("request_id", ""),
            "step": step, "max_steps": total, "percent": pct,
            "eta_seconds": progress.get("eta_seconds"), "elapsed_seconds": progress.get("elapsed_seconds"),
            "ccu_spent": progress.get("ccu_spent"), "ccu_total": progress.get("ccu_total")}


def is_online(doc: dict[str, Any] | None, now: float | None = None) -> bool:
    if not doc or not doc.get("updated_at"):
        return False
    try:
        ts = datetime.strptime(doc["updated_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return False
    return (now or time.time()) - ts <= OFFLINE_AFTER_S and doc.get("online", True)


def validate_command(cmd: Any) -> dict[str, Any] | None:
    """Só pedidos conhecidos, com argumentos simples e curtos."""
    if not isinstance(cmd, dict) or not isinstance(cmd.get("action"), str) or cmd["action"] not in ALLOWED_ACTIONS:
        return None
    cid = str(cmd.get("id") or "")
    if not (8 <= len(cid) <= 64) or not cid.replace("-", "").isalnum():
        return None
    args = cmd.get("args") or {}
    if not isinstance(args, dict):
        return None
    clean = {}
    for key in ("thread_id", "request_id", "model_id", "message", "gpu", "plan_id", "wait_minutes"):
        if key in args:
            value = args[key]
            if not isinstance(value, str) or len(value) > (4000 if key == "message" else 128):
                return None
            clean[key] = value
    return {"id": cid, "action": cmd["action"], "args": clean, "created_at": str(cmd.get("created_at") or "")}


class DriveAppData:
    """Leitura e gravação de arquivos JSON pequenos na appDataFolder (API oficial do Drive v3)."""

    def __init__(self, token: Callable[[], str], http=httpx) -> None:
        self._token = token
        self._http = http
        self._ids: dict[str, str] = {}

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token()}"}

    def _find(self, name: str) -> str | None:
        if name in self._ids:
            return self._ids[name]
        resp = self._http.get(FILES_URI, headers=self._headers(), timeout=20, params={
            "spaces": "appDataFolder", "q": f"name = '{name}' and trashed = false",
            "fields": "files(id,name)", "pageSize": 10})
        resp.raise_for_status()
        files = resp.json().get("files") or []
        if files:
            self._ids[name] = files[0]["id"]
        return self._ids.get(name)

    def read(self, name: str) -> Any:
        fid = self._find(name)
        if not fid:
            return None
        resp = self._http.get(f"{FILES_URI}/{fid}", headers=self._headers(), params={"alt": "media"}, timeout=20)
        if resp.status_code == 404:
            self._ids.pop(name, None)
            return None
        resp.raise_for_status()
        try:
            return json.loads(resp.content.decode("utf-8"))
        except ValueError:
            return None

    def write(self, name: str, doc: Any) -> None:
        body = json.dumps(doc, ensure_ascii=False).encode("utf-8")
        if len(body) > 512 * 1024:
            raise ValueError("Estado grande demais para sincronizar.")
        fid = self._find(name)
        if fid:
            resp = self._http.patch(f"{UPLOAD_URI}/{fid}", headers={**self._headers(), "Content-Type": "application/json"},
                                    params={"uploadType": "media"}, content=body, timeout=20)
            if resp.status_code != 404:
                resp.raise_for_status()
                return
            self._ids.pop(name, None)
        boundary = "slt" + uuid.uuid4().hex
        meta = json.dumps({"name": name, "parents": ["appDataFolder"]}).encode()
        payload = (f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n".encode() + meta +
                   f"\r\n--{boundary}\r\nContent-Type: application/json\r\n\r\n".encode() + body +
                   f"\r\n--{boundary}--".encode())
        resp = self._http.post(UPLOAD_URI, headers={**self._headers(), "Content-Type": f"multipart/related; boundary={boundary}"},
                               params={"uploadType": "multipart", "fields": "id"}, content=payload, timeout=30)
        resp.raise_for_status()
        self._ids[name] = resp.json()["id"]


class DeviceSync:
    """Laço do PC: publica o estado, lê o celular e executa os pedidos dele."""

    def __init__(self, store: DriveAppData, *, snapshot: Callable[[], dict[str, Any]],
                 execute: Callable[[dict[str, Any]], dict[str, Any]], log: Callable[[str], None] = lambda m: None,
                 chats: Callable[[], list[dict[str, Any]] | None] = lambda: None) -> None:
        self.store = store
        self._snapshot = snapshot
        self._execute = execute
        self._log = log
        self._chats = chats
        self._chats_sent: str | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.peer: dict[str, Any] | None = None
        self.last_error = ""
        self.paused = False
        self.channel = uuid.uuid4().hex
        self._done: list[str] = []
        self._results: dict[str, dict[str, Any]] = {}

    def tick(self) -> None:
        self.peer = self.store.read("device-android.json")
        commands = self.store.read("commands-pc.json") or []
        for raw in commands[-MAX_COMMANDS:] if isinstance(commands, list) else []:
            if self._stop.is_set() or not isinstance(raw, dict) or raw.get("channel") != self.channel:
                continue
            cmd = validate_command(raw)
            if not cmd or cmd["id"] in self._done:
                continue
            try:
                result = self._execute(cmd)
            except Exception:  # Não enviar mensagens internas, caminhos ou credenciais ao Drive.
                result = {"ok": False}
            self._done.append(cmd["id"])
            ok = bool(result.get("ok", True))
            self._results[cmd["id"]] = {"ok": ok, "error": "" if ok else "Confira o pedido no PC."}
            if ok and isinstance(result.get("data"), dict):
                self._results[cmd["id"]]["data"] = result["data"]
            self._log(f"Pedido do celular: {cmd['action']} → {'ok' if result.get('ok') else 'recusado'}")
        state = self._snapshot()
        acks = self._done[-MAX_COMMANDS:]
        state.update(device="pc", online=True, updated_at=now_iso(), acks=acks, channel=self.channel,
                     results={k: self._results[k] for k in acks if k in self._results})
        self._publish_chats()
        self.store.write("device-pc.json", state)

    def _publish_chats(self) -> None:
        """Grava os chats só quando mudam. Desligada a opção, esvazia o que já foi enviado."""
        chats = self._chats()
        if chats is None:
            if self._chats_sent != "":
                if self.store.read("chats-pc.json"):
                    self.store.write("chats-pc.json", {})
                self._chats_sent = ""
            return
        while len(chats) > 1 and len(json.dumps(chats, ensure_ascii=False).encode()) > MAX_CHATS_BYTES:
            chats = chats[:-1]
        text = json.dumps(chats, ensure_ascii=False)
        if text != self._chats_sent:
            self.store.write("chats-pc.json", {"updated_at": now_iso(), "chats": chats})
            self._chats_sent = text

    def peer_status(self) -> dict[str, Any]:
        return {"online": is_online(self.peer), "state": self.peer or {}, "last_error": self.last_error}

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self.paused = False

        def loop() -> None:
            delay = HEARTBEAT_S
            while not self._stop.is_set():
                try:
                    self.tick()
                    self.last_error = ""
                    delay = HEARTBEAT_S
                except Exception as exc:
                    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in (401, 402, 403, 429):
                        self.peer = None
                        self.last_error = DRIVE_PAUSE
                        self.paused = True
                        return  # Não tentar nem mesmo a gravação de saída.
                    self.last_error = "Falha ao sincronizar com o Drive. Tentaremos de novo em instantes."
                    delay = min(300, delay * 2)
                self._stop.wait(delay)
            try:  # Ao sair, avisa o celular que o PC desligou.
                self.store.write("device-pc.json", {"device": "pc", "online": False, "updated_at": now_iso()})
            except Exception:
                pass

        self._thread = threading.Thread(target=loop, name="slt-device-sync", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=30)
