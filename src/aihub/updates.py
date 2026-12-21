"""Sobre e atualização automática do Studio no Windows.

O portal de apps da Smells Like Tech publica a versão mais recente em
``/api/releases/<slug>`` (JSON com ``version``, ``name``, ``size``, ``url``,
``sha256`` e ``notes``). O Studio:

1. consulta só esse endereço, por HTTPS;
2. aceita baixar só de ``https://github.com/<dono>/`` em ``/releases/download/``;
3. confere tamanho e SHA-256 antes de aceitar o instalador;
4. roda o instalador Inno Setup em modo silencioso na mesma pasta, com
   ``/RESTARTAPP=1``, e fecha o app; o instalador reabre o Studio no fim.

Num checkout do Git (sem ``unins000.exe``) o Studio só mostra a versão e o link
do portal, porque a atualização é feita com ``git pull``.
"""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

import httpx

from aihub import __version__

PORTAL = "https://softwares.smellsliketech.com.br"
RELEASE_SLUG = "slt-studio-windows"
PAGE_URL = PORTAL + "/apps/slt-studio/"
ASSET_PREFIX = "https://github.com/mikerock12/"
INSTALLER_RE = re.compile(r"^SmellsLikeTech-AIHub-Setup-\d+(\.\d+){1,3}\.exe$")
MAX_INSTALLER = 512 * 1024 * 1024
MAX_METADATA = 64 * 1024


def parse_version(text: str) -> tuple[int, ...]:
    m = re.match(r"^v?(\d+(?:\.\d+){0,3})$", str(text or "").strip())
    if not m:
        raise ValueError(f"Versão inválida: {text!r}")
    return tuple(int(p) for p in m.group(1).split("."))


def is_newer(latest: str, current: str = __version__) -> bool:
    a, b = parse_version(latest), parse_version(current)
    n = max(len(a), len(b))
    return a + (0,) * (n - len(a)) > b + (0,) * (n - len(b))


def is_installed(root: Path) -> bool:
    """Instalado pelo instalador (tem desinstalador) e não um checkout do Git."""
    return (root / "unins000.exe").exists() and not (root / ".git").exists()


def validate_release(doc: Any) -> dict[str, Any]:
    if not isinstance(doc, dict):
        raise ValueError("Resposta do portal inválida.")
    version = str(doc.get("version") or "")
    parse_version(version)
    name = str(doc.get("name") or "")
    url = str(doc.get("url") or "")
    sha = str(doc.get("sha256") or "").lower()
    size = doc.get("size")
    if not INSTALLER_RE.match(name):
        raise ValueError("O portal indicou um arquivo com nome inesperado.")
    if not (url.startswith(ASSET_PREFIX) and "/releases/download/" in url and url.endswith("/" + name)):
        raise ValueError("O portal indicou um endereço de download fora do GitHub do projeto.")
    if not re.fullmatch(r"[0-9a-f]{64}", sha):
        raise ValueError("O portal não informou o SHA-256 do instalador.")
    if not isinstance(size, int) or not 0 < size <= MAX_INSTALLER:
        raise ValueError("O portal informou um tamanho inválido.")
    return {"version": version.lstrip("v"), "name": name, "url": url, "sha256": sha, "size": size,
            "notes": str(doc.get("notes") or "")[:4000]}


class Updater:
    def __init__(self, settings, *, http=httpx, has_active_sessions: Callable[[], bool] = lambda: False,
                 exit_app: Callable[[], None] | None = None, popen=subprocess.Popen) -> None:
        self.settings = settings
        self._http = http
        self._busy = has_active_sessions
        self._exit = exit_app or (lambda: os._exit(0))
        self._popen = popen
        self._lock = threading.Lock()
        self.release: dict[str, Any] | None = None
        self.state: dict[str, Any] = {"phase": "idle", "done": 0, "total": 0, "error": "", "file": None}

    @property
    def root(self) -> Path:
        return Path(self.settings.root_dir)

    def about(self) -> dict[str, Any]:
        return {"version": __version__, "installed": is_installed(self.root), "page_url": PAGE_URL,
                "release": self.release, "state": {k: v for k, v in self.state.items() if k != "file"}}

    def check(self) -> dict[str, Any]:
        r = self._http.get(f"{PORTAL}/api/releases/{RELEASE_SLUG}", timeout=15.0, follow_redirects=False,
                           headers={"Accept": "application/json"})
        if r.status_code != 200 or len(r.content) > MAX_METADATA:
            raise ValueError(f"O portal respondeu {r.status_code}.")
        rel = validate_release(r.json())
        self.release = rel
        return {**self.about(), "available": is_newer(rel["version"])}

    def _dir(self) -> Path:
        d = Path(self.settings.storage.state_dir) / "updates"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def download(self) -> dict[str, Any]:
        """Baixa e confere o instalador. Roda numa thread; o progresso fica em ``state``."""
        rel = self.release
        if not rel or not is_newer(rel["version"]):
            raise ValueError("Nenhuma versão nova para baixar. Busque atualização primeiro.")
        if not is_installed(self.root):
            raise ValueError("Este Studio roda de um checkout do Git: atualize com git pull.")
        if not self._lock.acquire(blocking=False):
            raise ValueError("Já existe um download em andamento.")
        try:
            target = self._dir() / rel["name"]
            part = target.with_suffix(".part")
            self.state = {"phase": "downloading", "done": 0, "total": rel["size"], "error": "", "file": None}
            digest = hashlib.sha256()
            with self._http.stream("GET", rel["url"], timeout=60.0, follow_redirects=True) as r:
                if r.status_code != 200:
                    raise ValueError(f"O download respondeu {r.status_code}.")
                with open(part, "wb") as fh:
                    for chunk in r.iter_bytes():
                        self.state["done"] += len(chunk)
                        if self.state["done"] > rel["size"]:
                            raise ValueError("O arquivo baixado é maior que o informado pelo portal.")
                        digest.update(chunk)
                        fh.write(chunk)
            if self.state["done"] != rel["size"] or digest.hexdigest() != rel["sha256"]:
                part.unlink(missing_ok=True)
                raise ValueError("O instalador baixado não confere com o SHA-256 do portal. Nada foi instalado.")
            os.replace(part, target)
            self.state.update(phase="ready", file=str(target))
            return self.about()
        except Exception as exc:
            self.state.update(phase="error", error=str(exc)[:300])
            raise
        finally:
            self._lock.release()

    def install(self) -> dict[str, Any]:
        """Roda o instalador conferido em modo silencioso e fecha o Studio; o instalador reabre o app."""
        path = Path(self.state.get("file") or "")
        if self.state.get("phase") != "ready" or not path.is_file() or not INSTALLER_RE.match(path.name):
            raise ValueError("Baixe a atualização antes de instalar.")
        if self._busy():
            raise ValueError("Desconecte a máquina do Colab antes de atualizar.")
        # Confere de novo: o arquivo pode ter mudado no disco depois do download.
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for block in iter(lambda: fh.read(1 << 20), b""):
                h.update(block)
        if not self.release or h.hexdigest() != self.release["sha256"]:
            raise ValueError("O instalador mudou depois do download. Baixe de novo.")
        args = [str(path), "/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/CLOSEAPPLICATIONS",
                "/RESTARTAPP=1", f"/DIR={self.root}"]
        flags = 0
        if sys.platform == "win32":
            flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
        self._popen(args, cwd=str(path.parent), creationflags=flags, close_fds=True)
        self.state["phase"] = "installing"

        def _later() -> None:
            time.sleep(1.5)
            self._exit()

        threading.Thread(target=_later, daemon=True).start()
        return self.about()
