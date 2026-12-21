"""ai-memory (instalação conferida por SHA-256, invólucro `ai-memory run`) e agentes pagos oficiais."""

from __future__ import annotations

import hashlib
import io
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from aihub import ai_memory, preferences
from aihub.agents.registry import AgentRegistry
from aihub.settings import load_settings


def _zip(entries):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


class FakeHttp:
    def __init__(self, payload, digest):
        self.payload, self.digest = payload, digest

    def get(self, url, **kw):
        if url.endswith(".sha256"):
            return SimpleNamespace(status_code=200, text=f"{self.digest}  ai-memory-windows-x86_64.zip\n")
        return SimpleNamespace(status_code=200, content=self.payload)


def test_install_checks_sha256_and_paths(tmp_path):
    good = _zip({"ai-memory.exe": b"MZ", "hooks/x.ps1": b"#"})
    res = ai_memory.install_release(FakeHttp(good, hashlib.sha256(good).hexdigest()), dest=tmp_path / "am")
    assert (tmp_path / "am" / "ai-memory.exe").is_file() and res["ok"]
    with pytest.raises(RuntimeError, match="Já existe"):
        ai_memory.install_release(FakeHttp(good, hashlib.sha256(good).hexdigest()), dest=tmp_path / "am")
    with pytest.raises(RuntimeError, match="SHA-256"):
        ai_memory.install_release(FakeHttp(good, "0" * 64), dest=tmp_path / "b")
    evil = _zip({"../fora.exe": b"x"})
    with pytest.raises(RuntimeError, match="inseguro"):
        ai_memory.install_release(FakeHttp(evil, hashlib.sha256(evil).hexdigest()), dest=tmp_path / "c")
    assert not (tmp_path / "b").exists() and not (tmp_path / "fora.exe").exists()


def test_run_wrapper_only_when_enabled(tmp_path, monkeypatch):
    s = SimpleNamespace(storage=SimpleNamespace(state_dir=tmp_path))
    monkeypatch.setattr(ai_memory, "find_binary", lambda: "C:/x/ai-memory.exe")
    assert ai_memory.run_wrapper(s, "claude") is None
    ai_memory.set_enabled(s, True)
    assert ai_memory.run_wrapper(s, "claude") == ["C:/x/ai-memory.exe", "run", "claude"]
    assert ai_memory.run_wrapper(s, "aider") is None  # sem suporte de `run`


@pytest.mark.parametrize("key", ["codex", "opencode"])
def test_memory_wrapper_preserves_local_profile(key, tmp_path, monkeypatch):
    settings = load_settings()
    settings.agents[key].profile_dir = tmp_path / key
    reg = AgentRegistry(settings)
    monkeypatch.setattr(reg, "_resolve_binary", lambda entry: "agent.exe")
    ws = Path(__file__).resolve().parents[1] / "fixtures" / "sample_workspace"
    argv, env, _ = reg.build_launch_command(
        key, workspace=ws, model_id="qwen3.5:9b", context_length=4096,
        max_output_tokens=512, gateway_token="teste", memory_wrap=["am.exe", "run", key])
    assert argv[:5] == ["am.exe", "run", "--executable", "agent.exe", key]
    assert env["AI_MEMORY_RUN_AUTOWIRE"] == "false"
    assert env["CODEX_HOME" if key == "codex" else "XDG_CONFIG_HOME"] == str(tmp_path / key)


def test_own_login_agents_never_receive_gateway_token(tmp_path, monkeypatch):
    settings = load_settings()
    settings.storage.agents_state_dir = tmp_path / "agents"
    for key in ("claude", "gemini", "kimi", "grok", "antigravity"):
        assert settings.agents[key].protocol == "own_login"
    reg = AgentRegistry(settings)
    monkeypatch.setattr(reg, "_resolve_binary", lambda entry: "/usr/bin/claude")
    ws = Path(__file__).resolve().parents[1] / "fixtures" / "sample_workspace"
    argv, env, _ = reg.build_launch_command("claude", workspace=ws, model_id="x", context_length=1,
                                            max_output_tokens=1, gateway_token="segredo-do-gateway")
    assert argv == ["/usr/bin/claude"]
    assert "segredo-do-gateway" not in str(env)
    argv, _, _ = reg.build_launch_command("claude", workspace=ws, model_id="x", context_length=1,
                                          max_output_tokens=1, gateway_token="t",
                                          memory_wrap=["am.exe", "run", "claude"])
    assert argv == ["am.exe", "run", "claude"]
    assert not any("C:/Users/" in c for a in settings.agents.values() for c in a.binary_candidates)
