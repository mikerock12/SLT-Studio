"""Sobre e atualização pelo portal de apps."""
import hashlib
from types import SimpleNamespace

import pytest

from aihub import updates

DATA = b"MZ" + b"0" * 1000
NAME = "SmellsLikeTech-AIHub-Setup-9.9.9.exe"
URL = "https://github.com/mikerock12/SLT-Studio/releases/download/v9.9.9/" + NAME


def _release(**over):
    doc = {"version": "v9.9.9", "name": NAME, "size": len(DATA), "url": URL,
           "sha256": hashlib.sha256(DATA).hexdigest(), "notes": "Novidades"}
    doc.update(over)
    return doc


class FakeHttp:
    def __init__(self, release, body=DATA):
        self.release, self.body = release, body

    def get(self, url, **kw):
        assert url == updates.PORTAL + "/api/releases/slt-studio-windows"
        import json
        raw = json.dumps(self.release).encode()
        return SimpleNamespace(status_code=200, content=raw, json=lambda: self.release)

    def stream(self, method, url, **kw):
        body = self.body

        class Ctx:
            status_code = 200

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def iter_bytes(self):
                yield body[:500]
                yield body[500:]
        return Ctx()


def _settings(tmp_path, installed=True):
    root = tmp_path / "app"
    root.mkdir()
    if installed:
        (root / "unins000.exe").write_bytes(b"")
    return SimpleNamespace(root_dir=root, storage=SimpleNamespace(state_dir=tmp_path / "state"))


def test_versions():
    assert updates.is_newer("v1.4.1", "1.4.0") and updates.is_newer("1.5", "1.4.9")
    assert not updates.is_newer("1.4.0", "1.4.0") and not updates.is_newer("v1.3.9", "1.4")
    with pytest.raises(ValueError):
        updates.parse_version("1.4.0-beta")


@pytest.mark.parametrize("bad", [
    {"url": "https://evil.example/" + NAME},
    {"url": "https://github.com/outro/repo/releases/download/v9/" + NAME},
    {"name": "malware.exe", "url": URL.replace(NAME, "malware.exe")},
    {"sha256": "abc"},
    {"size": 0},
    {"version": "latest"},
])
def test_release_from_portal_is_validated(bad):
    with pytest.raises(ValueError):
        updates.validate_release(_release(**bad))


def test_download_checks_sha_and_install_relaunches(tmp_path):
    launched, exited = [], []
    up = updates.Updater(_settings(tmp_path), http=FakeHttp(_release()), popen=lambda args, **kw: launched.append(args),
                         exit_app=lambda: exited.append(True))
    assert up.check()["available"] is True
    up.download()
    assert up.state["phase"] == "ready"
    up.install()
    args = launched[0]
    assert args[0].endswith(NAME) and "/SILENT" in args and "/RESTARTAPP=1" in args
    assert any(a.startswith("/DIR=") for a in args)


def test_tampered_download_is_rejected(tmp_path):
    up = updates.Updater(_settings(tmp_path), http=FakeHttp(_release(), body=b"X" * len(DATA)))
    up.check()
    with pytest.raises(ValueError, match="SHA-256"):
        up.download()
    assert up.state["phase"] == "error"
    assert not list((tmp_path / "state" / "updates").glob("*.exe"))


def test_checkout_and_busy_machine_do_not_install(tmp_path):
    up = updates.Updater(_settings(tmp_path, installed=False), http=FakeHttp(_release()))
    up.check()
    with pytest.raises(ValueError, match="git pull"):
        up.download()
    up2 = updates.Updater(_settings(tmp_path / "b" if (tmp_path / "b").mkdir() is None else tmp_path),
                          http=FakeHttp(_release()), has_active_sessions=lambda: True, popen=lambda *a, **k: None)
    up2.check()
    up2.download()
    with pytest.raises(ValueError, match="Desconecte"):
        up2.install()
