"""Testes unitários de segurança: loopback, sanitização, path traversal, backups, ssh_proxy_guard e agentes."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from aihub.agents.registry import AgentRegistry, validate_workspace_path
from aihub.backends.ssh_proxy_guard import main as proxy_guard_main
from aihub.settings import (
    AppSettings,
    HubSection,
    ModelEntry,
    backup_file_if_exists,
    load_settings,
    sanitize_text,
)


def test_loopback_binding_strictly_enforced() -> None:
    assert HubSection(bind_host="127.0.0.1").bind_host == "127.0.0.1"
    with pytest.raises(ValueError, match="127.0.0.1"):
        HubSection(bind_host="0.0.0.0")
    with pytest.raises(ValueError, match="127.0.0.1"):
        HubSection(bind_host="10.1.2.3")


def test_cloud_model_tags_strictly_forbidden() -> None:
    with pytest.raises(ValueError, match=":cloud"):
        ModelEntry(
            id="gpt-oss:20b-cloud",
            family="GPT-OSS",
            official_source="https://ollama.com/library/gpt-oss",
            tag="20b-cloud",
            license="Apache-2.0",
            download_size_gb=0.1,
            quantization="cloud",
            announced_max_context=128000,
            initial_safe_context=8192,
            min_free_vram_gib=0.0,
            recommended_vram_gib=0.0,
        )


def test_secret_email_and_user_path_sanitization() -> None:
    dirty = (
        "Email: fulano.silva@example.com | Authorization: Bearer ya29.a0AfH6SMBxSecretToken12345 "
        "| Path: C:\\Users\\Fulano\\Documents\\secret.txt | colab-runtime-proxy-token=xyz987token&foo=1"
    )
    clean = sanitize_text(dirty)
    assert "fulano.silva@example.com" not in clean
    assert "f***@***" in clean
    assert "ya29." not in clean
    assert "xyz987token" not in clean
    assert "C:\\Users\\Fulano" not in clean
    assert "%USERPROFILE%" in clean


def test_workspace_validation_blocks_system_state_and_protected_repos(tmp_path: Path) -> None:
    settings = load_settings()
    settings.storage.state_dir = tmp_path / "state"
    settings.storage.state_dir.mkdir(parents=True, exist_ok=True)

    # 1. Bloqueia state interno do Hub
    with pytest.raises(ValueError, match="state"):
        validate_workspace_path(settings.storage.state_dir, settings=settings)

    # 2. Bloqueia raiz de disco e diretórios Windows
    with pytest.raises(ValueError):
        validate_workspace_path(Path("C:/Windows/System32"), settings=settings)
    with pytest.raises(ValueError):
        validate_workspace_path(Path("D:/"), settings=settings)

    # 3. Bloqueia repositórios reais protegidos sem flag explícita
    protected_dir = tmp_path / "SLT Disk Manager"
    protected_dir.mkdir()
    with pytest.raises(ValueError, match="repositórios protegidos"):
        validate_workspace_path(protected_dir, settings=settings, allow_protected=False)

    # Com autorização explícita, permite
    allowed = validate_workspace_path(protected_dir, settings=settings, allow_protected=True)
    assert allowed == protected_dir.resolve()


def test_windows_path_with_spaces_and_config_backup(tmp_path: Path) -> None:
    cfg = tmp_path / "pasta com espacos" / "config.toml"
    cfg.parent.mkdir(parents=True)
    cfg.write_text("v = 1\n", encoding="utf-8")
    bak = backup_file_if_exists(cfg)
    assert bak is not None and bak.exists()
    assert bak.read_text(encoding="utf-8") == "v = 1\n"


def test_agent_launch_forbids_dangerous_bypass_and_creates_isolated_profile(tmp_path: Path) -> None:
    settings = load_settings()
    settings.storage.state_dir = tmp_path / "isolated_state"
    settings.storage.state_dir.mkdir(parents=True, exist_ok=True)
    for ag in settings.agents.values():
        ag.profile_dir = tmp_path / "agents" / ag.display_name.lower().replace(" ", "_")
    fake_codex = tmp_path / "codex.exe"
    fake_codex.write_text("stub", encoding="utf-8")
    settings.agents["codex"].binary_candidates = [str(fake_codex)]

    ws = tmp_path / "fixture_ws"
    ws.mkdir()

    reg = AgentRegistry(settings)
    with pytest.raises(ValueError, match="proibida"):
        reg.build_launch_command(
            "codex",
            workspace=ws,
            model_id="qwen3.5:9b",
            context_length=8192,
            max_output_tokens=2048,
            gateway_token="tok_123456789012345678901234",
            extra_args=["--dangerously-bypass-approvals-and-sandbox"],
        )

    argv, env, safe_ws = reg.build_launch_command(
        "codex",
        workspace=ws,
        model_id="qwen3.5:9b",
        context_length=8192,
        max_output_tokens=2048,
        gateway_token="tok_123456789012345678901234",
    )
    assert safe_ws == ws.resolve()
    assert env["CODEX_HOME"] == str(settings.agents["codex"].profile_dir)
    assert "GOOGLE_APPLICATION_CREDENTIALS" not in env
    written_toml = (settings.agents["codex"].profile_dir / "config.toml").read_text(encoding="utf-8")
    assert "127.0.0.1" in written_toml
    assert 'wire_api = "responses"' in written_toml


def test_ssh_proxy_guard_blocks_implicit_vm_creation(tmp_path: Path) -> None:
    lease_file = tmp_path / "slt-aihub-test.lease.json"
    sessions_cfg = tmp_path / "sessions.json"

    # Sem lease -> exit code 2 (nunca chama colab.exe)
    rc_no_lease = proxy_guard_main(
        [
            "--colab-bin",
            str(tmp_path / "nonexistent_colab.exe"),
            "--config",
            str(sessions_cfg),
            "--lease-file",
            str(lease_file),
            "--session",
            "slt-aihub-test",
            "--identity",
            str(tmp_path / "id_ed25519"),
        ]
    )
    assert rc_no_lease == 2

    # Lease encerrado -> exit code 2
    lease_file.write_text(json.dumps({"status": "stopped"}), encoding="utf-8")
    sessions_cfg.write_text(json.dumps({"sessions": {"slt-aihub-test": {}}}), encoding="utf-8")
    rc_stopped = proxy_guard_main(
        [
            "--colab-bin",
            str(tmp_path / "nonexistent_colab.exe"),
            "--config",
            str(sessions_cfg),
            "--lease-file",
            str(lease_file),
            "--session",
            "slt-aihub-test",
            "--identity",
            str(tmp_path / "id_ed25519"),
        ]
    )
    assert rc_stopped == 2
