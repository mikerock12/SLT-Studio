import threading
import time

import pytest
from fastapi.testclient import TestClient

from aihub.api import create_dashboard_app
from tests.integration.test_api_gateway_and_lifecycle import _make_isolated_supervisor
from tests.integration.test_studio_and_integrations import StudioMockColab


@pytest.fixture
def studio(tmp_path):
    settings, sup, _ = _make_isolated_supervisor(tmp_path)
    sup.colab = StudioMockColab(settings)
    sup.start_session(profile_name="economico", gpu="T4", model_id="qwen3.5:9b",
                      is_first_smoke=True, explicit_human_approval=True)
    app = create_dashboard_app(settings, sup, enable_background_monitor=False)
    with TestClient(app) as client:
        client.get("/")
        client.headers.update({"X-CSRF-Token": app.state.csrf_token, "X-Studio-View": "a"*32})
        yield client, sup


ROOT = "/api/studio/"


def test_parallel_switch_projects_and_cancel(studio, tmp_path):
    client, sup = studio
    go, started = threading.Event(), threading.Event()
    calls = []

    def slow(*args):
        calls.append(args[3])
        started.set()
        assert go.wait(6)
        return 200, {"choices":[{"message":{"content":"A pronto"}}]}

    sup.colab.relay_http_via_colab_exec = slow
    ids = []
    try:
        for name in ("A", "B"):
            path = tmp_path / name
            path.mkdir()
            tid = client.post(ROOT+"threads", json={"workspace":str(path)}).json()["id"]
            ids.append(tid)
            body = dict(thread_id=tid, workspace=str(path), message=name, generation={"temperature":0.4})
            assert client.post(ROOT+"chat-async", json=body).status_code == 202
            assert started.wait(3)
            assert client.post(ROOT+"chat-async", json=body).status_code == 400
            assert client.delete(ROOT+"threads/"+tid).status_code == 409
        a, b = ids
        detail = client.get(ROOT+"threads/"+a).json()
        assert detail["progress"]["active"] and detail["messages"][0]["content"] == "A"
        assert detail["thread"]["workspace_path"] == str(tmp_path/"A")
        assert client.post(ROOT+"chat-cancel?thread_id="+b).json()["cancelling"]
        for _ in range(40):
            if not client.get(ROOT+"chat-progress?thread_id="+b).json()["active"]:
                break
            time.sleep(.05)
        assert client.get(ROOT+"chat-progress?thread_id="+a).json()["active"]
    finally:
        go.set()
    for _ in range(60):
        if not client.get(ROOT+"chat-progress?thread_id="+a).json()["active"]:
            break
        time.sleep(.05)
    assert len(calls) == 1 and calls[0]["temperature"] == 0.4
    assert client.get(ROOT+"threads/"+a).json()["messages"][-1]["content"] == "A pronto"
    assert "interrompida" in client.get(ROOT+"threads/"+b).json()["messages"][-1]["content"]
    assert client.patch(ROOT+"threads/"+a, json={"workspace":str(tmp_path/"B")}).status_code == 200
    assert client.post(ROOT+"chat", json=dict(thread_id=a, message="x", workspace=str(tmp_path/"A"))).status_code == 400


def test_private_discard_or_save_and_branch(studio, tmp_path):
    client, sup = studio
    (tmp_path/"hello.py").write_text("pass")
    payload = dict(workspace=str(tmp_path), private=True)
    tid = client.post(ROOT+"threads", json=payload).json()["id"]
    msg = "NAO_GRAVAR_99298"
    res = client.post(ROOT+"chat", json=dict(thread_id=tid, workspace=str(tmp_path), message=msg))
    assert res.status_code == 200
    action = res.json()["messages"][-1]["actions"][0]["action_id"]
    assert client.post(ROOT+"actions/"+action+"/resolve", json={"approve":True}).status_code == 400
    assert client.get(ROOT+"threads/"+tid, headers={"X-Studio-View":"b"*32}).status_code == 404
    assert not client.get(ROOT+"threads", headers={"X-Studio-View":"b"*32}).json()["threads"]
    with sup.storage.connect() as db:
        for table in ("studio_threads","studio_messages","studio_pending_actions","jobs","studio_queue"):
            assert db.execute("SELECT COUNT(*) FROM "+table).fetchone()[0] == 0
    assert all(msg.encode() not in f.read_bytes() for f in sup.storage.db_path.parent.glob("*.sqlite3*"))
    branch = client.post(ROOT+"threads", json=dict(**payload,parent_id=tid)).json()["id"]
    msgs = client.get(ROOT+"threads/"+branch).json()["messages"]
    assert msgs[0]["content"] == msg and not msgs[-1]["actions"]
    saved = client.post(ROOT+"threads/"+tid+"/save").json()["id"]
    assert client.post(ROOT+"private/close").status_code == 200
    assert client.get(ROOT+"threads/"+branch).status_code == 404
    assert client.get(ROOT+"threads/"+tid).status_code == 404
    assert client.get(ROOT+"threads/"+saved).json()["messages"][-1]["actions"][0]["action_id"] == action
    assert client.delete(ROOT+"threads/"+saved).status_code == 200
    assert client.get(ROOT+"threads/"+saved).status_code == 404



def test_media_checks_gpu_before_start(studio):
    client, sup = studio
    model = "Wan-AI/Wan2.2-TI2V-5B"
    assert not sup.plan_session(model_id=model, gpu="T4")["model_compatible_estimate"]
    assert sup.plan_session(model_id=model, gpu="L4")["model_compatible_estimate"]
    r = client.post(ROOT+"remote/switch-model", json={"model_id":model})
    assert r.status_code == 400 and "VRAM" in r.json()["error"]


def test_restore_after_restart_does_not_replay_or_duplicate(studio, tmp_path, monkeypatch):
    from aihub.studio import StudioEngine
    client, sup = studio
    tid = client.post(ROOT+"threads", json={"workspace":str(tmp_path)}).json()["id"]
    calls = []

    async def interrupted(**kw):
        calls.append(kw["json_body"])
        kw["on_partial"]("def exemplo():")
        raise RuntimeError("Rede interrompida")

    monkeypatch.setattr(sup, "forward_inference_request", interrupted)
    first = client.post(ROOT+"chat", json=dict(thread_id=tid, workspace=str(tmp_path), message="Crie o exemplo"))
    assert first.status_code == 200
    progress = first.json()["progress"]
    assert progress["resumable"] and progress["partial_note"] == "def exemplo():"
    fresh = StudioEngine(sup.settings, sup)
    assert fresh.get_chat_progress(tid)["request_id"] == progress["request_id"]
    assert len(calls) == 1
    query = f"?thread_id={tid}&request_id={progress['request_id']}"

    async def continued(**kw):
        calls.append(kw["json_body"])
        return 200, {"choices": [{"message": {"content": "    return 1"}}]}, 1

    monkeypatch.setattr(sup, "forward_inference_request", continued)
    assert client.post(ROOT+"chat-resume"+query).status_code == 200
    for _ in range(100):
        detail = client.get(ROOT+"threads/"+tid).json()
        if not detail["progress"]["active"]:
            break
        time.sleep(.05)
    assert len(calls) == 2
    assert calls[1]["messages"][-2]["content"] == "def exemplo():"
    assert detail["progress"]["percent"] == 100 and detail["progress"]["attempts"] == 2
    assert len([m for m in detail["messages"] if m["role"] == "user"]) == 1
    assert client.post(ROOT+"chat-resume"+query).status_code == 409
    with sup.storage.connect() as db:
        assert not db.execute("SELECT * FROM studio_queue").fetchall()


def test_media_resume_preserves_reference_and_seed(studio, monkeypatch):
    import asyncio
    from aihub import media
    from aihub.studio import StudioEngine
    _, sup = studio
    eng = StudioEngine(sup.settings, sup)
    tid = eng.create_thread("")["id"]
    sess, snap = sup.preflight_inference_guard()
    item = next(m for m in sup.media.values() if m.get("reference") and not m.get("adult"))
    snap.allowed_model = item["id"]
    monkeypatch.setattr(sup, "preflight_inference_guard", lambda: (sess, snap))
    seen = []

    def generate(sup, snap, prompt, params, progress, reference):
        seen.append((prompt, params.copy(), reference))
        if len(seen) == 1:
            progress.update(percent=34, detail="Passo salvo")
            raise RuntimeError("Sessão perdida")
        return b"teste"

    monkeypatch.setattr(media, "generate", generate)
    req = dict(model_id=item["id"], params={"seed": 12345}, reference="iVBORw0KGgo=")
    with pytest.raises(RuntimeError):
        asyncio.run(eng.send_chat_turn(thread_id=tid, workspace_path="", user_message="Paisagem", media_request=req))
    restored = StudioEngine(sup.settings, sup)
    p = restored.get_chat_progress(tid)
    assert p["percent"] == 34 and p["resumable"]
    asyncio.run(restored.resume_chat(tid, p["request_id"]))
    for _ in range(100):
        if not restored.get_chat_progress(tid)["active"]:
            break
        time.sleep(.05)
    assert len(seen) == 2 and seen[0] == seen[1] and seen[1][1]["seed"] == 12345
    assert not restored.get_chat_progress(tid)["resumable"]
