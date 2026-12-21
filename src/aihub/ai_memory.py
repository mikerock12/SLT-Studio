"""Integração com o ai-memory (Fábio Akita, MIT): memória de longo prazo compartilhada.

https://github.com/akitaonrails/ai-memory

O ai-memory guarda o que os agentes de código aprendem (decisões, tentativas que
falharam, pendências) numa wiki em Markdown, servida em 127.0.0.1:49374. Com ele, o
Claude Code, o Codex, o Gemini CLI, o OpenCode e outros continuam o trabalho uns dos
outros, em vários projetos ao mesmo tempo.

O que o Studio faz:
* encontra o executável oficial (instalação nativa, Scoop ou PATH) e mostra o estado;
* instala, só quando a pessoa pede, a release oficial para Windows, conferindo o
  SHA-256 publicado junto (o mesmo cuidado do install.ps1 oficial);
* abre os agentes por ``ai-memory run <agente>`` quando a integração está ligada;
* dá ao chat do Studio uma ferramenta de busca na memória do projeto.

No Windows nativo o ai-memory ainda é marcado como experimental pelo autor.
O celular acessa a memória através do PC.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import zipfile
from pathlib import Path
from typing import Any

import httpx

from aihub.settings import sanitize_text, win_no_window_kwargs

RELEASE_BASE = "https://github.com/akitaonrails/ai-memory/releases/latest/download/"
WINDOWS_ASSET = "ai-memory-windows-x86_64.zip"
SERVER_URL = "http://127.0.0.1:49374"
RUN_ALIASES = {
    "claude": "claude", "codex": "codex", "gemini": "gemini", "opencode": "opencode",
    "kimi": "kimi", "grok": "grok", "antigravity": "antigravity",
}
_QUERY_RE = re.compile(r"^[^\x00-\x1f]{1,200}$")


def install_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / "Programs" / "ai-memory"


def find_binary() -> str:
    exe = "ai-memory.exe" if os.name == "nt" else "ai-memory"
    candidate = install_dir() / exe
    if candidate.is_file():
        return str(candidate)
    return shutil.which("ai-memory") or ""


def _run(args: list[str], timeout: float = 20.0, cwd: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=timeout, cwd=cwd, check=False, stdin=subprocess.DEVNULL, **win_no_window_kwargs())


def status(settings) -> dict[str, Any]:
    from aihub import preferences
    binary = find_binary()
    version = ""
    if binary:
        try:
            proc = _run([binary, "--version"], timeout=10)
            version = sanitize_text((proc.stdout or proc.stderr).strip().splitlines()[0] if (proc.stdout or proc.stderr) else "")
        except (OSError, subprocess.TimeoutExpired):
            version = ""
    server = False
    try:
        server = httpx.get(SERVER_URL + "/", timeout=1.5).status_code < 500
    except httpx.HTTPError:
        server = False
    return {"installed": bool(binary), "version": version, "server_running": server,
            "enabled": bool(preferences.load(settings)["memory"]["enabled"]),
            "windows_note": "No Windows nativo o ai-memory ainda é experimental."}


def set_enabled(settings, enabled: bool) -> dict[str, Any]:
    from aihub import preferences
    if enabled and not find_binary():
        raise ValueError("Instale o ai-memory antes de ligar a integração.")
    preferences.update(settings, "memory", {"enabled": bool(enabled)})
    return status(settings)


def run_wrapper(settings, agent_key: str) -> list[str] | None:
    """`ai-memory run <agente>` quando a integração está ligada; senão, None."""
    from aihub import preferences
    alias = RUN_ALIASES.get(agent_key)
    binary = find_binary()
    if not alias or not binary or not preferences.load(settings)["memory"]["enabled"]:
        return None
    return [binary, "run", alias]


def search(settings, query: str, workspace: str, limit: int = 8) -> list[dict[str, Any]]:
    """Busca na memória do projeto (pasta atual); usada como ferramenta do chat do Studio."""
    from aihub import preferences
    binary = find_binary()
    if not binary or not preferences.load(settings)["memory"]["enabled"]:
        raise RuntimeError("A memória ai-memory não está ligada no Studio.")
    if not _QUERY_RE.fullmatch(query or ""):
        raise ValueError("Busca inválida.")
    proc = _run([binary, "search", query, "--json", "-n", str(max(1, min(limit, 20)))], timeout=20, cwd=workspace)
    if proc.returncode != 0:
        raise RuntimeError("O ai-memory não respondeu à busca. Confira se o servidor está ligado.")
    try:
        data = json.loads(proc.stdout or "[]")
    except ValueError:
        return [{"text": sanitize_text(proc.stdout)[:4000]}]
    items = data.get("results", data) if isinstance(data, dict) else data
    return [{k: (sanitize_text(v)[:1500] if isinstance(v, str) else v) for k, v in it.items()}
            for it in (items or [])[:limit] if isinstance(it, dict)]


def install_release(http=httpx, dest: Path | None = None) -> dict[str, Any]:
    """Baixa a release oficial para Windows, confere o SHA-256 e descompacta.

    Mesmas regras do install.ps1 oficial: recusa checksum ausente ou diferente,
    entradas com caminho absoluto ou '..' e destino já existente.
    """
    dest = dest or install_dir()
    if dest.exists():
        raise RuntimeError("Já existe uma instalação do ai-memory. Use `ai-memory upgrade` para atualizar.")
    zresp = http.get(RELEASE_BASE + WINDOWS_ASSET, follow_redirects=True, timeout=180)
    sresp = http.get(RELEASE_BASE + WINDOWS_ASSET + ".sha256", follow_redirects=True, timeout=30)
    if zresp.status_code != 200 or sresp.status_code != 200:
        raise RuntimeError("Não foi possível baixar a release oficial do ai-memory.")
    expected = (sresp.text.strip().split() or [""])[0].lower()
    actual = hashlib.sha256(zresp.content).hexdigest()
    if not re.fullmatch(r"[0-9a-f]{64}", expected) or expected != actual:
        raise RuntimeError("O SHA-256 da release não confere. Nada foi instalado.")
    with zipfile.ZipFile(io.BytesIO(zresp.content)) as zf:
        for name in zf.namelist():
            if name.startswith(("/", "\\")) or ":" in name or ".." in Path(name).parts:
                raise RuntimeError("Arquivo da release com caminho inseguro. Nada foi instalado.")
        staging = dest.with_name(dest.name + ".staging")
        if staging.exists():
            shutil.rmtree(staging)
        zf.extractall(staging)
    os.replace(staging, dest)
    return {"ok": True, "path": str(dest), "sha256": actual}


def setup_command() -> list[str]:
    """`ai-memory setup` numa janela visível: cria a pasta de dados, liga o servidor no logon
    e conecta os agentes encontrados (o próprio comando oficial mostra o que faz)."""
    binary = find_binary()
    if not binary:
        raise RuntimeError("Instale o ai-memory primeiro.")
    return [binary, "setup"]
