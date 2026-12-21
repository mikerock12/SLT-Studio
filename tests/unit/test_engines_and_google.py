"""Motores alternativos (PC, servidor próprio, API) e login Google do Studio sem dados sensíveis."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from aihub import engines, google_identity, preferences


def _settings(tmp_path):
    return SimpleNamespace(storage=SimpleNamespace(state_dir=tmp_path), root_dir=tmp_path)


def test_colab_is_default_and_api_needs_saved_key(tmp_path):
    s = _settings(tmp_path)
    assert engines.load_engine(s)["target"] == "colab"
    with pytest.raises(ValueError, match="chave"):
        engines.save_engine(s, "api", model="MiniMax-M2", provider="minimax")
    engines.save_api_key(s, "minimax", "chave-minimax-teste-123456")
    engine = engines.save_engine(s, "api", model="MiniMax-M2", provider="minimax")
    assert engine["provider"] == "minimax"
    base, headers = engines.api_request_parts(s, "minimax")
    assert base.startswith("https://api.minimax.io/") and headers["Authorization"].endswith("123456")
    raw = (tmp_path / "preferences.json").read_text(encoding="utf-8")
    assert "chave-minimax" not in raw
    engines.delete_api_key(s, "minimax")
    assert engines.load_engine(s)["target"] == "colab"


def test_engine_rejects_cloud_tags_and_bad_ssh(tmp_path):
    s = _settings(tmp_path)
    with pytest.raises(ValueError):
        engines.save_engine(s, "local", model="gpt-oss:120b-cloud")
    with pytest.raises(ValueError):
        engines.save_engine(s, "ssh", model="qwen3.5:9b", ssh_host="bad host;rm", ssh_user="root")
    e = engines.save_engine(s, "ssh", model="qwen3.5:9b", ssh_host="gpu.exemplo.net", ssh_user="ubuntu", ssh_port=2222)
    cmd = engines.SSHTunnel().command(e["ssh"])
    assert "StrictHostKeyChecking=yes" in cmd and "127.0.0.1:11437:127.0.0.1:11434" in cmd
    assert cmd[-1] == "ubuntu@gpu.exemplo.net" and "2222" in cmd


def test_local_fit_marks_cpu_only_for_small_models():
    m = lambda i, v, d: SimpleNamespace(id=i, min_free_vram_gib=v, download_size_gb=d)
    fit = {x["id"]: x["mode"] for x in engines.local_fit([m("p", 6, 4), m("g", 40, 30)], [])}
    assert fit == {"p": "cpu_lento", "g": "nao_cabe"}
    fit = {x["id"]: x["mode"] for x in engines.local_fit([m("g", 20, 14)], [{"vram_free_gib": 23.5}])}
    assert fit == {"g": "gpu"}


def test_google_login_not_configured_without_client(tmp_path, monkeypatch):
    monkeypatch.delenv("AIHUB_GOOGLE_CLIENT_ID", raising=False)
    gi = google_identity.GoogleIdentity(_settings(tmp_path))
    assert gi.configured() is False
    with pytest.raises(RuntimeError, match="não está configurado"):
        gi.start_login()
    assert "birthday" not in " ".join(google_identity.BASE_SCOPES)


@pytest.mark.parametrize("extra_scope", ["", " perfil_adicional", "sem_drive"])
def test_desktop_login_pkce_and_scope_check(tmp_path, monkeypatch, extra_scope):
    import base64
    import hashlib
    from urllib.parse import parse_qs, urlsplit

    import httpx

    monkeypatch.setenv("AIHUB_GOOGLE_CLIENT_ID", "teste.apps.googleusercontent.com")
    monkeypatch.setenv("AIHUB_GOOGLE_CLIENT_SECRET", "ficticio")
    opened, saved = [], []

    def respond(request):
        if str(request.url) == google_identity.USERINFO_URI:
            return httpx.Response(200, json={"email": "teste@example.org"})
        assert str(request.url) == google_identity.TOKEN_URI
        fields = parse_qs(request.content.decode())
        digest = hashlib.sha256(fields["code_verifier"][0].encode()).digest()
        assert base64.urlsafe_b64encode(digest).decode().rstrip("=") == query["code_challenge"][0]
        assert fields["redirect_uri"] == query["redirect_uri"]
        assert fields["code"] == ["simulado"]
        return httpx.Response(200, json={"access_token": "teste", "refresh_token": "teste",
            "scope": "openid https://www.googleapis.com/auth/userinfo.email " +
                     ("" if extra_scope == "sem_drive" else google_identity.SCOPE_SYNC + extra_scope)})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        gi = google_identity.GoogleIdentity(_settings(tmp_path), http=client,
                                            open_browser=lambda url: opened.append(url) or True)
        monkeypatch.setattr(gi, "_store", saved.append)
        gi.start_login()
        query = parse_qs(urlsplit(opened[0]).query)
        assert query["code_challenge_method"] == ["S256"]
        assert set(query["scope"][0].split()) == set(google_identity.BASE_SCOPES)
        callback = query["redirect_uri"][0]
        assert urlsplit(callback).hostname == "127.0.0.1"
        assert httpx.get(callback, params={"state": "errado", "code": "ignorar"}, trust_env=False).status_code == 400
        assert gi.poll_login() == {"state": "pending"}
        response = httpx.get(callback, params={"state": query["state"][0], "code": "simulado"}, trust_env=False)
        assert response.status_code == 200
        assert "history.replaceState" in response.text and "simulado" not in response.text
        assert "frame-ancestors 'none'" in response.headers["Content-Security-Policy"]
        if extra_scope:
            with pytest.raises(RuntimeError, match="Google Drive" if extra_scope == "sem_drive" else "permissões"):
                gi.poll_login()
            assert not saved
        else:
            assert gi.poll_login()["state"] == "signed_in"
            assert len(saved) == 1
        with pytest.raises(RuntimeError, match="Nenhum login"):
            gi.poll_login()
