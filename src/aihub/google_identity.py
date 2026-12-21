"""Login próprio do SLT Studio com a conta Google (OAuth para apps instalados).

Usado só para sincronizar PC e celular, com escopos não sensíveis:
``openid``, ``email`` e ``drive.appdata`` (pasta oculta do app no Google Drive da
própria pessoa, onde PC e celular trocam o estado: ligado/desligado, trabalhos e
comandos). O Studio não vê os outros arquivos do Drive nem dados pessoais da conta.
A trava uncensored não usa a conta Google; ela usa o cadastro local (preferences.py).

O cliente Desktop vem de config/google_oauth.json, fora do Git. A autorização
abre o navegador padrão com PKCE e retorna por uma porta efêmera em loopback.
O token de atualização fica no cofre local (DPAPI).
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlencode, urlsplit
from pathlib import Path
from typing import Any, Callable

import httpx

from aihub import secret_store
from aihub.colab_account import account_ref_for, mask_email

AUTH_URI = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URI = "https://oauth2.googleapis.com/token"
REVOKE_URI = "https://oauth2.googleapis.com/revoke"
USERINFO_URI = "https://openidconnect.googleapis.com/v1/userinfo"
SCOPE_SYNC = "https://www.googleapis.com/auth/drive.appdata"
BASE_SCOPES = ["openid", "email", SCOPE_SYNC]
SECRET_NAME = "google-studio"


# --- Configuração do cliente ---------------------------------------------------------------

def client_config(settings) -> dict[str, str] | None:
    cid = os.environ.get("AIHUB_GOOGLE_CLIENT_ID", "").strip()
    csec = os.environ.get("AIHUB_GOOGLE_CLIENT_SECRET", "").strip()
    if not cid:
        path = Path(settings.root_dir) / "config" / "google_oauth.json"
        try:
            doc = json.loads(path.read_text(encoding="utf-8-sig"))
            inst = doc.get("installed") if isinstance(doc, dict) else None
            if not isinstance(inst, dict):
                return None
            cid, csec = str(inst.get("client_id", "")), str(inst.get("client_secret", ""))
        except (OSError, ValueError):
            return None
    if not cid.endswith(".apps.googleusercontent.com"):
        return None
    return {"client_id": cid, "client_secret": csec}


# --- Fluxo de login ----------------------------------------------------------------------

class _Login:
    def __init__(self) -> None:
        self.state = secrets.token_urlsafe(32)
        self.verifier = secrets.token_urlsafe(64)
        self.done = threading.Event()
        self.code = ""
        self.expires = time.monotonic() + 300
        login = self

        class Callback(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass  # A URL contém dados temporários de autenticação.

            def do_GET(self):
                url = urlsplit(self.path)
                params = parse_qs(url.query)
                valid = (self.headers.get("Host") == login.host and url.path == "/"
                         and params.get("state") == [login.state] and not login.done.is_set()
                         and time.monotonic() < login.expires)
                if not valid:
                    self.send_error(400)
                    return
                codes = params.get("code", [])
                if "error" not in params and len(codes) == 1:
                    login.code = codes[0]
                login.done.set()
                self.send_response(200)
                nonce = secrets.token_urlsafe(18)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Security-Policy",
                                 f"default-src 'none'; script-src 'nonce-{nonce}'; frame-ancestors 'none'")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Referrer-Policy", "no-referrer")
                self.end_headers()
                self.wfile.write(("<!doctype html><html lang='pt-BR'><meta charset='utf-8'>"
                                  "<title>SLT Studio · Retorno do Google</title>"
                                  f"<script nonce='{nonce}'>history.replaceState(null, '', '/');</script>"
                                  "<p>Volte ao SLT Studio para conferir o resultado. Pode fechar esta aba.</p>"
                                  "</html>").encode())

        class LocalServer(HTTPServer):
            allow_reuse_address = False

            def get_request(self):
                sock, address = super().get_request()
                sock.settimeout(3)
                return sock, address

        self.server = LocalServer(("127.0.0.1", 0), Callback)
        self.server.timeout = 0.5
        self.host = f"127.0.0.1:{self.server.server_port}"
        self.redirect = f"http://{self.host}/"

    def listen(self):
        with self.server:
            while not self.done.is_set() and time.monotonic() < self.expires:
                self.server.handle_request()

    def url(self, client_id):
        digest = hashlib.sha256(self.verifier.encode("ascii")).digest()
        return AUTH_URI + "?" + urlencode({
            "response_type": "code", "client_id": client_id, "redirect_uri": self.redirect,
            "scope": " ".join(BASE_SCOPES), "state": self.state, "access_type": "offline",
            "prompt": "select_account consent", "code_challenge_method": "S256",
            "code_challenge": base64.urlsafe_b64encode(digest).decode().rstrip("="),
        })


class GoogleIdentity:
    """Conta Google do Studio: entrar, renovar acesso e sair."""

    def __init__(self, settings, *, http=httpx, open_browser: Callable[[str], bool] | None = None) -> None:
        self.settings = settings
        self._http = http
        self._open = open_browser or (lambda url: False)
        self._login: _Login | None = None
        self._login_lock = threading.Lock()
        self._access: tuple[str, float] | None = None
        self._lock = threading.Lock()

    # Estado -------------------------------------------------------------
    def configured(self) -> bool:
        return client_config(self.settings) is not None

    def _stored(self) -> dict[str, Any] | None:
        raw = secret_store.load_secret(self.settings, SECRET_NAME)
        try:
            return json.loads(base64.urlsafe_b64decode(raw).decode()) if raw else None
        except ValueError:
            return None

    def _store(self, data: dict[str, Any]) -> None:
        secret_store.save_secret(self.settings, SECRET_NAME,
                                 base64.urlsafe_b64encode(json.dumps(data).encode()).decode())

    @property
    def account_ref(self) -> str | None:
        stored = self._stored()
        return stored.get("account_ref") if stored else None

    def snapshot(self) -> dict[str, Any]:
        stored = self._stored()
        return {
            "configured": self.configured(),
            "signed_in": bool(stored),
            "email_masked": (stored or {}).get("email_masked", ""),
            "account_ref": (stored or {}).get("account_ref", ""),
            "scopes": (stored or {}).get("scopes", []),
        }

    def start_login(self) -> dict[str, Any]:
        cfg = client_config(self.settings)
        if not cfg:
            raise RuntimeError("O login Google do Studio não está configurado neste build (cliente OAuth ausente).")
        with self._login_lock:
            if self._login:
                self._login.done.set()
            try:
                login = _Login()
            except OSError:
                raise RuntimeError("Não foi possível abrir a porta local para o login.") from None
            self._login = login
            threading.Thread(target=login.listen, name="slt-login", daemon=True).start()
            if not self._open(login.url(cfg["client_id"])):
                login.done.set()
                self._login = None
                raise RuntimeError("Não foi possível abrir o navegador padrão.")
            return {"expires_in": 300}

    def poll_login(self) -> dict[str, Any]:
        with self._login_lock:
            cfg, login = client_config(self.settings), self._login
            if not cfg or not login:
                raise RuntimeError("Nenhum login em andamento.")
            if time.monotonic() >= login.expires:
                self._login = None
                login.done.set()
                raise RuntimeError("O login expirou. Clique em Entrar de novo.")
            if not login.done.is_set():
                return {"state": "pending"}
            self._login = None
            if not login.code:
                raise RuntimeError("O Google não autorizou o login.")
            try:
                return self._exchange(cfg, login)
            except (httpx.HTTPError, ValueError, OSError):
                raise RuntimeError("Falha ao concluir o login Google. Tente de novo.") from None

    def _exchange(self, cfg, login):
        body = self._post(TOKEN_URI, {
            **cfg, "code": login.code, "code_verifier": login.verifier,
            "redirect_uri": login.redirect, "grant_type": "authorization_code",
        })
        scopes = set(str(body.get("scope") or "").split())
        if "https://www.googleapis.com/auth/userinfo.email" in scopes:
            scopes.remove("https://www.googleapis.com/auth/userinfo.email")
            scopes.add("email")
        if scopes - set(BASE_SCOPES):
            raise RuntimeError("O Google devolveu permissões adicionais. O Studio recusou o acesso.")
        names = {"openid": "identificação da conta", "email": "e-mail",
                 SCOPE_SYNC: "dados de configuração do próprio aplicativo no Google Drive"}
        missing = [names[s] for s in BASE_SCOPES if s not in scopes]
        if missing:
            raise RuntimeError("Faltou autorizar " + ", ".join(missing) +
                               ". Entre novamente e confira as permissões na tela do Google.")
        access, refresh = body.get("access_token"), body.get("refresh_token")
        if not access or not refresh:
            raise RuntimeError("O Google não devolveu o acesso esperado.")
        info = self._get(USERINFO_URI, access)
        email = str(info.get("email") or "")
        self._store({"refresh_token": refresh, "email_masked": mask_email(email),
                     "account_ref": account_ref_for(email) if email else "",
                     "scopes": str(body.get("scope") or "").split()})
        self._access = (access, time.monotonic() + int(body.get("expires_in") or 3000) - 60)
        return {"state": "signed_in", **self.snapshot()}

    def access_token(self) -> str:
        with self._lock:
            if self._access and self._access[1] > time.monotonic():
                return self._access[0]
            stored, cfg = self._stored(), client_config(self.settings)
            if not stored or not cfg:
                raise RuntimeError("Entre com a conta Google no Studio.")
            tok = self._post(TOKEN_URI, {"client_id": cfg["client_id"], "client_secret": cfg["client_secret"],
                                         "refresh_token": stored["refresh_token"], "grant_type": "refresh_token"})
            if not tok.get("access_token"):
                raise RuntimeError("O acesso do Google expirou. Entre de novo.")
            self._access = (tok["access_token"], time.monotonic() + int(tok.get("expires_in") or 3000) - 60)
            return self._access[0]

    def logout(self) -> dict[str, Any]:
        with self._login_lock:
            if self._login:
                self._login.done.set()
                self._login = None
        stored = self._stored()
        if stored:
            try:
                self._http.post(REVOKE_URI, data={"token": stored["refresh_token"]}, timeout=15)
            except Exception:
                pass  # Apagar localmente é o que importa; a revogação é cortesia.
        secret_store.delete_secret(self.settings, SECRET_NAME)
        self._access = None
        return self.snapshot()

    # HTTP ------------------------------------------------------------------
    def _post(self, url: str, data: dict[str, str]) -> dict[str, Any]:
        resp = self._http.post(url, data=data, timeout=20)
        if resp.status_code >= 400:
            raise RuntimeError("O Google recusou a autorização.")
        return resp.json()

    def _get(self, url: str, access: str) -> dict[str, Any]:
        resp = self._http.get(url, headers={"Authorization": f"Bearer {access}"}, timeout=20)
        if resp.status_code in (401, 403):
            raise RuntimeError("O Google negou o acesso. Entre de novo e aceite as permissões.")
        if resp.status_code >= 400:
            raise RuntimeError(f"O Google respondeu com erro {resp.status_code}.")
        return resp.json()
