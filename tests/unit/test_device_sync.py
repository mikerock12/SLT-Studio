"""PC e celular pela pasta oculta do app no Drive: ligado/desligado e pedidos validados."""

from __future__ import annotations

import time

import httpx
import pytest

from aihub import device_sync


class MemStore:
    def __init__(self):
        self.files = {}

    def read(self, name):
        return self.files.get(name)

    def write(self, name, doc):
        self.files[name] = doc


@pytest.mark.parametrize("status", [401, 402, 403, 429])
def test_drive_refusal_stops_without_retries_or_final_write(status):
    calls = []

    def deny(req):
        calls.append(req.method)
        return httpx.Response(status, text="conteúdo privado")

    with httpx.Client(transport=httpx.MockTransport(deny)) as client:
        store = device_sync.DriveAppData(lambda: "teste", http=client)
        sync = device_sync.DeviceSync(store, snapshot=dict, execute=lambda cmd: pytest.fail())
        sync.start()
        sync._thread.join(timeout=2)
        sync.stop()
        assert sync.paused and not sync.peer_status()["online"]
        assert "cota gratuita" in sync.last_error and "privado" not in sync.last_error
        assert calls == ["GET"]


def test_online_offline_by_heartbeat_age():
    assert device_sync.is_online(None) is False
    fresh = {"updated_at": device_sync.now_iso(), "online": True}
    assert device_sync.is_online(fresh) is True
    assert device_sync.is_online(fresh, now=time.time() + 200) is False
    assert device_sync.is_online({**fresh, "online": False}) is False


def test_sync_excludes_tool_arguments_and_partial_response():
    progress = dict(active=True, step=2, max_steps=12, detail="executando leitura (projeto privado)",
                    partial_note="texto privado", tools_done=["privado"])
    job = device_sync.public_job("thr_1", progress)
    assert "privado" not in str(job)
    assert job["detail"] == "Etapa 2 de 12"
    assert device_sync.public_job("thr_1", {**progress, "percent": 43})["percent"] == 43


def test_only_known_commands_are_executed_once():
    store = MemStore()
    done = []
    store.files["commands-pc.json"] = [
        {"id": "cmd-12345678", "action": "stop_job", "args": {"thread_id": "thr_1"}},
        {"id": "cmd-87654321", "action": "rm_rf", "args": {}},
        {"id": "x", "action": "stop_session"},
        {"id": "cmd-abcdefgh", "action": "send_message", "args": {"thread_id": "thr_1", "message": 5}},
    ]
    store.files["device-android.json"] = {"device": "android", "updated_at": device_sync.now_iso(), "online": True}
    sync = device_sync.DeviceSync(store, snapshot=lambda: {"name": "PC"},
                                  execute=lambda c: done.append(c["action"]) or {"ok": True})
    for command in store.files["commands-pc.json"]:
        command["channel"] = sync.channel
    sync.tick()
    sync.tick()
    assert done == ["stop_job"]
    pc = store.files["device-pc.json"]
    assert pc["online"] is True and pc["acks"] == ["cmd-12345678"]
    assert sync.peer_status()["online"] is True
    restarted = device_sync.DeviceSync(store, snapshot=dict, execute=lambda cmd: pytest.fail("Pedido antigo"))
    restarted.tick()
    assert store.files["device-pc.json"]["acks"] == []


def test_execute_errors_do_not_break_loop():
    store = MemStore()
    store.files["commands-pc.json"] = [{"id": "cmd-12345678", "action": "refresh_usage"}]

    def boom(cmd):
        raise RuntimeError("falhou")

    sync = device_sync.DeviceSync(store, snapshot=dict, execute=boom)
    store.files["commands-pc.json"][0]["channel"] = sync.channel
    sync.tick()
    assert store.files["device-pc.json"]["acks"] == ["cmd-12345678"]
    assert "falhou" not in str(store.files["device-pc.json"])


def test_drive_message_refuses_paid_provider_before_storing_or_calling_model(tmp_path):
    from types import SimpleNamespace
    from aihub.conversations import Conversations
    from aihub.storage import HubStorage

    supervisor = SimpleNamespace(storage=HubStorage(tmp_path / "studio.sqlite3"),
                                 preflight_inference_guard=lambda: ({}, SimpleNamespace(backend="api")))
    studio = Conversations(None, supervisor)
    with pytest.raises(ValueError, match="chave de API"):
        studio._begin("thr_1", "teste", "", from_drive=True)
    with supervisor.storage.connect() as db:
        assert not db.execute("SELECT * FROM studio_queue").fetchall()
        assert not db.execute("SELECT * FROM studio_messages").fetchall()


def test_mobile_notebook_has_no_adult_models_and_uses_current_guard():
    import json
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    nb = json.loads((root / "colab" / "mobile.ipynb").read_text(encoding="utf-8"))
    code = ["".join(c["source"]) for c in nb["cells"] if c["cell_type"] == "code"]
    joined = "\n".join(code)
    for adult in ("dolphin3:8b", "dolphin-mistral:7b", "dolphin-mixtral:8x7b"):
        assert adult not in joined
    guard = (root / "src" / "aihub" / "content_guard.py").read_text(encoding="utf-8")
    assert repr(guard) in code[0], "Regere colab/mobile.ipynb: o filtro do caderno está desatualizado."
    for forbidden in ("ngrok", "cloudflared", "localtunnel", "ssh "):
        assert forbidden not in joined
