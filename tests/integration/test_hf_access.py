"""Acesso gated do Hugging Face: conferido no PC, sem GPU e sem expor o token."""
import json
import os

import httpx
import pytest

from aihub import hf_access
from aihub.settings import sanitize_text
from tests.integration.test_conversations import ROOT, studio  # noqa: F401
from tests.integration.test_media import mock_engine

TOKEN = "hf_" + "A1b2C3d4E5" * 4
GATED = "black-forest-labs/FLUX.1-dev"


def fake_hub(monkeypatch, *, whoami=200, auth=200, fail=False):
    calls = []

    def request(url, token):
        calls.append(url)
        if fail:
            raise httpx.ConnectError("offline")
        assert token == TOKEN
        return whoami if url.endswith("/whoami-v2") else auth

    monkeypatch.setattr(hf_access, "_request", request)
    return calls


def test_token_store_roundtrip_is_encrypted(tmp_path):
    from types import SimpleNamespace
    settings = SimpleNamespace(storage=SimpleNamespace(state_dir=tmp_path))
    assert hf_access.load_token(settings) is None
    hf_access.save_token(settings, TOKEN)
    raw = (tmp_path / "hf_token.dpapi").read_bytes()
    if os.name == "nt":
        assert TOKEN.encode() not in raw
    assert hf_access.load_token(settings) == TOKEN
    assert hf_access.delete_token(settings) and hf_access.load_token(settings) is None
    assert sanitize_text("erro " + TOKEN) == "erro [REDACTED_HF_TOKEN]"


@pytest.mark.parametrize("status, state", [(200, "ok"), (401, "invalid_token"), (403, "license_pending"),
                                           (404, "not_found"), (500, "network")])
def test_access_states(tmp_path, monkeypatch, status, state):
    from types import SimpleNamespace
    settings = SimpleNamespace(storage=SimpleNamespace(state_dir=tmp_path))
    fake_hub(monkeypatch, auth=status)
    assert hf_access.check_access(settings, GATED) == "no_auth"
    hf_access.save_token(settings, TOKEN)
    assert hf_access.check_access(settings, GATED) == state
    assert hf_access.check_access(settings, "../etc") == "not_found"


def test_endpoints_never_return_token(studio, monkeypatch):  # noqa: F811
    client, sup = studio
    calls = fake_hub(monkeypatch, auth=403)
    st = client.get("/api/hf/status", params={"model_id": GATED}).json()
    assert st["gated"] and st["state"] == "no_auth" and not st["token"]
    assert client.get("/api/hf/status", params={"model_id": "stabilityai/stable-diffusion-xl-base-1.0"}).json() == {"gated": False}
    assert client.post("/api/hf/token", json={"token": "hf_curto_demais"}).status_code in (400, 422)
    r = client.post("/api/hf/token", json={"token": TOKEN})
    assert r.status_code == 200 and TOKEN not in r.text
    st = client.get("/api/hf/status", params={"model_id": GATED}).json()
    assert st["state"] == "license_pending" and st["token"] and TOKEN not in json.dumps(st)
    assert any(c.endswith(f"/api/models/{GATED}/auth-check") for c in calls)
    assert TOKEN not in json.dumps(sup.storage.list_events(limit=50))
    opened = []
    monkeypatch.setattr(sup, "_open_browser", lambda url: opened.append(url) or True)
    assert client.post("/api/hf/open", params={"model_id": GATED, "target": "tokens"}).status_code == 200
    assert client.post("/api/hf/open", params={"model_id": GATED, "target": "x"}).status_code == 400
    assert client.post("/api/hf/open", params={"model_id": "nada"}).status_code == 404
    assert opened == [hf_access.TOKENS_PAGE]
    assert client.delete("/api/hf/token").json()["removed"]
    # Sem CSRF o token não é aceito.
    del client.headers["X-CSRF-Token"]
    assert client.post("/api/hf/token", json={"token": TOKEN}).status_code == 403


def test_invalid_token_is_not_saved(studio, monkeypatch):  # noqa: F811
    client, sup = studio
    fake_hub(monkeypatch, whoami=401)
    r = client.post("/api/hf/token", json={"token": TOKEN})
    assert r.status_code == 400 and r.json()["state"] == "invalid_token"
    assert not hf_access.has_token(sup.settings)
    fake_hub(monkeypatch, fail=True)
    assert client.post("/api/hf/token", json={"token": TOKEN}).json()["state"] == "network"


@pytest.mark.parametrize("auth", [None, 403])
def test_gated_session_blocked_before_allocation(studio, monkeypatch, auth):  # noqa: F811
    client, sup = studio
    sup.stop_active_sessions()
    created = []
    monkeypatch.setattr(sup.colab, "create_session", lambda **kw: created.append(kw) or (False, None, "x"))
    fake_hub(monkeypatch, auth=auth or 200)
    if auth:
        hf_access.save_token(sup.settings, TOKEN)
    res = sup.start_session(profile_name="economico", gpu="L4", model_id=GATED,
                            is_first_smoke=True, explicit_human_approval=True)
    assert not res["ok"] and "Nada foi alocado" in res["error"] and not created


def test_gated_token_only_in_prepare_job(studio, monkeypatch):  # noqa: F811
    client, sup = studio
    sup.media[GATED]["min_free_vram_gib"] = 14  # A máquina simulada é uma T4.
    fake_hub(monkeypatch)
    hf_access.save_token(sup.settings, TOKEN)
    jobs, _ = mock_engine(sup, monkeypatch)
    assert client.post(ROOT + "remote/switch-model", json={"model_id": GATED}).status_code == 200
    assert jobs[-1]["hf_token"] == TOKEN and "prompt" not in jobs[-1]
    tid = client.post(ROOT + "threads", json={"workspace": "", "private": False}).json()["id"]
    body = dict(thread_id=tid, workspace="", message="um farol", media={"model_id": GATED, "params": {}})
    assert client.post(ROOT + "chat-async", json=body).status_code == 202
    from tests.integration.test_media import wait_for_media
    wait_for_media(client, tid)
    assert "prompt" in jobs[-1] and "hf_token" not in jobs[-1]


def test_gated_switch_blocked_without_access(studio, monkeypatch):  # noqa: F811
    client, sup = studio
    jobs, _ = mock_engine(sup, monkeypatch)
    r = client.post(ROOT + "remote/switch-model", json={"model_id": GATED})
    assert r.status_code == 400 and "Hugging Face" in r.json()["error"] and not jobs
