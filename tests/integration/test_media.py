import base64
import hashlib
import json
import re
import subprocess
import time
from pathlib import Path

import pytest

from aihub.media import parameters
from aihub.settings import load_settings
from colab.media_engine import options
from tests.integration.test_conversations import ROOT, studio


def mock_engine(sup, monkeypatch, ext="png", fail=False):
    data = b"\x89PNG\r\n\x1a\nexample" if ext == "png" else b"\0\0\0 ftypmp42example"
    jobs = []

    def execute(name, code, **kwargs):
        if "_studio_run(" not in code:
            return True, "", ""
        assert "um jardim" not in code
        payload = re.search(r"decode\('([^']+)'\)", code)[1]
        job = json.loads(base64.b64decode(payload))
        compile(job["source"], "<worker>", "exec")
        jobs.append(job)
        if fail:
            result = {"error":"disk"}
        else:
            result = {"sha256":hashlib.sha256(data).hexdigest()} if "prompt" in job else {"ready":True}
        return True, "STUDIO_MEDIA:" + json.dumps(result), ""

    def download(args, **kwargs):
        assert args[:2] == ["download","-s"]
        assert args[3] == "content/" + jobs[-1]["filename"]
        Path(args[4]).write_bytes(data)
        return subprocess.CompletedProcess(args,0)

    monkeypatch.setattr(sup.colab,"exec_inline_python",execute)
    monkeypatch.setattr(sup.colab,"run_cli",download)
    return jobs,data


@pytest.mark.parametrize("model,ext", [
    ("stabilityai/stable-diffusion-xl-base-1.0","png"),
    ("zai-org/CogVideoX-2b","mp4"),
])
def test_download_generate_view_and_save_private(studio, tmp_path, monkeypatch, model, ext):
    client,sup = studio
    jobs,data = mock_engine(sup,monkeypatch,ext)
    path = str(tmp_path)
    assert client.get("/static/catalog.js").status_code == 200
    assert "workflow-input" not in client.get("/").text
    switch = client.post(ROOT+"remote/switch-model",json={"model_id":model})
    assert switch.status_code == 200, switch.text
    assert jobs[0]["model"]["id"] == model and "prompt" not in jobs[0]
    tid = client.post(ROOT+"threads",json={"workspace":path,"private":True}).json()["id"]
    body = dict(thread_id=tid,workspace=path,message="um jardim")
    assert client.post(ROOT+"chat",json=body).status_code == 400
    body["media"] = {"model_id":model,"params":{"steps":4}}
    r = client.post(ROOT+"chat",json=body)
    assert r.status_code == 200, r.text
    assert jobs[1]["prompt"] == "um jardim" and jobs[1]["params"]["steps"] == 4
    assert jobs[1]["params"]["width"] > 0 and jobs[1]["filename"].endswith("."+ext)
    message = r.json()["messages"][-1]
    assert message["metrics"]["media"] == ext
    url = ROOT+f"threads/{tid}/media/{message['id']}"
    assert client.get(url,headers={"X-Studio-View":"b"*32}).status_code == 404
    assert client.get(url,headers={"X-CSRF-Token":"invalid"}).status_code == 403
    assert client.get(url).content == data
    with sup.storage.connect() as db:
        assert db.execute("SELECT count(*) FROM studio_messages WHERE artifact IS NOT NULL").fetchone()[0] == 0
    new_id = client.post(ROOT+f"threads/{tid}/save").json()["id"]
    assert client.get(url).status_code == 404
    saved = client.get(ROOT+"threads/"+new_id).json()["messages"][-1]
    assert client.get(ROOT+f"threads/{new_id}/media/{saved['id']}").content == data
    assert client.post(ROOT+"remote/switch-model",json={"model_id":"qwen3.5:9b"}).status_code == 200
    assert sup.storage.get_active_managed_sessions()[0]["engine"] == "ollama"


def test_download_failure_keeps_old_model(studio,monkeypatch):
    client,sup = studio
    mock_engine(sup,monkeypatch,fail=True)
    r=client.post(ROOT+"remote/switch-model",json={"model_id":"zai-org/CogVideoX-2b"})
    assert r.status_code==400 and "disco" in r.json()["error"]
    assert sup.storage.get_active_managed_sessions()[0]["model_id"]=="qwen3.5:9b"


def test_fresh_media_session(studio,monkeypatch):
    client,sup = studio
    sup.stop_active_sessions()
    jobs,_ = mock_engine(sup,monkeypatch)
    res = sup.start_session(profile_name="economico",gpu="T4",model_id="Tongyi-MAI/Z-Image-Turbo",
                            is_first_smoke=True,explicit_human_approval=True)
    assert res["ok"], res
    assert jobs[0]["model"]["pipeline"]=="ZImagePipeline"
    session = sup.storage.get_active_managed_sessions()[0]
    assert session["transport"]=="colab_exec" and session["engine"]=="diffusers"


def test_defaults_and_validation():
    for model in json.loads((load_settings().root_dir / "config/media.json").read_text(encoding="utf8")):
        p = parameters(model,{})
        kwargs = options(model["pipeline"],p)
        assert kwargs["num_inference_steps"] == p["steps"]
        assert ("num_frames" in kwargs) == (model["category"]=="Vídeo")
        for invalid in [{"script":"anything"},{"width":257},{"steps":0},{"seed":-1},{"height":65536}]:
            with pytest.raises(ValueError):
                parameters(model,invalid)


def test_media_503_preserves_requested_model(studio, monkeypatch):
    _, sup = studio
    sup.stop_active_sessions()
    monkeypatch.setattr(sup.colab, "create_session", lambda **kw: (False, None, "HTTP 503"))
    m = "Tongyi-MAI/Z-Image-Turbo"
    result = sup.start_session(profile_name="equilibrado", gpu="L4", model_id=m,
                               is_first_smoke=True, explicit_human_approval=True)
    assert not result["ok"] and "503" in result["error"]
    assert [(a["gpu"], a["model_id"]) for a in result["suggested_alternatives"]] == [("T4", m)]


def test_failed_media_setup_does_not_claim_unconfirmed_stop(studio, monkeypatch):
    _, sup = studio
    previous = sup.storage.get_active_managed_sessions()[0]["session_name"]
    sup.stop_active_sessions()
    mock_engine(sup, monkeypatch, fail=True)
    monkeypatch.setattr(sup.colab, "stop_managed_session", lambda *args, **kw: (False, "unknown"))
    result = sup.start_session(profile_name="equilibrado", gpu="L4", model_id="Tongyi-MAI/Z-Image-Turbo",
                               is_first_smoke=True, explicit_human_approval=True)
    session = sup.storage.get_session(result["session_name"])
    assert result["session_name"] != previous
    assert sup.storage.get_session(previous)["status"] == "stopped"
    assert "ESTADO DESCONHECIDO" in result["error"]
    assert session["status"] == "unknown" and session["stopped_at_utc"] is None


@pytest.mark.parametrize("recover", [True, False])
def test_slow_colab_kernel_retries_probe_only(studio, monkeypatch, recover):
    _, sup = studio
    sup.stop_active_sessions()
    jobs, _ = mock_engine(sup, monkeypatch)
    original = sup.colab.exec_script
    probes = []

    def slow(name, path, **kwargs):
        assert path.name == "probe.py"
        probes.append(name)
        if len(probes) == 1 or not recover:
            raise subprocess.TimeoutExpired(["colab", "exec", "sensitive"], 30)
        return original(name, path, **kwargs)

    monkeypatch.setattr(sup.colab, "exec_script", slow)
    result = sup.start_session(profile_name="equilibrado", gpu="L4", model_id="Tongyi-MAI/Z-Image-Turbo",
                               is_first_smoke=True, explicit_human_approval=True)
    assert probes == [result["session_name"]] * 2
    assert result["ok"] == recover
    assert len(jobs) == int(recover)
    if not recover:
        assert "kernel" in result["error"] and "sensitive" not in result["error"]
        assert not sup.colab.remote_sessions


Z_IMAGE = "Tongyi-MAI/Z-Image-Turbo"
PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="


def wait_for_media(client, tid):
    for _ in range(100):
        progress = client.get(ROOT + "chat-progress?thread_id=" + tid).json()
        if not progress["active"]:
            return client.get(ROOT + "threads/" + tid).json()
        time.sleep(.03)
    pytest.fail("A geração não terminou.")


@pytest.mark.parametrize("private", [True, False])
def test_async_z_image_no_project_and_reference(studio, monkeypatch, private):
    client, sup = studio
    jobs, data = mock_engine(sup, monkeypatch)
    assert client.post(ROOT+"remote/switch-model", json={"model_id": Z_IMAGE}).status_code == 200
    tid = client.post(ROOT+"threads", json={"workspace":"", "private":private}).json()["id"]
    body = dict(thread_id=tid, workspace="", message="um jardim",
                media={"model_id":Z_IMAGE,"params":{}, "reference":PNG, "reference_mode":"reinterpret"})
    assert client.post(ROOT+"chat-async", json=body).status_code == 202
    detail = wait_for_media(client, tid)
    msg = detail["messages"][-1]
    assert msg["metrics"]["media"] == "png" and msg["metrics"]["params"]["strength"] == .85
    assert msg["metrics"]["params"]["reference_mode"] == "reinterpret"
    assert jobs[-1]["reference"] == PNG and jobs[-1]["strength"] == .85
    assert jobs[-1]["reference_mode"] == "reinterpret"
    assert PNG not in json.dumps(detail)
    assert client.get(ROOT+f"threads/{tid}/media/{msg['id']}").content == data
    body["media"]["reference_mode"] = "intenso"
    assert client.post(ROOT+"chat-async", json=body).status_code == 422
    body["media"]["reference_mode"] = "preserve"
    body["media"]["reference"] = "invalid"
    assert client.post(ROOT+"chat-async", json=body).status_code == 400
    assert len(jobs) == 2


@pytest.mark.parametrize("cancel", [True, False])
def test_async_media_failure_visible_after_switch(studio, monkeypatch, cancel):
    client, sup = studio
    mock_engine(sup, monkeypatch)
    assert client.post(ROOT+"remote/switch-model", json={"model_id":Z_IMAGE}).status_code == 200
    tid = client.post(ROOT+"threads", json={"workspace":""}).json()["id"]
    body = dict(thread_id=tid, workspace="", message="um jardim", media={"model_id":Z_IMAGE})
    mock_engine(sup, monkeypatch, fail=True)
    if cancel:
        sup._inference_lock.acquire()
    try:
        assert client.post(ROOT+"chat-async", json=body).status_code == 202
        client.post(ROOT+"threads", json={"workspace":""})
        if cancel:
            client.post(ROOT+"chat-cancel?thread_id="+tid)
        detail = wait_for_media(client, tid)
        msg = detail["messages"][-1]
        assert msg["role"] == "assistant" and msg["metrics"]["media_error"]
        assert ("cancelada" if cancel else "disco") in msg["content"]
        assert not detail["progress"]["active"]
    finally:
        if cancel:
            sup._inference_lock.release()


def test_download_from_jupyter_root_and_integrity(studio, monkeypatch):
    from aihub.media import receive

    _, sup = studio
    data = base64.b64decode(PNG)
    paths = []

    def download(args, **kwargs):
        paths.append(args[3])
        if not args[3].startswith("content/"):
            Path(args[4]).write_bytes(data)
            return subprocess.CompletedProcess(args, 0)
        return subprocess.CompletedProcess(args, 1)

    monkeypatch.setattr(sup.colab, "run_cli", download)
    args = (sup, "test", "studio-1.png", False)
    assert receive(*args, hashlib.sha256(data).hexdigest(), {"cancelled":False}) == data
    assert paths == ["content/studio-1.png", "studio-1.png"]
    with pytest.raises(RuntimeError, match="incompleto"):
        receive(*args, "invalid", {"cancelled":False})


def test_drive_confirmation_bound_to_one_attempt(studio):
    import threading
    client, sup = studio
    results = []
    url = "/api/session/drive-confirm"
    worker = threading.Thread(target=lambda: results.append(sup.wait_drive_confirmation(4)))
    worker.start()
    for _ in range(40):
        attempt = client.get("/api/session/progress").json().get("drive_pending")
        if attempt:
            break
        time.sleep(.04)
    assert attempt
    assert client.post(url, params={"attempt":"stale"}).status_code == 409
    assert client.post(url, params={"attempt":attempt}, headers={"X-CSRF-Token":"invalid"}).status_code == 403
    assert client.post(url, params={"attempt":attempt}).status_code == 200
    assert client.post(url, params={"attempt":attempt}).status_code == 409
    worker.join(4)
    assert results == [True]
    assert not sup.get_connection_progress()["drive_pending"]


def test_drive_link_and_decision_bound_to_attempt(studio, monkeypatch):
    import threading
    client, sup = studio
    opened = []
    monkeypatch.setattr(sup, "_open_browser", lambda url: opened.append(url) or True)
    link = "https://accounts.google.com/o/oauth2/auth?x=1"
    results = []
    worker = threading.Thread(target=lambda: results.append(sup.wait_drive_confirmation(4, link)))
    worker.start()
    for _ in range(40):
        progress = client.get("/api/session/progress").json()
        attempt = progress.get("drive_pending")
        if attempt:
            break
        time.sleep(.04)
    assert attempt and progress["drive_link_ready"] and "accounts.google" not in str(progress)
    assert client.post("/api/session/drive-link", params={"attempt": "stale"}).status_code == 404
    assert client.post("/api/session/drive-open", params={"attempt": "stale"}).status_code == 404
    assert client.post("/api/session/drive-link", params={"attempt": attempt}).json() == {"url": link}
    assert client.post("/api/session/drive-open", params={"attempt": attempt}).status_code == 200
    assert opened == [link, link]
    client.post("/api/session/drive-confirm", params={"attempt": attempt})
    worker.join(4)
    decision = []
    worker = threading.Thread(target=lambda: decision.append(sup.wait_drive_decision("falhou", 4)))
    worker.start()
    for _ in range(40):
        failed = client.get("/api/session/progress").json().get("drive_failed")
        if failed:
            break
        time.sleep(.04)
    assert client.post("/api/session/drive-decision", params={"attempt": "stale", "choice": "retry"}).status_code == 404
    assert client.post("/api/session/drive-decision", params={"attempt": failed["attempt"], "choice": "x"}).status_code == 404
    assert client.post("/api/session/drive-decision", params={"attempt": failed["attempt"], "choice": "retry"}).status_code == 200
    worker.join(4)
    assert decision == ["retry"]
