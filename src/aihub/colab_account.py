"""Conta do Google Colab por botão: entrar, identificar, trocar e sair.

Tudo passa pelo CLI oficial (`google-colab-cli`). O login é o fluxo oficial do
próprio CLI: ele mostra um endereço do Google, a pessoa autoriza no navegador e
cola o código exibido pelo Google; o CLI guarda o acesso no cofre do sistema
(Gerenciador de Credenciais do Windows). O Studio nunca lê nem grava o token.

O e-mail completo só existe em memória. O painel recebe a versão mascarada e um
identificador curto (hash) que separa o histórico de CCUs de contas diferentes.
"""
from __future__ import annotations

import hashlib
import re
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from aihub.settings import win_no_window_kwargs

AUTH_URL_PREFIX = "https://accounts.google.com/o/oauth2/auth?"
_URL_RE = re.compile(r"https://accounts\.google\.com/o/oauth2/auth\?\S+")
_EMAIL_RE = re.compile(r"^\s*Email:\s*(\S+@\S+)\s*$", re.MULTILINE)
# Códigos do Google têm letras, números e / - _ . (ex.: 4/0Ab...).
_CODE_RE = re.compile(r"^[A-Za-z0-9/_.\-]{10,512}$")
LOGIN_TIMEOUT_S = 600.0
_SIGNED_OUT_MARKERS = (
    "To authorize colab-cli",
    "Enter the authorization code",
    "EOFError",
    "invalid_grant",
    "Token has been expired or revoked",
)


def mask_email(email: str) -> str:
    local, _, domain = email.partition("@")
    if not local or not domain:
        return ""
    return f"{local[0]}***@{domain}"


def account_ref_for(email: str) -> str:
    return hashlib.sha256(("colab:" + email.strip().lower()).encode()).hexdigest()[:16]


def parse_whoami_email(stdout: str) -> str | None:
    m = _EMAIL_RE.search(stdout or "")
    if not m or m.group(1).startswith("<"):
        return None
    return m.group(1)


@dataclass
class _Login:
    proc: Any
    url: str = ""
    started: float = field(default_factory=time.monotonic)
    out: list[str] = field(default_factory=list)
    err: list[str] = field(default_factory=list)
    url_ready: threading.Event = field(default_factory=threading.Event)
    code_sent: bool = False


class ColabAccountManager:
    """Estado da conta conectada ao CLI do Colab, sem guardar dados pessoais em disco."""

    def __init__(
        self,
        colab_backend,
        *,
        popen: Callable[..., Any] = subprocess.Popen,
        has_active_sessions: Callable[[], bool] = lambda: False,
        on_account_change: Callable[[str | None], None] = lambda ref: None,
    ) -> None:
        self.colab = colab_backend
        self._popen = popen
        self._has_active = has_active_sessions
        self._on_change = on_account_change
        self._lock = threading.Lock()
        self._login: _Login | None = None
        self._email: str | None = None
        self._state = "unknown"
        self._message = ""
        self._checked_at = 0.0

    # --- Leitura -------------------------------------------------------------------------

    @property
    def account_ref(self) -> str | None:
        return account_ref_for(self._email) if self._email else None

    def snapshot(self) -> dict[str, Any]:
        login = self._login
        pending = bool(login and login.proc.poll() is None)
        return {
            "state": "pending" if pending else self._state,
            "email_masked": mask_email(self._email) if self._email else "",
            "account_ref": self.account_ref or "",
            "message": self._message,
            "login_url": login.url if pending else "",
            "checked_age_s": round(time.monotonic() - self._checked_at) if self._checked_at else None,
        }

    def check(self, timeout: float = 45.0) -> dict[str, Any]:
        """Confere a conta com `colab whoami`, sem iniciar login (stdin fechado)."""
        if self._login and self._login.proc.poll() is None:
            return self.snapshot()
        try:
            proc = self.colab.run_cli(["whoami"], timeout=timeout)
        except FileNotFoundError:
            self._set("unknown", None, "Colab CLI não encontrado. Repare a instalação do Studio.")
            return self.snapshot()
        except subprocess.TimeoutExpired:
            self._set("unknown", self._email, "O Google demorou a responder. Tente de novo.")
            return self.snapshot()
        text = (proc.stdout or "") + "\n" + (proc.stderr or "")
        email = parse_whoami_email(proc.stdout or "")
        if proc.returncode == 0 and email:
            self._set("signed_in", email, "")
        elif proc.returncode == 0:
            self._set("signed_in", None, "Conta conectada; esta versão do CLI não informou o e-mail.")
        elif any(m in text for m in _SIGNED_OUT_MARKERS):
            self._set("signed_out", None, "")
        elif "No such command" in text:
            self._set("unknown", None, "Atualize o Colab CLI para identificar a conta.")
        else:
            self._set("unknown", self._email, "Não foi possível conferir a conta agora.")
        return self.snapshot()

    def _set(self, state: str, email: str | None, message: str) -> None:
        before = self.account_ref
        self._state, self._email, self._message = state, email, message
        self._checked_at = time.monotonic()
        if self.account_ref != before:
            try:
                self._on_change(self.account_ref)
            except Exception:
                pass

    # --- Login ---------------------------------------------------------------------------

    def start_login(self, wait_url_s: float = 30.0) -> dict[str, Any]:
        with self._lock:
            if self._login and self._login.proc.poll() is None:
                return self.snapshot()
            cmd = [*self.colab._base_cmd(), "whoami"]
            proc = self._popen(
                cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace", env=self.colab._cli_env(),
                **win_no_window_kwargs(),
            )
            login = _Login(proc=proc)
            self._login = login

            def pump(stream, sink: list[str]) -> None:
                for line in stream:
                    sink.append(line)
                    if not login.url:
                        m = _URL_RE.search(line)
                        if m and m.group(0).startswith(AUTH_URL_PREFIX):
                            login.url = m.group(0)
                            login.url_ready.set()
                login.url_ready.set()

            for stream, sink in ((proc.stdout, login.out), (proc.stderr, login.err)):
                threading.Thread(target=pump, args=(stream, sink), daemon=True).start()
        login.url_ready.wait(wait_url_s)
        if not login.url:
            # Já estava conectado (o CLI respondeu sem pedir login) ou falhou.
            try:
                login.proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                self.cancel_login()
                self._message = "O Colab CLI não mostrou o endereço de login."
                return self.snapshot()
            self._finish(login)
        else:
            self._state, self._message = "pending", "Autorize no navegador e cole o código do Google."
        return self.snapshot()

    def submit_code(self, code: str, timeout: float = 60.0) -> dict[str, Any]:
        login = self._login
        if not login or login.proc.poll() is not None:
            raise RuntimeError("Nenhum login em andamento. Clique em Entrar de novo.")
        if time.monotonic() - login.started > LOGIN_TIMEOUT_S:
            self.cancel_login()
            raise RuntimeError("O login expirou. Clique em Entrar de novo.")
        code = (code or "").strip()
        if not _CODE_RE.fullmatch(code):
            raise ValueError("Código inválido. Copie o código inteiro mostrado pelo Google.")
        if login.code_sent:
            raise RuntimeError("O código já foi enviado. Aguarde a resposta.")
        login.code_sent = True
        try:
            login.proc.stdin.write(code + "\n")
            login.proc.stdin.flush()
            login.proc.stdin.close()
        except OSError:
            pass
        try:
            login.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.cancel_login()
            raise RuntimeError("O Google não confirmou o código a tempo. Tente de novo.")
        self._finish(login)
        return self.snapshot()

    def _finish(self, login: _Login) -> None:
        time.sleep(0.05)  # deixa as threads de leitura esvaziarem os pipes
        out = "".join(login.out)
        email = parse_whoami_email(out)
        if login.proc.returncode == 0:
            self._set("signed_in", email, "" if email else "Conta conectada.")
        else:
            self._set("signed_out", None, "O Google recusou o código. Clique em Entrar e tente de novo.")
        self._login = None

    def cancel_login(self) -> None:
        login, self._login = self._login, None
        if login and login.proc.poll() is None:
            login.proc.kill()
            try:
                login.proc.wait(timeout=10)
            except Exception:
                pass

    # --- Sair ----------------------------------------------------------------------------

    def logout(self) -> dict[str, Any]:
        if self._has_active():
            raise RuntimeError("Desconecte a máquina do Colab antes de sair da conta.")
        self.cancel_login()
        proc = self.colab.run_cli(["logout"], timeout=30.0)
        text = (proc.stdout or "") + (proc.stderr or "")
        if proc.returncode != 0 and "No such command" in text:
            raise RuntimeError("Esta versão do Colab CLI não tem Sair. Atualize o CLI pelo instalador.")
        if proc.returncode != 0:
            raise RuntimeError("O Colab CLI não conseguiu apagar o acesso salvo.")
        self._set("signed_out", None, "Você saiu da conta do Colab neste PC.")
        return self.snapshot()
