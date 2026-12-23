"""Preferências locais deste PC que não pertencem ao repositório (state/preferences.json)."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from datetime import date
from pathlib import Path
from typing import Any

from aihub.storage import to_utc_iso

_LOCK = threading.Lock()
UNLOCK_SECONDS = 30 * 60
_unlocked_until = 0.0
_failed: list[float] = []

DEFAULTS: dict[str, Any] = {
    # Liberado só com o cadastro local (nome e data de nascimento) indicando 18 anos ou mais.
    # É uma declaração da própria pessoa. A senha é opcional, guardada só como hash scrypt.
    "adult_content": {"enabled": False, "enabled_at_utc": "",
                      "password_hash": "", "password_salt": ""},
    # Integração com o ai-memory (memória compartilhada entre agentes e projetos).
    "memory": {"enabled": False},
    # Sincronização PC/celular pela pasta oculta do app no Google Drive.
    # `mirror_chats` leva também títulos e textos dos chats salvos. Só liga por escolha da pessoa.
    "sync": {"enabled": False, "mirror_chats": False},
    # Padrão: Google Colab com CCUs. As demais opções só valem por escolha explícita.
    "engine": {"target": "colab", "model": "", "provider": "",
               "ssh": {"host": "", "user": "", "port": 22, "key": ""}},
    # Ajustes numéricos por modelo, os mesmos no PC e no celular.
    "models": {},
}
MODEL_FIELDS = {"temperature", "top_p", "max_tokens", "context", "steps", "cfg", "width", "height",
                "seed", "frames", "fps"}


# Padrões antigos do catálogo que estavam errados. Quem só salvou os ajustes sem mudar esses
# números passa a usar o padrão novo; qualquer valor diferente é escolha da pessoa e fica.
SUPERSEDED = {"Qwen/Qwen-Image-2.1": {"steps": 40, "cfg": 4, "width": 1024, "height": 1024},
              "Wan-AI/Wan2.2-TI2V-5B": {"steps": 30, "cfg": 5, "width": 832, "height": 480, "frames": 33}}


def _drop_superseded(models: dict[str, Any]) -> dict[str, Any]:
    result = {}
    for model_id, values in models.items():
        # O cache de pesos no Drive saiu na 1.6.0; ignore a escolha antiga.
        values = {k: v for k, v in values.items() if k != "drive_cache"}
        old = SUPERSEDED.get(model_id)
        if old and all(values.get(k) == v for k, v in old.items()):
            values = {k: v for k, v in values.items() if k not in old}
        result[model_id] = values
    return result


def _path(settings) -> Path:
    return Path(settings.storage.state_dir) / "preferences.json"


def load(settings) -> dict[str, Any]:
    path = _path(settings)
    data: dict[str, Any] = json.loads(json.dumps(DEFAULTS))
    try:
        stored = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(stored, dict):
            for key, value in stored.items():
                if key == "models" and isinstance(value, dict):
                    data[key] = _drop_superseded({k: v for k, v in value.items() if isinstance(v, dict)})
                elif key in data and isinstance(value, dict):
                    data[key].update({k: v for k, v in value.items() if k in data[key]})
    except (OSError, ValueError):
        pass
    return data


def public_view(settings) -> dict[str, Any]:
    """O que o painel pode ver: nunca o hash nem o sal da senha."""
    data = load(settings)
    adult = data["adult_content"]
    prof = load_profile(settings)
    data["adult_content"] = {
        "enabled": adult_enabled(settings), "enabled_at_utc": adult["enabled_at_utc"],
        "password_set": bool(adult["password_hash"]), "unlocked": adult_unlocked(settings),
        "profile_set": bool(prof), "profile_adult": profile_is_adult(settings),
    }
    data["profile"] = {"name": prof["name"]} if prof else None
    return data


def _save(settings, data: dict[str, Any]) -> None:
    path = _path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    if os.name != "nt":
        os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def update(settings, section: str, value: dict[str, Any]) -> dict[str, Any]:
    if section not in DEFAULTS or section == "adult_content":
        raise ValueError("Seção de preferências inválida.")
    with _LOCK:
        data = load(settings)
        data[section] = value
        _save(settings, data)
    return data


def set_model(settings, model_id: str, values: dict[str, Any]) -> dict[str, Any]:
    """Guarda os ajustes numéricos de um modelo. Vazio volta aos padrões."""
    # Um celular ainda não atualizado pode mandar a opção antiga.
    values = {k: v for k, v in values.items() if k != "drive_cache"}
    if set(values) - MODEL_FIELDS or not all(
            isinstance(v, (int, float)) and not isinstance(v, bool) and -1 <= v <= 2 ** 32 for v in values.values()):
        raise ValueError("Ajuste de modelo inválido.")
    with _LOCK:
        data = load(settings)
        data["models"].pop(model_id, None)
        if values:
            data["models"][model_id] = values
        _save(settings, data)
    return data["models"]


def generation_values(settings, model_id: str, *, media: bool) -> dict[str, Any]:
    """Ajustes salvos que valem para um pedido deste modelo."""
    saved = load(settings)["models"].get(model_id) or {}
    chat = ("temperature", "top_p", "max_tokens")
    return {k: v for k, v in saved.items()
            if (k not in (*chat, "context") if media else k in chat)}


# --- Cadastro local (nome e data de nascimento), cifrado com DPAPI ---------------------

PROFILE_SECRET = "perfil-local"


def save_profile(settings, name: str, birth_date: str) -> dict[str, Any]:
    from aihub import secret_store
    name = " ".join((name or "").split())
    if not 2 <= len(name) <= 80:
        raise ValueError("Informe o nome (2 a 80 caracteres).")
    try:
        born = date.fromisoformat(birth_date)
    except (TypeError, ValueError):
        raise ValueError("Data de nascimento inválida.") from None
    today = date.today()
    if born > today or born.year < 1900:
        raise ValueError("Data de nascimento inválida.")
    payload = json.dumps({"name": name, "birth_date": born.isoformat()}, ensure_ascii=False)
    secret_store.save_secret(settings, PROFILE_SECRET, payload.encode("utf-8").hex())
    if not profile_is_adult(settings):
        set_adult(settings, False)
    return public_view(settings)


def load_profile(settings) -> dict[str, str] | None:
    from aihub import secret_store
    raw = secret_store.load_secret(settings, PROFILE_SECRET)
    if not raw:
        return None
    try:
        doc = json.loads(bytes.fromhex(raw).decode("utf-8"))
        date.fromisoformat(doc["birth_date"])
        return {"name": str(doc["name"]), "birth_date": str(doc["birth_date"])}
    except (ValueError, KeyError, TypeError):
        return None


def delete_profile(settings) -> dict[str, Any]:
    from aihub import secret_store
    secret_store.delete_secret(settings, PROFILE_SECRET)
    set_adult(settings, False)
    return public_view(settings)


def age_on(born: date, today: date) -> int:
    return today.year - born.year - ((today.month, today.day) < (born.month, born.day))


def profile_is_adult(settings, today: date | None = None) -> bool:
    prof = load_profile(settings)
    if not prof:
        return False
    return age_on(date.fromisoformat(prof["birth_date"]), today or date.today()) >= 18


# --- Modelos uncensored -------------------------------------------------------------------------

def adult_enabled(settings) -> bool:
    """Ligado pela pessoa e com cadastro local de 18 anos ou mais."""
    return bool(load(settings)["adult_content"]["enabled"]) and profile_is_adult(settings)


def set_adult(settings, enabled: bool) -> dict[str, Any]:
    if enabled and not profile_is_adult(settings):
        raise ValueError("Preencha o cadastro com nome e data de nascimento de quem tem 18 anos ou mais.")
    with _LOCK:
        data = load(settings)
        a = data["adult_content"]
        a["enabled"] = bool(enabled)
        a["enabled_at_utc"] = to_utc_iso() if enabled else ""
        _save(settings, data)
    lock_adult()
    return public_view(settings)


def _hash(password: str, salt: bytes) -> str:
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32).hex()


def set_adult_password(settings, new: str, current: str = "") -> dict[str, Any]:
    """Cria, troca ou remove (new vazio) a senha dos modelos uncensored."""
    with _LOCK:
        data = load(settings)
        a = data["adult_content"]
        if a["password_hash"] and not _matches(a, current):
            raise PermissionError("Senha atual incorreta.")
        if new:
            if len(new) < 4 or len(new) > 128:
                raise ValueError("Use uma senha de 4 a 128 caracteres.")
            salt = secrets.token_bytes(16)
            a["password_salt"], a["password_hash"] = salt.hex(), _hash(new, salt)
        else:
            a["password_salt"] = a["password_hash"] = ""
        _save(settings, data)
    lock_adult()
    return public_view(settings)


def _matches(a: dict[str, Any], password: str) -> bool:
    if not a["password_hash"]:
        return True
    try:
        salt = bytes.fromhex(a["password_salt"])
    except ValueError:
        return False
    return hmac.compare_digest(_hash(password or "", salt), a["password_hash"])


def unlock_adult(settings, password: str) -> bool:
    """Libera por 30 minutos neste Studio. Cinco erros seguidos bloqueiam por 5 minutos."""
    global _unlocked_until
    now = time.monotonic()
    _failed[:] = [t for t in _failed if now - t < 300]
    if len(_failed) >= 5:
        raise PermissionError("Muitas tentativas. Aguarde 5 minutos.")
    if not _matches(load(settings)["adult_content"], password):
        _failed.append(now)
        return False
    _failed.clear()
    _unlocked_until = now + UNLOCK_SECONDS
    return True


def lock_adult() -> None:
    global _unlocked_until
    _unlocked_until = 0.0


def adult_unlocked(settings) -> bool:
    a = load(settings)["adult_content"]
    return not a["password_hash"] or time.monotonic() < _unlocked_until
