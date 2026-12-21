"""Conta do Colab por botão: login oficial do CLI sem guardar e-mail ou token."""

from __future__ import annotations

import io
import subprocess
from types import SimpleNamespace

import pytest

from aihub.colab_account import (
    ColabAccountManager,
    account_ref_for,
    mask_email,
    parse_whoami_email,
)

AUTH_URL = "https://accounts.google.com/o/oauth2/auth?response_type=code&client_id=x&scope=openid"
WHOAMI_OK = "Auth provider: oauth2\nEmail:         pessoa.teste@example.com\nAudience: x\n"


class FakeProc:
    """Processo do CLI: mostra o endereço e espera o código pelo stdin."""

    def __init__(self, *, already_signed_in=False, accept_code="4/0AbCdEfGhIjKlMnOp"):
        self.accept_code = accept_code
        self.stdin_buf = io.StringIO()
        self.returncode = None
        if already_signed_in:
            self.stdout = io.StringIO(WHOAMI_OK)
            self.stderr = io.StringIO("")
            self.returncode = 0
        else:
            self.stdout = _Blocking()
            self.stderr = io.StringIO(f"\nTo authorize colab-cli, visit this URL in any browser:\n\n  {AUTH_URL}\n\n")
        proc = self

        class _Stdin:
            def write(self, s):
                proc.stdin_buf.write(s)

            def flush(self):
                pass

            def close(self):
                code = proc.stdin_buf.getvalue().strip()
                ok = code == proc.accept_code
                proc.stdout.feed("Enter the authorization code: " + (WHOAMI_OK if ok else ""))
                proc.returncode = 0 if ok else 1

        self.stdin = _Stdin()

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        self.returncode = -9
        if isinstance(self.stdout, _Blocking):
            self.stdout.feed("")


class _Blocking:
    """stdout que só termina quando o código é recebido."""

    def __init__(self):
        import threading
        self._ev = threading.Event()
        self._data = ""

    def feed(self, data):
        self._data = data
        self._ev.set()

    def __iter__(self):
        self._ev.wait(5)
        yield from io.StringIO(self._data)


class FakeBackend:
    def __init__(self, whoami=(1, "", "To authorize colab-cli, visit this URL\nEOFError")):
        self.whoami = whoami
        self.calls = []

    def _base_cmd(self):
        return ["colab", "--auth", "oauth2"]

    def _cli_env(self):
        return {}

    def run_cli(self, args, timeout=60.0):
        self.calls.append(args)
        if args == ["whoami"]:
            rc, out, err = self.whoami
            return subprocess.CompletedProcess(args, rc, out, err)
        if args == ["logout"]:
            return subprocess.CompletedProcess(args, 0, "[colab] Logged out.", "")
        raise AssertionError(args)


def test_helpers_mask_and_hash_without_keeping_email():
    assert mask_email("pessoa.teste@example.com") == "p***@example.com"
    assert account_ref_for("Pessoa@Example.com") == account_ref_for("pessoa@example.com")
    assert "@" not in account_ref_for("pessoa@example.com")
    assert parse_whoami_email(WHOAMI_OK) == "pessoa.teste@example.com"
    assert parse_whoami_email("Email:         <unavailable: token has no userinfo.email scope>") is None


def test_check_signed_out_never_exposes_login_url():
    mgr = ColabAccountManager(FakeBackend())
    snap = mgr.check()
    assert snap["state"] == "signed_out"
    assert snap["login_url"] == "" and snap["email_masked"] == ""


def test_check_signed_in_reports_masked_email_and_notifies_change():
    changes = []
    mgr = ColabAccountManager(FakeBackend(whoami=(0, WHOAMI_OK, "")), on_account_change=changes.append)
    snap = mgr.check()
    assert snap["state"] == "signed_in"
    assert snap["email_masked"] == "p***@example.com"
    assert "pessoa.teste" not in str(snap)
    assert changes == [account_ref_for("pessoa.teste@example.com")]


def test_login_flow_with_code_from_google():
    procs = []

    def popen(cmd, **kw):
        assert cmd[-1] == "whoami" and kw["stdin"] == subprocess.PIPE
        procs.append(FakeProc())
        return procs[-1]

    mgr = ColabAccountManager(FakeBackend(), popen=popen)
    snap = mgr.start_login(wait_url_s=5)
    assert snap["state"] == "pending"
    assert snap["login_url"] == AUTH_URL
    with pytest.raises(ValueError):
        mgr.submit_code("x y")
    snap = mgr.submit_code("4/0AbCdEfGhIjKlMnOp")
    assert snap["state"] == "signed_in"
    assert snap["email_masked"] == "p***@example.com"
    assert snap["login_url"] == ""


def test_login_with_wrong_code_returns_to_signed_out():
    mgr = ColabAccountManager(FakeBackend(), popen=lambda cmd, **kw: FakeProc(accept_code="outro-codigo-123"))
    mgr.start_login(wait_url_s=5)
    snap = mgr.submit_code("4/0AbCdEfGhIjKlMnOp")
    assert snap["state"] == "signed_out"


def test_start_login_when_already_signed_in():
    mgr = ColabAccountManager(FakeBackend(), popen=lambda cmd, **kw: FakeProc(already_signed_in=True))
    snap = mgr.start_login(wait_url_s=2)
    assert snap["state"] == "signed_in"


def test_logout_blocked_while_vm_active_and_allowed_after():
    backend = FakeBackend(whoami=(0, WHOAMI_OK, ""))
    active = {"v": True}
    mgr = ColabAccountManager(backend, has_active_sessions=lambda: active["v"])
    mgr.check()
    with pytest.raises(RuntimeError, match="Desconecte"):
        mgr.logout()
    active["v"] = False
    snap = mgr.logout()
    assert snap["state"] == "signed_out" and snap["account_ref"] == ""
    assert ["logout"] in backend.calls
