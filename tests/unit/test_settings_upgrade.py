"""Regressão da atualização do Studio sobre uma instalação existente."""

from pathlib import Path

import pytest

from aihub.settings import load_settings


@pytest.mark.parametrize("template", ["D:/SmellsLikeTech-AIHub", "D:/SLT-Studio"])
def test_upgrade_keeps_runtime_inside_installation(tmp_path, template):
    config = tmp_path / "config"
    config.mkdir()
    source = Path(__file__).parents[2] / "config" / "settings.example.toml"
    settings = config / "settings.toml"
    settings.write_bytes(source.read_bytes().replace(b"D:/SLT-Studio", template.encode()))
    original = settings.read_bytes()

    loaded = load_settings(tmp_path, init_local_configs=True)
    assert loaded.hub.project_root == tmp_path
    assert loaded.storage.state_dir == tmp_path / "state"
    assert loaded.storage.sqlite_path == tmp_path / "state/db/aihub.sqlite3"
    assert loaded.storage.models_dir == tmp_path / "models/ollama"
    assert loaded.colab.cli_binary == tmp_path / "tools/bin/colab.exe"
    assert loaded.colab.sessions_config_path == tmp_path / "state/colab/sessions.json"
    assert settings.read_bytes() == original


def test_upgrade_handles_partial_settings_and_preserves_custom_paths(tmp_path):
    config = tmp_path / "config"
    config.mkdir()
    (config / "settings.toml").write_text(
        "[storage]\n"
        "state_dir = 'd:\\SmellsLikeTech-AIHub\\state'\n"
        "projects_dir = 'D:/SLT-Studio/projetos'\n"
        "models_dir = 'D:/SmellsLikeTech-AIHub/modelos-privados'\n"
        "logs_dir = 'D:/SmellsLikeTech-AIHub-extra/logs'\n",
        encoding="utf-8",
    )
    loaded = load_settings(tmp_path)
    assert loaded.storage.state_dir == tmp_path / "state"
    assert loaded.storage.sqlite_path == tmp_path / "state/db/aihub.sqlite3"
    assert loaded.storage.projects_dir == "D:/SLT-Studio/projetos"
    assert loaded.storage.models_dir == Path("D:/SmellsLikeTech-AIHub/modelos-privados")
    assert loaded.storage.logs_dir == Path("D:/SmellsLikeTech-AIHub-extra/logs")
