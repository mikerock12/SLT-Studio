"""Trava uncensored, proteção contra conteúdo com menores, preferências e cofre de chaves."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from aihub import content_guard, preferences, secret_store

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("text,adult,blocked", [
    ("mulher adulta de 30 anos, retrato artístico", True, False),
    ("uma adolescente na praia", True, True),
    ("a teen girl", True, True),
    ("girl aged 15", True, True),
    ("16yo", True, True),
    ("cri.ança", True, True),
    ("loli", True, True),
    ("menina nua", False, True),
    ("NIÑA desnuda", False, True),
    ("crianças brincando no parque", False, False),
    ("versão menor do arquivo", True, False),
    ("ele bebe vinho", True, False),
    ("Write a python function", True, False),
])
def test_prompt_guard(text, adult, blocked):
    assert bool(content_guard.check_prompt(text, adult_model=adult)) is blocked


def test_adult_requires_local_profile_18_plus_and_optional_password(tmp_path):
    settings = SimpleNamespace(storage=SimpleNamespace(state_dir=tmp_path))
    assert preferences.adult_enabled(settings) is False
    with pytest.raises(ValueError):
        preferences.set_adult(settings, True)
    preferences.save_profile(settings, "Pessoa Menor", "2012-03-04")
    with pytest.raises(ValueError):
        preferences.set_adult(settings, True)
    preferences.save_profile(settings, "Pessoa Adulta", "1990-03-04")
    preferences.set_adult(settings, True)
    assert preferences.adult_enabled(settings) is True
    view = preferences.public_view(settings)
    assert view["profile"] == {"name": "Pessoa Adulta"} and "birth_date" not in str(view)
    raw = (tmp_path / "preferences.json").read_text(encoding="utf-8")
    assert "1990" not in raw and "Pessoa" not in raw  # cadastro fica no cofre local, não no JSON
    # Trocar o cadastro para menor de idade desliga a trava na hora.
    preferences.save_profile(settings, "Pessoa Menor", "2012-03-04")
    assert preferences.adult_enabled(settings) is False
    preferences.save_profile(settings, "Pessoa Adulta", "1990-03-04")
    preferences.set_adult(settings, True)
    assert preferences.adult_unlocked(settings) is True  # sem senha
    preferences.set_adult_password(settings, "1234")
    assert "1234" not in (tmp_path / "preferences.json").read_text(encoding="utf-8")
    assert preferences.adult_unlocked(settings) is False
    assert preferences.unlock_adult(settings, "errada") is False
    assert preferences.unlock_adult(settings, "1234") is True
    assert preferences.adult_unlocked(settings) is True
    with pytest.raises(PermissionError):
        preferences.set_adult_password(settings, "nova", current="errada")
    preferences.set_adult_password(settings, "", current="1234")
    assert "password_hash" not in preferences.public_view(settings)["adult_content"]
    preferences.delete_profile(settings)
    assert preferences.adult_enabled(settings) is False


@pytest.mark.parametrize("born,today,adult", [("2008-12-21", "2026-12-21", True), ("2008-12-22", "2026-12-21", False)])
def test_age_boundary(born, today, adult):
    from datetime import date
    assert (preferences.age_on(date.fromisoformat(born), date.fromisoformat(today)) >= 18) is adult


def test_secret_store_never_returns_full_key_in_description(tmp_path):
    settings = SimpleNamespace(storage=SimpleNamespace(state_dir=tmp_path))
    secret_store.save_secret(settings, "minimax", "sk-teste-1234567890abcd")
    assert secret_store.load_secret(settings, "minimax") == "sk-teste-1234567890abcd"
    assert secret_store.describe_secret(settings, "minimax") == {"saved": True, "last4": "abcd"}
    with pytest.raises(ValueError):
        secret_store.save_secret(settings, "../x", "abc")
    with pytest.raises(ValueError):
        secret_store.save_secret(settings, "minimax", "com espaço")
    assert secret_store.delete_secret(settings, "minimax") is True
    assert secret_store.load_secret(settings, "minimax") is None


def test_catalog_adult_entries_are_flagged_without_reference():
    media = json.loads((ROOT / "config/media.json").read_text(encoding="utf-8"))
    models = yaml.safe_load((ROOT / "config/models.yaml").read_text(encoding="utf-8"))["models"]
    adult_media = [m for m in media if m.get("adult")]
    adult_chat = [m for m in models if m.get("adult")]
    assert adult_media and adult_chat
    assert all(not m.get("reference") for m in adult_media)
    assert all(m["official_source"].startswith(("https://huggingface.co/", "https://ollama.com/library/"))
               for m in adult_media + adult_chat)
    ids = {m["id"] for m in models}
    assert {"deepseek-r1:8b", "deepseek-r1:14b", "deepseek-r1:32b", "deepseek-r1:70b",
            "deepseek-coder-v2:16b"} <= ids
    assert not any(":cloud" in i or "minimax" in i.lower() for i in ids)
