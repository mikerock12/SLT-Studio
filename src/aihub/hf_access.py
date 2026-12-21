"""Acesso aos modelos gated do Hugging Face, verificado no PC antes de alocar GPU.

O token é digitado pela pessoa no Studio, validado na API oficial e guardado
somente neste perfil do Windows, cifrado com DPAPI. Nunca vai para logs, Git,
SQLite ou respostas da API. Só segue para a VM no job de preparação do modelo.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

import httpx

from aihub.storage import apply_local_user_acl

HF_ENDPOINT = "https://huggingface.co"
TOKENS_PAGE = "https://huggingface.co/settings/tokens"
TOKEN_RE = re.compile(r"hf_[A-Za-z0-9]{30,80}")
TIMEOUT = 10.0

MESSAGES = {
    "ok": "Acesso aprovado no Hugging Face.",
    "no_auth": "Entre no Hugging Face: crie um token de leitura e cole no Studio.",
    "invalid_token": "O token salvo foi recusado. Gere um novo token de leitura.",
    "license_pending": "Aceite a licença na página do modelo com a mesma conta do token.",
    "not_found": "O repositório não foi encontrado ou o token não tem permissão de leitura.",
    "network": "Não foi possível consultar o Hugging Face agora. Verifique a conexão.",
}


# --- Armazenamento local (DPAPI no Windows) -------------------------------------------------

def _token_path(settings) -> Path:
    return Path(settings.storage.state_dir) / "hf_token.dpapi"


def _dpapi(data: bytes, protect: bool) -> bytes:
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    buf = ctypes.create_string_buffer(data, len(data))
    src = Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out = Blob()
    crypt32, kernel32 = ctypes.windll.crypt32, ctypes.windll.kernel32
    fn = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    # Flag 0x1 = CRYPTPROTECT_UI_FORBIDDEN.
    if not fn(ctypes.byref(src), None, None, None, None, 0x1, ctypes.byref(out)):
        raise OSError("DPAPI recusou a operação.")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(out.pbData)


def _protect(data: bytes) -> bytes:
    return _dpapi(data, True) if os.name == "nt" else data


def _unprotect(data: bytes) -> bytes:
    return _dpapi(data, False) if os.name == "nt" else data


def has_token(settings) -> bool:
    return _token_path(settings).is_file()


def load_token(settings) -> str | None:
    path = _token_path(settings)
    if not path.is_file():
        return None
    try:
        token = _unprotect(path.read_bytes()).decode("ascii")
    except Exception:
        return None
    return token if TOKEN_RE.fullmatch(token) else None


def save_token(settings, token: str) -> None:
    path = _token_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(_protect(token.encode("ascii")))
    if os.name != "nt":
        os.chmod(tmp, 0o600)
    tmp.replace(path)
    try:
        apply_local_user_acl(path)
    except Exception:
        pass


def delete_token(settings) -> bool:
    path = _token_path(settings)
    existed = path.is_file()
    path.unlink(missing_ok=True)
    return existed


# --- API oficial ----------------------------------------------------------------------------

def _request(url: str, token: str | None) -> int:
    """Devolve só o status HTTP. Nunca registra cabeçalhos ou corpo."""
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    with httpx.Client(timeout=TIMEOUT, follow_redirects=False) as client:
        return client.get(url, headers=headers).status_code


def validate_token(token: str) -> str:
    """Confere o formato e a validade do token. Devolve um dos estados de MESSAGES."""
    if not TOKEN_RE.fullmatch(token or ""):
        return "invalid_token"
    try:
        status = _request(f"{HF_ENDPOINT}/api/whoami-v2", token)
    except httpx.HTTPError:
        return "network"
    if status == 200:
        return "ok"
    return "invalid_token" if status in (401, 403) else "network"


def check_access(settings, repo: str) -> str:
    """Estado de acesso ao repositório, sem alocar GPU nem baixar pesos."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*", repo) or ".." in repo:
        return "not_found"
    token = load_token(settings)
    if not token:
        return "no_auth"
    try:
        status = _request(f"{HF_ENDPOINT}/api/models/{repo}/auth-check", token)
    except httpx.HTTPError:
        return "network"
    if status == 200:
        return "ok"
    if status == 401:
        return "invalid_token"
    if status == 403:
        return "license_pending"
    if status == 404:
        return "not_found"
    return "network"


def status(settings, item: dict[str, Any]) -> dict[str, Any]:
    if not item.get("gated"):
        return {"gated": False}
    state = check_access(settings, item.get("repo", item["id"]))
    return {"gated": True, "token": has_token(settings), "state": state, "message": MESSAGES[state],
            "license": item.get("license", ""), "page": item.get("official_source", "")}


def require_access(settings, item: dict[str, Any] | None) -> None:
    """Bloqueia a alocação ou a troca quando o acesso não foi confirmado."""
    if not item or not item.get("gated"):
        return
    state = check_access(settings, item.get("repo", item["id"]))
    if state != "ok":
        raise RuntimeError(f"{item['name']}: {MESSAGES[state]} Nada foi alocado nem baixado.")
