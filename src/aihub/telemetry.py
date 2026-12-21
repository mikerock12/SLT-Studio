"""Inventário do host, verificação de discos C:/D: e telemetria sanitizada."""

from __future__ import annotations

import os
import platform
import shutil
import socket
import subprocess
from pathlib import Path
from typing import Any

from aihub.settings import AppSettings, sanitize_obj, sanitize_text, win_no_window_kwargs


def get_disk_usage_gb(drive_path: str) -> dict[str, Any]:
    try:
        usage = shutil.disk_usage(drive_path)
        return {
            "drive": drive_path,
            "exists": True,
            "total_gb": round(usage.total / (1024**3), 2),
            "used_gb": round(usage.used / (1024**3), 2),
            "free_gb": round(usage.free / (1024**3), 2),
        }
    except Exception as exc:
        return {"drive": drive_path, "exists": False, "error": sanitize_text(str(exc))}


def is_port_in_use(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.3)
        return sock.connect_ex((host, port)) == 0


def _probe_tool_version(cmd: list[str], env: dict[str, str] | None = None) -> tuple[bool, str, str]:
    exe = shutil.which(cmd[0], path=(env or os.environ).get("PATH"))
    if not exe and not Path(cmd[0]).exists():
        return False, "", ""
    resolved = str(Path(cmd[0])) if Path(cmd[0]).exists() else (exe or cmd[0])
    try:
        proc = subprocess.run(
            [resolved, *cmd[1:]],
            capture_output=True,
            text=True,
            timeout=8,
            env=env,
            check=False,
            **win_no_window_kwargs(),
        )
        out = (proc.stdout or proc.stderr or "").strip().splitlines()
        first_line = sanitize_text(out[0]) if out else ""
        return True, sanitize_text(resolved), first_line
    except Exception as exc:
        return True, sanitize_text(resolved), f"error: {sanitize_text(str(exc))}"


def collect_host_inventory(settings: AppSettings) -> dict[str, Any]:
    """Coleta diagnóstico sanitizado do PC Windows sem expor caminhos pessoais completos."""
    env = settings.build_d_drive_env()

    disks = {
        "C:": get_disk_usage_gb("C:/") if os.name == "nt" else get_disk_usage_gb("/"),
        "D:": get_disk_usage_gb("D:/") if os.name == "nt" else get_disk_usage_gb(str(settings.root_dir)),
    }

    tools_to_check: dict[str, list[str]] = {
        "pwsh": ["pwsh", "--version"],
        "python": ["python", "--version"],
        "uv": [str(settings.storage.uv_bin_dir / "uv.exe"), "--version"],
        "colab": [str(settings.colab.cli_binary), "version"],
        "git": ["git", "--version"],
        "ssh": ["ssh", "-V"],
        "node": ["node", "--version"],
        "npm": ["npm.cmd" if os.name == "nt" else "npm", "--version"],
        "code": ["code.cmd" if os.name == "nt" else "code", "--version"],
        "codex": ["codex", "--version"],
        "opencode": [str(settings.storage.npm_prefix_dir / "opencode.cmd"), "--version"],
        "aider": [str(settings.storage.uv_bin_dir / "aider.exe"), "--version"],
        "goose": [str(settings.storage.tools_dir / "goose" / "goose.exe"), "--version"],
        "ollama": ["ollama", "--version"],
        "docker": ["docker", "--version"],
    }

    tools_report: dict[str, Any] = {}
    for name, argv in tools_to_check.items():
        found, path_str, ver_str = _probe_tool_version(argv, env=env)
        if not found and Path(argv[0]).name != argv[0]:
            # Fallback para busca no PATH
            found, path_str, ver_str = _probe_tool_version([Path(argv[0]).stem, *argv[1:]], env=env)
        tools_report[name] = {
            "installed": found,
            "path": path_str,
            "version": ver_str,
        }

    ports = {
        "dashboard": {
            "port": settings.hub.dashboard_port,
            "in_use": is_port_in_use("127.0.0.1", settings.hub.dashboard_port),
        },
        "gateway": {
            "port": settings.hub.gateway_port,
            "in_use": is_port_in_use("127.0.0.1", settings.hub.gateway_port),
        },
        "ssh_tunnel": {
            "port": settings.colab.tunnel_local_port,
            "in_use": is_port_in_use("127.0.0.1", settings.colab.tunnel_local_port),
        },
        "local_ollama": {
            "port": 11434,
            "in_use": is_port_in_use("127.0.0.1", 11434),
        },
    }

    storage_compliance = {
        "project_root_on_d": str(settings.root_dir).upper().startswith("D:"),
        "sqlite_on_d": str(settings.storage.sqlite_path).upper().startswith("D:"),
        "models_on_d": str(settings.storage.models_dir).upper().startswith("D:"),
        "caches_on_d": str(settings.storage.cache_dir).upper().startswith("D:"),
        "tools_on_d": str(settings.storage.tools_dir).upper().startswith("D:"),
        "documented_c_exceptions": [
            "Credenciais OAuth2 do google-colab-cli ficam no Windows Credential Manager do SO (keyring), sem arquivo em texto claro.",
            "Metadados globais leves do google-colab-cli (~/.config/colab-cli/settings.json); sessões do Hub usam --config em D:\\SLT-Studio\\state\\colab\\sessions.json.",
            "Binários pré-existentes no host (Git, OpenSSH, Node.js, Python base, VS Code e Codex CLI global) são reutilizados sem movimentação para não quebrar outros projetos.",
        ],
    }

    return sanitize_obj(
        {
            "os": f"{platform.system()} {platform.release()} ({platform.version()})",
            "architecture": platform.machine(),
            "python_runtime": platform.python_version(),
            "disks": disks,
            "ports": ports,
            "tools": tools_report,
            "storage_compliance": storage_compliance,
        }
    )
