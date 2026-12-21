import hashlib
import io
import tempfile
from types import SimpleNamespace

import pytest

from colab import install_engine as engine


@pytest.mark.parametrize("package", [b"oficial", b"alterar", b"curto", b"excedente"])
def test_install_verifies_before_extracting(package, tmp_path, monkeypatch):
    calls = []
    directory = tempfile.TemporaryDirectory
    monkeypatch.setattr(engine.sys, "platform", "linux")
    monkeypatch.setattr(engine.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(engine.shutil, "which", lambda name: name)
    monkeypatch.setattr(engine.shutil, "disk_usage", lambda path: SimpleNamespace(free=12 * 1024**3))
    monkeypatch.setattr(engine.tempfile, "TemporaryDirectory", lambda dir: directory(dir=tmp_path))
    monkeypatch.setattr(engine.urllib.request, "urlopen", lambda *a, **kw: io.BytesIO(package))
    monkeypatch.setattr(engine.subprocess, "run", lambda args, **kw: calls.append(args[0]))
    monkeypatch.setattr(engine, "OLLAMA_BYTES", 7)
    monkeypatch.setattr(engine, "OLLAMA_SHA256", hashlib.sha256(b"oficial").hexdigest())
    if package == b"oficial":
        engine.install_verified_ollama()
        assert calls == ["tar"]
    else:
        with pytest.raises(RuntimeError):
            engine.install_verified_ollama()
        assert not calls
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("target,valid", [("fixture", True), ("outra", False)])
def test_tool_verification_checks_arguments(target, valid, monkeypatch, capsys):
    monkeypatch.setattr(engine.shutil, "disk_usage", lambda path: SimpleNamespace(free=12 * 1024**3))
    monkeypatch.setattr(engine, "stream_ollama_pull", lambda *args: 1)
    fn = {"name": "ping_workspace", "arguments": engine.json.dumps({"target": target})}
    msg = {"tool_calls": [{"function": fn}]}
    responses = iter([(200, {"models": []}), (200, {"choices": [{"message": msg}]})])
    monkeypatch.setattr(engine, "_http_json", lambda *a, **kw: next(responses))
    assert engine.pull_and_verify_model("modelo", 4096)["tool_calling_verified"] is valid
    assert ("ferramenta validada" in capsys.readouterr().out) is valid
