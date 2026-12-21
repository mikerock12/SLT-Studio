"""Armazenamento por usuário para o perfil local e as integrações do Studio."""

from __future__ import annotations

import re
from pathlib import Path
from tempfile import NamedTemporaryFile

from aihub.hf_access import _protect, _unprotect
from aihub.storage import apply_local_user_acl


def _path(settings, name: str) -> Path:
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", name):
        raise ValueError("Identificador de chave inválido.")
    return Path(settings.storage.state_dir) / "secrets" / f"studio-{name}.dpapi"


def save_secret(settings, name: str, value: str) -> None:
    path = _path(settings, name)
    if not re.fullmatch(r"[!-~]{1,65536}", value):
        raise ValueError("Chave inválida. Confira o tamanho e remova espaços.")
    encrypted = _protect(value.encode("ascii"))
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    apply_local_user_acl(path.parent)
    file = NamedTemporaryFile(dir=path.parent, delete=False)
    temp = Path(file.name)
    try:
        with file:
            file.write(encrypted)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def load_secret(settings, name: str) -> str | None:
    path = _path(settings, name)
    try:
        return _unprotect(path.read_bytes()).decode("ascii")
    except (OSError, UnicodeError, ValueError):
        return None


def describe_secret(settings, name: str) -> dict:
    value = load_secret(settings, name)
    return {"saved": bool(value), "last4": value[-4:] if value and len(value) > 4 else ""}


def delete_secret(settings, name: str) -> bool:
    try:
        _path(settings, name).unlink()
    except FileNotFoundError:
        return False
    return True
