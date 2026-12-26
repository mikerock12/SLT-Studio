"""Geração solta da conexão: o processo continua na VM e o PC volta a acompanhar se a rede cair.

Este texto roda no kernel do Colab, que guarda as variáveis entre uma chamada e outra.
"""
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

_STUDIO_JOBS = globals().get("_STUDIO_JOBS", {})
_STUDIO_BASE = Path("/content") if Path("/content").is_dir() else Path(tempfile.gettempdir())


def _studio_file(key, kind):
    return _STUDIO_BASE / f".studio-{key}.{kind}"


def _studio_run(data, seconds=60):
    job = json.loads(data)
    key = job["job_id"]
    # Só o andamento e o resultado vão para o disco da VM. O pedido segue pela entrada do processo.
    fd = os.open(_studio_file(key, "log"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as log:
        proc = subprocess.Popen([sys.executable, "-c", job["source"]], stdin=subprocess.PIPE, stdout=log,
                                stderr=subprocess.DEVNULL, start_new_session=True)
    _STUDIO_JOBS[key] = proc
    _studio_file(key, "pid").write_text(str(proc.pid))
    try:
        proc.stdin.write(data)
        proc.stdin.close()
    except OSError:
        pass  # O processo caiu ao abrir. O acompanhamento informa.
    _studio_follow(key, 0, seconds)


def _studio_alive(key):
    if key in _STUDIO_JOBS:
        return _STUDIO_JOBS[key].poll() is None
    try:  # Kernel reiniciado: confere o processo pelo número.
        pid = int(_studio_file(key, "pid").read_text())
        return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0] not in "ZX"
    except (OSError, ValueError, IndexError):
        return False


def _studio_follow(key, offset, seconds=60):
    """Repassa as linhas novas por um tempo curto. `offset` negativo recomeça da última linha útil."""
    path, end = _studio_file(key, "log"), time.monotonic() + seconds
    if not path.is_file():
        return print("STUDIO_LOST", flush=True)
    with path.open("rb") as log:
        if offset < 0:
            offset = position = 0
            for line in log:
                if line.endswith(b"\n") and line.startswith(b"STUDIO_") and b'"beat"' not in line:
                    offset = position
                position += len(line)
        log.seek(offset)
        while True:
            alive = _studio_alive(key)  # Antes da leitura, para não perder a última linha.
            line = log.readline()
            if line.endswith(b"\n"):
                offset = log.tell()
                if line.startswith((b"STUDIO_MEDIA:", b"STUDIO_PROGRESS:")):
                    print(line.decode(errors="replace").rstrip(), flush=True)
                if line.startswith(b"STUDIO_MEDIA:"):
                    return
                continue
            if not alive:
                return print("STUDIO_LOST", flush=True)
            if time.monotonic() >= end:
                return print(f"STUDIO_MORE:{offset}", flush=True)
            log.seek(offset)
            time.sleep(0.3)


def _studio_stop(key):
    """Encerra o processo e os filhos dele, para a GPU parar na hora, e apaga o registro."""
    if _studio_alive(key):
        try:
            os.killpg(int(_studio_file(key, "pid").read_text()), signal.SIGKILL)
        except (AttributeError, OSError, ValueError):
            if key in _STUDIO_JOBS:
                _STUDIO_JOBS[key].kill()
    proc = _STUDIO_JOBS.pop(key, None)
    if proc:
        proc.wait(timeout=20)
    for kind in ("log", "pid"):
        _studio_file(key, kind).unlink(missing_ok=True)
