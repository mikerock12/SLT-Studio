"""Guard para ProxyCommand OpenSSH: impede criação implícita de VM pelo `--proxy-mode`."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Supervised ProxyCommand guard for google-colab-cli")
    parser.add_argument("--colab-bin", required=True)
    parser.add_argument("--config", required=True)
    parser.add_argument("--auth", default="oauth2")
    parser.add_argument("--lease-file", required=True)
    parser.add_argument("--session", required=True)
    parser.add_argument("--identity", required=True)
    args = parser.parse_args(argv)

    lease_path = Path(args.lease_file)
    if not lease_path.exists():
        sys.stderr.write(f"[aihub-guard] Bloqueado: lease inexistente para sessão '{args.session}'.\n")
        return 2

    try:
        lease = json.loads(lease_path.read_text(encoding="utf-8"))
    except Exception as exc:
        sys.stderr.write(f"[aihub-guard] Bloqueado: lease inválido ({exc}).\n")
        return 2

    if lease.get("status") not in ("leased", "active"):
        sys.stderr.write(
            f"[aihub-guard] Bloqueado: sessão '{args.session}' não está ativa no lease (status={lease.get('status')}).\n"
        )
        return 2

    sessions_cfg = Path(args.config)
    if not sessions_cfg.exists():
        sys.stderr.write("[aihub-guard] Bloqueado: arquivo sessions.json ausente; criação implícita negada.\n")
        return 2

    try:
        raw_sessions = json.loads(sessions_cfg.read_text(encoding="utf-8"))
        sessions_map = raw_sessions.get("sessions", raw_sessions) if isinstance(raw_sessions, dict) else {}
        if args.session not in sessions_map:
            sys.stderr.write(
                f"[aihub-guard] Bloqueado: sessão '{args.session}' ausente em sessions.json; recusando auto-create.\n"
            )
            return 2
    except Exception as exc:
        sys.stderr.write(f"[aihub-guard] Bloqueado: falha ao validar sessions.json ({exc}).\n")
        return 2

    cmd = [
        args.colab_bin,
        "--config",
        args.config,
        "--auth",
        args.auth,
        "ssh",
        "--proxy-mode",
        "-s",
        args.session,
        "-i",
        args.identity,
    ]
    kwargs = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)} if os.name == "nt" else {}
    proc = subprocess.Popen(cmd, **kwargs)
    return proc.wait()


if __name__ == "__main__":
    raise SystemExit(main())
