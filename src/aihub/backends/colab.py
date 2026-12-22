"""Backend Google Colab: wrapper seguro do google-colab-cli, leases persistentes, SSH loopback e exec fallback."""

from __future__ import annotations

import base64
import json
import re
import subprocess
import sys
import time
import tempfile
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import httpx

from aihub.budget import ParsedUsage, parse_colab_usage_output
from aihub.providers.chat_stream import ChatStream, streaming_body
from aihub.settings import ALLOWED_COLAB_GPUS, AppSettings, sanitize_text, win_no_window_kwargs
from aihub.storage import apply_local_user_acl, to_utc_iso, utc_now

_DRIVE_URL_PREFIXES = ("https://accounts.google.com/", "https://colab.research.google.com/")


@dataclass(frozen=True)
class DriveMountResult:
    ok: bool
    reason: str

    def __bool__(self) -> bool:
        return self.ok


# Formato oficial de `colab sessions`:
# [slt-aihub-smoke] m-s-abc123 | Hardware: T4 | Shape: Standard | Variant: GPU
_SESSION_LINE_RE = re.compile(
    r"^\[(?P<name>[^\]]+)\]\s+(?P<endpoint>\S+)\s*\|\s*Hardware:\s*(?P<hardware>[^|]+?)\s*"
    r"\|\s*Shape:\s*(?P<shape>[^|]+?)\s*\|\s*Variant:\s*(?P<variant>[^|\n]+?)"
    r"(?:\s*\|\s*Status:\s*(?P<status>.+))?$"
)


@dataclass
class RemoteSessionInfo:
    name: str
    endpoint: str
    hardware: str
    shape: str
    variant: str
    status: str = ""
    is_orphan_or_external: bool = False


def parse_colab_sessions_output(stdout: str) -> list[RemoteSessionInfo]:
    """Extrai lista de sessões ativas retornadas por `colab sessions`."""
    results: list[RemoteSessionInfo] = []
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line or "No active sessions" in line:
            continue
        m = _SESSION_LINE_RE.match(line)
        if m:
            name = m.group("name").strip()
            results.append(
                RemoteSessionInfo(
                    name=name,
                    endpoint=m.group("endpoint").strip(),
                    hardware=m.group("hardware").strip(),
                    shape=m.group("shape").strip(),
                    variant=m.group("variant").strip(),
                    status=(m.group("status") or "").strip(),
                    is_orphan_or_external=(name == "?"),
                )
            )
    return results


class ColabBackend:
    """Controlador supervisionado de sessões do Google Colab via CLI oficial."""

    def __init__(self, settings: AppSettings) -> None:
        self.settings = settings
        self._tunnel_proc: subprocess.Popen[str] | None = None
        self._tunnel_session: str | None = None

    def _cli_env(self):
        env = self.settings.build_d_drive_env()
        # Só o CLI usa esta pasta para seus locks. Mantém o Credential Manager do Windows.
        home = self.settings.colab.sessions_config_path.parent / "cli-home"
        home.mkdir(parents=True, exist_ok=True)
        env["USERPROFILE"] = str(home)
        env["PYTHONUTF8"] = "1"
        return env

    def _base_cmd(self) -> list[str]:
        return [
            str(self.settings.colab.cli_binary),
            "--config",
            str(self.settings.colab.sessions_config_path),
            "--auth",
            self.settings.colab.auth_provider,
        ]

    def _drive_cmd(self, scratch: str, name: str) -> list[str]:
        python = self.settings.storage.uv_tool_dir / "google-colab-cli" / "Scripts" / "python.exe"
        if not python.is_file():
            raise RuntimeError("Repare a instalação do Colab CLI pelo instalador do Studio.")
        return [
            str(python), "-I", "-X", "utf8", "-u", str(Path(__file__).with_name("drive_cli.py")),
            scratch, *self._base_cmd()[1:], "drivemount", "-s", name,
        ]

    def restart_kernel(self, session_name: str) -> bool:
        """Reinicia só o kernel da sessão existente (`colab restart-kernel`). Nunca cria VM.

        Uma célula `drive.mount()` abandonada fica esperando a autorização dentro do kernel
        e prende todas as execuções seguintes; reiniciar o kernel a encerra.
        """
        try:
            proc = self.run_cli(["restart-kernel", "-s", session_name], timeout=90.0)
        except subprocess.TimeoutExpired:
            return False
        return proc.returncode == 0

    def mount_drive(self, name: str, timeout: float, confirm: Callable[[float, str], bool]) -> "DriveMountResult":
        """Mantém stdin aberto até a confirmação humana solicitada pelo CLI no Windows.

        O link de consentimento fica só em memória e é entregue ao callback `confirm`.
        """
        deadline = time.monotonic() + timeout
        prompt = threading.Event()
        state: dict[str, Any] = {"url": "", "fail": None, "propagated": False}
        with tempfile.TemporaryDirectory(dir=self.settings.storage.state_dir) as scratch:
            # Herde o ambiente normal do Windows inclusive ao abrir o navegador.
            with subprocess.Popen(
                self._drive_cmd(scratch, name),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                **win_no_window_kwargs(),
            ) as proc:
                # Não encaminhar nem gravar a saída, que pode conter URLs de consentimento.
                def drain():
                    marker = b"Press Enter after you have granted access"
                    pending = b""
                    while chunk := proc.stdout.read1(4096):
                        pending = (pending + chunk)[-65536:]
                        *lines, pending = pending.split(b"\n")
                        for raw in lines:
                            line = raw.strip().decode("utf-8", "replace")
                            if line.startswith("STUDIO_DRIVE_URL:"):
                                try:
                                    uri = base64.urlsafe_b64decode(line.partition(":")[2]).decode()
                                except Exception:
                                    continue
                                if uri.startswith(_DRIVE_URL_PREFIXES):
                                    state["url"] = uri
                            elif line.startswith("STUDIO_DRIVE_FAIL:"):
                                digits = line.partition(":")[2].strip()
                                state["fail"] = int(digits) if digits.isdigit() else 0
                            elif "Credentials propagated" in line:
                                state["propagated"] = True
                        if marker in pending:
                            prompt.set()
                            pending = b""

                reader = threading.Thread(target=drain, daemon=True)
                reader.start()
                answered = False
                try:
                    while proc.poll() is None:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise TimeoutError("Tempo esgotado ao montar o Google Drive.")
                        if not answered and prompt.wait(0.2):
                            if remaining <= 10 or not confirm(remaining - 10, state["url"]):
                                raise TimeoutError("Confirmação do Google Drive cancelada ou expirada.")
                            proc.stdin.write(b"\n")
                            proc.stdin.flush()
                            answered = True
                        elif answered:
                            time.sleep(0.2)
                    reader.join(timeout=3)
                    if state["fail"] is not None:
                        return DriveMountResult(False, f"propagation_failed:{state['fail']}")
                    if proc.returncode != 0:
                        return DriveMountResult(False, "cli_exit")
                    return DriveMountResult(True, "ok")
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=10)
                    reader.join(timeout=3)

    def run_cli(
        self,
        args: list[str],
        *,
        timeout: float = 60.0,
        stdin_text: str | None = None,
        env_overrides: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Executa o binário oficial `colab` sem criação implícita de sessão e sem abrir janela preta."""
        if args and args[0] == "ssh" and "--" not in args and "--proxy-mode" not in args:
            raise RuntimeError(
                "Bloqueio de segurança: chamada interativa nua a `colab ssh` proibida (pode alocar VM implicitamente)."
            )
        if args and args[0] == "stop" and "--all" in args:
            raise RuntimeError(
                "Bloqueio de segurança: `colab stop --all` é proibido para não encerrar VMs externas do usuário."
            )

        self.settings.colab.sessions_config_path.parent.mkdir(parents=True, exist_ok=True)
        env = self._cli_env()
        if env_overrides:
            env.update(env_overrides)
        cmd = [*self._base_cmd(), *args]
        nw = win_no_window_kwargs()
        if stdin_text is not None:
            return subprocess.run(
                cmd,
                input=stdin_text,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                env=env,
                check=False,
                **nw,
            )
        return subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
            check=False,
            **nw,
        )

    def run_cli_streaming(
        self,
        args: list[str],
        *,
        timeout: float,
        stdin_text: str,
        on_line: Callable[[str], None],
        env_overrides: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Como `run_cli`, mas entrega cada linha da saída assim que o CLI a imprime."""
        if args[:1] != ["exec"]:
            raise RuntimeError("Streaming permitido apenas para `colab exec` em sessão existente.")
        env = self._cli_env()
        if env_overrides:
            env.update(env_overrides)
        cmd = [*self._base_cmd(), *args]
        lines: list[str] = []
        with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, encoding="utf-8", errors="replace", env=env,
                              **win_no_window_kwargs()) as proc:
            err: list[str] = []

            def pump_err() -> None:
                err.append(proc.stderr.read())

            def pump_out() -> None:
                for line in proc.stdout:
                    lines.append(line)
                    try:
                        on_line(line.rstrip("\r\n"))
                    except Exception:
                        pass  # Progresso é informativo; nunca derruba a tarefa.

            threads = [threading.Thread(target=f, daemon=True) for f in (pump_out, pump_err)]
            for t in threads:
                t.start()
            try:
                proc.stdin.write(stdin_text)
                proc.stdin.close()
            except OSError:
                pass
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                raise
            for t in threads:
                t.join(timeout=5)
        return subprocess.CompletedProcess(cmd, proc.returncode, "".join(lines), "".join(err))

    def get_cli_version(self) -> str:
        if not self.settings.colab.cli_binary.exists():
            return ""
        res = self.run_cli(["version"], timeout=15.0)
        return sanitize_text((res.stdout or res.stderr).strip())

    def fetch_usage(self, max_retries: int = 2) -> ParsedUsage:
        """Consulta `colab usage` com backoff em HTTP 429/5xx; nunca aloca VM."""
        delay = 2.0
        last_parsed: ParsedUsage | None = None
        for attempt in range(max_retries + 1):
            try:
                proc = self.run_cli(["usage"], timeout=30.0)
                parsed = parse_colab_usage_output(proc.stdout, proc.stderr, proc.returncode)
                last_parsed = parsed
                if parsed.ok or parsed.error_code in ("auth_error", "parse_error"):
                    return parsed
                if attempt < max_retries:
                    time.sleep(delay)
                    delay *= 2
            except subprocess.TimeoutExpired:
                last_parsed = ParsedUsage(
                    ok=False,
                    source="error",
                    error_code="network_error",
                    error_message="Timeout ao consultar `colab usage`.",
                )
                if attempt < max_retries:
                    time.sleep(delay)
                    delay *= 2
            except Exception as exc:
                return ParsedUsage(
                    ok=False,
                    source="error",
                    error_code="cli_error",
                    error_message=sanitize_text(str(exc)),
                )
        return last_parsed or ParsedUsage(ok=False, source="error", error_code="cli_error")

    def list_sessions(self) -> tuple[bool, list[RemoteSessionInfo], str]:
        """Consulta `colab sessions` (somente leitura no servidor)."""
        try:
            proc = self.run_cli(["sessions"], timeout=30.0)
            if proc.returncode != 0:
                return False, [], sanitize_text(f"{proc.stdout}\n{proc.stderr}".strip())
            return True, parse_colab_sessions_output(proc.stdout), ""
        except Exception as exc:
            return False, [], sanitize_text(str(exc))

    # --- Gerenciamento de Leases Persistentes em Disco (D:\SLT-Studio\state\leases) ---

    def lease_path(self, session_name: str) -> Path:
        safe_name = re.sub(r"[^A-Za-z0-9_\-]", "", session_name)
        return self.settings.storage.leases_dir / f"{safe_name}.lease.json"

    def write_lease(self, session_name: str, payload: dict[str, Any]) -> Path:
        self.settings.storage.leases_dir.mkdir(parents=True, exist_ok=True)
        path = self.lease_path(session_name)
        data = {
            "session_name": session_name,
            "owner": "slt-aihub",
            "updated_at_utc": to_utc_iso(),
            **payload,
        }
        path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        return path

    def read_lease(self, session_name: str) -> dict[str, Any] | None:
        path = self.lease_path(session_name)
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None

    def list_unresolved_leases(self) -> list[dict[str, Any]]:
        self.settings.storage.leases_dir.mkdir(parents=True, exist_ok=True)
        out: list[dict[str, Any]] = []
        for p in sorted(self.settings.storage.leases_dir.glob("*.lease.json")):
            try:
                doc = json.loads(p.read_text(encoding="utf-8"))
                if doc.get("status") in ("leased", "active", "stopping", "unknown"):
                    out.append(doc)
            except Exception:
                continue
        return out

    def has_unknown_state_lease(self) -> bool:
        return any(d.get("status") == "unknown" for d in self.list_unresolved_leases())

    def ensure_ed25519_keypair(self) -> Path:
        """Gera par de chaves SSH ed25519 dedicado ao Hub em D:\\SLT-Studio\\state\\ssh."""
        key_path = self.settings.colab.ssh_identity_path
        pub_path = Path(f"{key_path}.pub")
        key_path.parent.mkdir(parents=True, exist_ok=True)
        if key_path.exists() and pub_path.exists():
            return key_path

        proc = subprocess.run(
            ["ssh-keygen", "-t", "ed25519", "-N", "", "-C", "slt-aihub-local", "-f", str(key_path)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            **win_no_window_kwargs(),
        )
        if proc.returncode != 0:
            raise RuntimeError(f"Falha ao gerar chave SSH ed25519: {sanitize_text(proc.stderr)}")
        apply_local_user_acl(key_path.parent)
        apply_local_user_acl(key_path)
        return key_path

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
        """Registra lease ANTES da alocação e cria VM nomeada `slt-aihub-<id>`."""
        prefix = f"{self.settings.colab.session_prefix}-"
        if not session_name.startswith(prefix):
            raise ValueError(f"Nome de sessão deve iniciar com {prefix!r} (recebido: {session_name!r}).")

        gpu_norm = gpu.upper().strip()
        if gpu_norm not in ALLOWED_COLAB_GPUS:
            raise ValueError(f"GPU {gpu_norm!r} inválida. Permitidas: {ALLOWED_COLAB_GPUS}")

        if self.has_unknown_state_lease():
            return (
                False,
                None,
                "Existe sessão anterior em ESTADO DESCONHECIDO. Execute `aihub session stop --reconcile` antes de criar outra VM.",
            )

        now = utc_now()
        expires = now + timedelta(minutes=max_minutes)
        self.write_lease(
            session_name,
            {
                "status": "leased",
                "gpu_requested": gpu_norm,
                "profile": profile,
                "session_cap_ccu": session_cap_ccu,
                "created_at_utc": to_utc_iso(now),
                "lease_expires_at_utc": to_utc_iso(expires),
                "endpoint": "",
            },
        )

        args = ["new", "-s", session_name, "--gpu", gpu_norm]
        if high_mem:
            args.append("--high-mem")

        try:
            proc = self.run_cli(
                args,
                timeout=95.0,
                env_overrides={
                    "COLAB_CLI_ASSIGN_RETRIES": "1",
                    "COLAB_CLI_RETRY_BACKOFF": "3",
                    "COLAB_CLI_REQUEST_TIMEOUT": "38",
                },
            )
        except subprocess.TimeoutExpired:
            # Verifica se o servidor chegou a criar a sessão antes do timeout; se não, marca falha limpa!
            ok_late, late_sessions, _ = self.list_sessions()
            matched_late = next((s for s in late_sessions if s.name == session_name), None) if ok_late else None
            if not matched_late:
                err_msg = (
                    f"Tempo limite esgotado (95s) ao solicitar GPU '{gpu_norm}'"
                    + (" com High-RAM" if high_mem else "")
                    + " no Google Colab. Capacidade regional temporariamente indisponível para esta configuração."
                )
                self.write_lease(
                    session_name,
                    {
                        "status": "failed_allocation",
                        "gpu_requested": gpu_norm,
                        "error": err_msg,
                        "lease_expires_at_utc": to_utc_iso(expires),
                    },
                )
                return False, None, err_msg
            proc = subprocess.CompletedProcess(args=args, returncode=0, stdout="[colab] Session READY.", stderr="")

        if proc.returncode != 0:
            err_msg = sanitize_text(f"{proc.stdout}\n{proc.stderr}".strip())
            self.write_lease(
                session_name,
                {
                    "status": "failed_allocation",
                    "gpu_requested": gpu_norm,
                    "error": err_msg,
                    "lease_expires_at_utc": to_utc_iso(expires),
                },
            )
            return False, None, err_msg

        ok, sessions, _ = self.list_sessions()
        matched = next((s for s in sessions if s.name == session_name), None) if ok else None
        endpoint = matched.endpoint if matched else ""
        self.write_lease(
            session_name,
            {
                "status": "active",
                "gpu_requested": gpu_norm,
                "hardware_assigned": matched.hardware if matched else gpu_norm,
                "profile": profile,
                "session_cap_ccu": session_cap_ccu,
                "created_at_utc": to_utc_iso(now),
                "started_at_utc": to_utc_iso(),
                "lease_expires_at_utc": to_utc_iso(expires),
                "endpoint": endpoint,
            },
        )
        return True, matched, ""

    def exec_script(
        self,
        session_name: str,
        script_path: Path,
        *,
        env_vars: dict[str, str] | None = None,
        timeout: float = 300.0,
    ) -> tuple[bool, str, str]:
        args = ["exec", "-s", session_name, "-f", str(script_path), "--timeout", str(timeout)]
        for k, v in (env_vars or {}).items():
            args.extend(["--env", f"{k}={v}"])
        proc = self.run_cli(args, timeout=timeout + 30.0)
        return proc.returncode == 0, proc.stdout, sanitize_text(proc.stderr)

    def exec_script_streaming(
        self,
        session_name: str,
        script_path: Path,
        *,
        env_vars: dict[str, str] | None = None,
        timeout: float = 900.0,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> tuple[bool, str, str]:
        """Executa script na VM lendo linhas `AIHUB_PROGRESS:{...}` em tempo real sem abrir janela preta."""
        self.settings.colab.sessions_config_path.parent.mkdir(parents=True, exist_ok=True)
        env = self._cli_env()
        args = [*self._base_cmd(), "exec", "-s", session_name, "-f", str(script_path), "--timeout", str(timeout)]
        for k, v in (env_vars or {}).items():
            args.extend(["--env", f"{k}={v}"])

        proc = subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
            **win_no_window_kwargs(),
        )
        collected: list[str] = []
        deadline = time.monotonic() + timeout + 30.0

        try:
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                if cancel_check and cancel_check():
                    proc.terminate()
                    return False, "\n".join(collected), "Conexão cancelada pelo usuário."
                if time.monotonic() > deadline:
                    proc.terminate()
                    return False, "\n".join(collected), "Tempo limite excedido durante preparação do motor na VM."

                line = raw_line.rstrip("\r\n")
                if line.startswith("AIHUB_PROGRESS:"):
                    if on_progress:
                        try:
                            pdoc = json.loads(line[len("AIHUB_PROGRESS:") :])
                            on_progress(pdoc)
                        except Exception:
                            pass
                else:
                    collected.append(line)

            rc = proc.wait(timeout=15.0)
            full_out = "\n".join(collected)
            return rc == 0, full_out, "" if rc == 0 else sanitize_text(full_out[-500:])
        except Exception as exc:
            try:
                proc.kill()
            except Exception:
                pass
            return False, "\n".join(collected), sanitize_text(str(exc))

    def exec_inline_python(
        self,
        session_name: str,
        code: str,
        *,
        env_vars: dict[str, str] | None = None,
        timeout: float = 180.0,
        on_line: Callable[[str], None] | None = None,
    ) -> tuple[bool, str, str]:
        args = ["exec", "-s", session_name, "--timeout", str(timeout)]
        for k, v in (env_vars or {}).items():
            args.extend(["--env", f"{k}={v}"])
        # O CLI mantém histórico do código e dos resultados sob USERPROFILE.
        # Isole a execução para que o histórico do CLI não retenha prompts.
        import tempfile
        with tempfile.TemporaryDirectory(dir=self.settings.storage.state_dir) as home:
            if on_line:
                proc = self.run_cli_streaming(args, timeout=timeout + 30.0, stdin_text=code, on_line=on_line,
                                              env_overrides={"USERPROFILE": home})
            else:
                proc = self.run_cli(args, timeout=timeout + 30.0, stdin_text=code,
                                    env_overrides={"USERPROFILE": home})
        return proc.returncode == 0, proc.stdout, sanitize_text(proc.stderr)

    def _resolve_console_python(self) -> Path:
        """Garante `python.exe` (com pipes stdio válidos para ProxyCommand do OpenSSH) mesmo quando o app roda sob `pythonw.exe`."""
        venv_py = self.settings.root_dir / ".venv" / "Scripts" / "python.exe"
        if venv_py.exists():
            return venv_py.resolve()
        cur = Path(sys.executable)
        if cur.name.lower() == "pythonw.exe":
            alt = cur.with_name("python.exe")
            if alt.exists():
                return alt.resolve()
        return cur

    def start_loopback_ssh_tunnel(self, session_name: str) -> tuple[bool, str]:
        """Inicia encaminhamento SSH oficial `127.0.0.1:<local> -> VM 127.0.0.1:11434` via ssh_proxy_guard."""
        self.stop_loopback_ssh_tunnel()

        ok, sessions, err = self.list_sessions()
        if not ok or not any(s.name == session_name for s in sessions):
            return False, f"Sessão '{session_name}' não confirmada em `colab sessions` ({err})."

        lease_file = self.lease_path(session_name)
        if not lease_file.exists():
            return False, f"Lease local ausente para '{session_name}'."

        key_path = self.ensure_ed25519_keypair()
        local_port = self.settings.colab.tunnel_local_port
        remote_port = self.settings.colab.remote_ollama_port

        py_exe = self._resolve_console_python().as_posix()
        colab_bin = self.settings.colab.cli_binary.as_posix()
        cfg_path = self.settings.colab.sessions_config_path.as_posix()
        lease_posix = lease_file.as_posix()
        key_posix = key_path.as_posix()

        proxy_cmd = (
            f'"{py_exe}" -m aihub.backends.ssh_proxy_guard '
            f'--colab-bin "{colab_bin}" '
            f'--config "{cfg_path}" '
            f'--auth {self.settings.colab.auth_provider} '
            f'--lease-file "{lease_posix}" '
            f'--session {session_name} '
            f'--identity "{key_posix}"'
        )

        ssh_cmd = [
            "ssh",
            "-N",
            "-T",
            "-L",
            f"127.0.0.1:{local_port}:127.0.0.1:{remote_port}",
            "-i",
            key_posix,
            "-o",
            f"ProxyCommand={proxy_cmd}",
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=nul",
            "-o",
            "ControlMaster=no",
            "-o",
            "ControlPath=none",
            "-o",
            "ExitOnForwardFailure=yes",
            "-o",
            "ServerAliveInterval=30",
            "-o",
            "ServerAliveCountMax=3",
            "root@colab-runtime",
        ]

        env = self._cli_env()
        proc = subprocess.Popen(
            ssh_cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            **win_no_window_kwargs(),
        )
        self._tunnel_proc = proc
        self._tunnel_session = session_name

        # Aguarda estabilização (1ª conexão SSH instala/sobe sshd no container Colab, podendo levar 15-25s)
        deadline = time.monotonic() + 28.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                stderr_txt = sanitize_text(proc.stderr.read() if proc.stderr else "")
                self._tunnel_proc = None
                return False, f"Túnel SSH encerrado pelo runtime (encaminhamento não suportado ou negado): {stderr_txt}"
            try:
                with httpx.Client(timeout=1.5) as client:
                    r = client.get(f"http://127.0.0.1:{local_port}/api/tags")
                    if r.status_code == 200:
                        return True, f"http://127.0.0.1:{local_port}"
            except Exception:
                time.sleep(0.6)

        self.stop_loopback_ssh_tunnel()
        return False, "Timeout ao validar porta encaminhada 127.0.0.1 no túnel SSH; usando fallback oficial `colab exec`."

    def stop_loopback_ssh_tunnel(self) -> None:
        if self._tunnel_proc is not None:
            try:
                self._tunnel_proc.terminate()
                self._tunnel_proc.wait(timeout=5)
            except Exception:
                try:
                    self._tunnel_proc.kill()
                except Exception:
                    pass
            finally:
                self._tunnel_proc = None
                self._tunnel_session = None

    def relay_http_via_colab_exec(
        self,
        session_name: str,
        method: str,
        remote_path: str,
        json_body: dict[str, Any] | None = None,
        timeout: float = 180.0,
        *, on_partial=None,
    ) -> tuple[int, dict[str, Any] | str]:
        """Fallback oficial (Fase E.4): envia requisição serializada ao Ollama em 127.0.0.1 dentro da VM via `colab exec`."""
        req_envelope = {
            "method": method.upper(),
            "url": f"http://127.0.0.1:{self.settings.colab.remote_ollama_port}{remote_path}",
            "body": streaming_body(json_body) if on_partial else json_body,
            "timeout": max(5.0, timeout - 10.0),
        }
        b64_payload = base64.b64encode(json.dumps(req_envelope).encode("utf-8")).decode("ascii")

        # Passa payload base64 via stdin do script Python (evita limite Win32 CreateProcessW de 32.767 chars / WinError 206 em `--env`)
        bridge_script = (
            "import base64, json, urllib.request, urllib.error\n"
            f"env_b64 = '{b64_payload}'\n"
            "req_data = json.loads(base64.b64decode(env_b64).decode('utf-8'))\n"
            "body_bytes = json.dumps(req_data['body']).encode('utf-8') if req_data['body'] is not None else None\n"
            "headers = {'Content-Type': 'application/json'} if body_bytes is not None else {}\n"
            "req = urllib.request.Request(req_data['url'], data=body_bytes, headers=headers, method=req_data['method'])\n"
            "try:\n"
            "    with urllib.request.urlopen(req, timeout=req_data['timeout']) as resp:\n"
            "        if (req_data['body'] or {}).get('stream') and 'text/event-stream' in resp.headers.get('Content-Type', ''):\n"
            "            for part in resp:\n"
            "                print('AIHUB_SSE:' + part.decode('utf-8').strip(), flush=True)\n"
            "        else:\n"
            "            raw = resp.read().decode('utf-8', errors='replace')\n"
            "            print('AIHUB_BRIDGE_JSON:' + json.dumps({'status': resp.status, 'body': raw}))\n"
            "except urllib.error.HTTPError as e:\n"
            "    raw = e.read().decode('utf-8', errors='replace')\n"
            "    print('AIHUB_BRIDGE_JSON:' + json.dumps({'status': e.code, 'body': raw}))\n"
            "except Exception as e:\n"
            "    print('AIHUB_BRIDGE_JSON:' + json.dumps({'status': 502, 'body': json.dumps({'error': str(e)})}))\n"
        )
        stream = ChatStream(on_partial)
        def receive(line):
            if line.startswith("AIHUB_SSE:"):
                stream.feed(line.removeprefix("AIHUB_SSE:"))
        try:
            ok, stdout, stderr = self.exec_inline_python(
                session_name, bridge_script, env_vars=None, timeout=timeout,
                **({"on_line": receive} if on_partial else {}),
            )
        finally:
            if not stream.done and stream.text:
                on_partial(stream.text, force=True)
        if on_partial and (stream.done or stream.text or stream.tools or stream.error):
            return 200, stream.finish()
        for line in reversed(stdout.splitlines()):
            if line.startswith("AIHUB_BRIDGE_JSON:"):
                envelope = json.loads(line[len("AIHUB_BRIDGE_JSON:") :])
                status_code = int(envelope.get("status", 502))
                body_str = envelope.get("body", "")
                try:
                    return status_code, json.loads(body_str)
                except Exception:
                    return status_code, body_str
        return 502, {"error": "O Colab não concluiu a resposta."}

    def stop_managed_session(self, session_name: str, reason: str = "user_stop") -> tuple[bool, str]:
        """Encerra VM gerenciada pelo Hub, confirma liberação em `colab sessions` e atualiza lease."""
        prefix = f"{self.settings.colab.session_prefix}-"
        lease = self.read_lease(session_name)
        if not session_name.startswith(prefix) and (not lease or lease.get("owner") != "slt-aihub"):
            return False, f"Recusado: '{session_name}' não pertence ao AI Hub (proteção contra encerrar VM externa)."

        if self._tunnel_session == session_name:
            self.stop_loopback_ssh_tunnel()

        self.write_lease(session_name, {**(lease or {}), "status": "stopping", "stop_reason": reason})

        endpoint = (lease or {}).get("endpoint", "")
        stopped_ok = False
        last_err = ""
        delay = 2.0

        for attempt in range(3):
            target = session_name if attempt < 2 or not endpoint else endpoint
            try:
                proc = self.run_cli(["stop", "-s", target], timeout=45.0)
                combined = f"{proc.stdout}\n{proc.stderr}"
                if proc.returncode == 0 or "not found" in combined.lower():
                    stopped_ok = True
                    break
                last_err = sanitize_text(combined.strip())
            except Exception as exc:
                last_err = sanitize_text(str(exc))
            time.sleep(delay)
            delay *= 2

        ok_list, active_sessions, list_err = self.list_sessions()
        still_present = any(
            s.name == session_name or (endpoint and s.endpoint == endpoint)
            for s in active_sessions
        )

        if ok_list and not still_present:
            self.write_lease(
                session_name,
                {
                    **(lease or {}),
                    "status": "stopped",
                    "stopped_at_utc": to_utc_iso(),
                    "stop_reason": reason,
                },
            )
            return True, "Sessão encerrada e ausência confirmada em `colab sessions`."

        # Caso de falha de rede ou não confirmação: sinalizar ESTADO DESCONHECIDO!
        self.write_lease(
            session_name,
            {
                **(lease or {}),
                "status": "unknown",
                "stop_reason": reason,
                "last_error": last_err or list_err or "Sessão ainda listada após stop",
            },
        )
        msg = (
            f"ESTADO DESCONHECIDO ao encerrar '{session_name}' (stopped_cmd={stopped_ok}, list_ok={ok_list}). "
            "AÇÃO MANUAL IMEDIATA: abra https://colab.research.google.com/ -> menu Runtime -> "
            "'Manage sessions' (Gerenciar sessões) e encerre/exclua o runtime para interromper consumo de CCUs. "
            f"Detalhe: {last_err or list_err}"
        )
        return False, msg

    def get_session_browser_url(self, session_name: str, open_browser: bool = False) -> tuple[bool, str]:
        args = ["url", "-s", session_name]
        if open_browser:
            args.append("--open")
        proc = self.run_cli(args, timeout=15.0)
        if proc.returncode != 0:
            return False, sanitize_text(f"{proc.stdout}\n{proc.stderr}".strip())
        return True, proc.stdout.strip()
