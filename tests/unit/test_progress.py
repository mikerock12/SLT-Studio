"""Andamento honesto: porcentagem só com medida e tempo só com base real."""
import json
import sys
import time
from types import SimpleNamespace

import pytest

from aihub import device_sync, preferences
from aihub.progress import StageTracker, expected_seconds, public, remember_seconds
from aihub.storage import HubStorage
from colab import media_engine as engine


class Clock:
    now = 100.0

    def __call__(self):
        return self.now


def test_no_percent_or_eta_without_measure():
    clock, progress = Clock(), {"active": True, "started_at": 100.0}
    track = StageTracker(progress, clock=clock)
    track.stage("load", "Carregando os pesos")
    clock.now = 580.0  # oito minutos sem medida continuam sem porcentagem inventada
    track.signal({"gpu": 0})
    clock.now = 610.0
    view = public(progress, clock.now)
    assert view["percent"] is None and view["eta_seconds"] is None
    assert (view["elapsed_seconds"], view["phase_seconds"], view["signal_age_seconds"]) == (510, 510, 30)
    assert not set(view) & {"started_at", "phase_at", "signal_at", "eta_at"}


def test_eta_uses_real_step_pace_and_counts_down():
    clock, progress = Clock(), {"active": True, "started_at": 100.0}
    track = StageTracker(progress, clock=clock)
    track.stage("generate", "Gerando")
    track.measured(0, 10, "Passo 0", steps=True)
    clock.now += 60  # primeiro passo lento não vira ritmo
    track.measured(1, 10, "Passo 1", steps=True)
    assert progress["eta_seconds"] is None and progress["percent"] == 10
    clock.now += 2
    track.measured(2, 10, "Passo 2", steps=True)
    assert progress["seconds_per_step"] == 2 and progress["eta_seconds"] == 16 and progress["eta_scope"] == "etapa"
    assert public(progress, clock.now + 6)["eta_seconds"] == 10
    clock.now += 14
    track.stage("decode", "Convertendo")
    assert progress["percent"] is None
    assert [(s["id"], s["status"]) for s in progress["stages"]] == [("generate", "done"), ("decode", "active")]
    assert progress["stages"][0]["seconds"] == 76


def test_history_predicts_whole_job_and_scales_steps(tmp_path):
    store = HubStorage(tmp_path / "h.sqlite3")
    want = {"reference": False, "steps": 10, "pixels": 100}
    assert expected_seconds(store, "m", "T4", want) == {}
    remember_seconds(store, "m", "T4", want, {"queue": 50, "load": 30, "generate": 20, "decode": 4}, "2026-12-22T00:00:00Z")
    expected = expected_seconds(store, "m", "T4", {**want, "steps": 20})
    assert expected == {"load": 30, "generate": 40, "decode": 4}
    assert expected_seconds(store, "m", "L4", want) == {}
    progress = {}
    StageTracker(progress, expected=expected, clock=Clock()).stage("load", "Carregando")
    assert progress["eta_seconds"] == 74 and progress["eta_scope"] == "total"


def lines(text):
    return [json.loads(x.partition(":")[2]) for x in text.splitlines() if x.startswith("STUDIO_PROGRESS:")]


def test_worker_reports_real_total_of_steps(capsys):
    assert list(engine.StepBar(range(3))) == [0, 1, 2]
    with engine.StepBar(total=2) as bar:
        bar.update()
        bar.update()
    sent = [(x["step"], x["total"]) for x in lines(capsys.readouterr().out)]
    assert sent == [(0, 3), (1, 3), (2, 3), (3, 3), (0, 2), (1, 2), (2, 2)]


def test_worker_announces_pipeline_phases_when_called(capsys):
    pipe = SimpleNamespace(encode_prompt=lambda p: p + "!", vae=SimpleNamespace(decode=lambda x: x, encode=lambda x: x))
    engine.track_pipeline(pipe)
    assert capsys.readouterr().out == ""
    assert pipe.encode_prompt("a") == "a!" and pipe.vae.decode(3) == 3
    assert [x["phase"] for x in lines(capsys.readouterr().out)] == ["text", "decode"]
    assert pipe.progress_bar is engine.StepBar


def test_worker_counts_loaded_bytes_and_restores_diffusers(tmp_path, monkeypatch, capsys):
    for name, size in (("unet", 300), ("vae", 100)):
        (tmp_path / name).mkdir()
        (tmp_path / name / "model.safetensors").write_bytes(b"x" * size)
    utils = SimpleNamespace(load_sub_model=lambda **kw: kw["name"])
    original = utils.load_sub_model
    monkeypatch.setitem(sys.modules, "diffusers", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "diffusers.pipelines", SimpleNamespace(pipeline_utils=utils))

    class Pipe:
        @staticmethod
        def from_pretrained(folder, **kw):
            return [utils.load_sub_model(name=n) for n in ("unet", "vae", "scheduler")]

    assert engine.load_pipeline(Pipe, tmp_path) == ["unet", "vae", "scheduler"]
    sent = lines(capsys.readouterr().out)
    assert (sent[0]["done"], sent[0]["total"]) == (0, 400) and sent[-1]["done"] == 400
    assert {"unet", "vae"} <= {x["part"] for x in sent}
    assert utils.load_sub_model is original


def test_silent_worker_still_sends_heartbeat(monkeypatch, capfd):
    monkeypatch.setattr(engine, "machine_usage", lambda: {"gpu": 7})
    engine.stream_command([sys.executable, "-c", "import sys,time; sys.stdin.read(); time.sleep(.6)"],
                          "generate", time.monotonic() + 20, b"{}", beat=0.1)
    beats = [x for x in lines(capfd.readouterr().out) if x["phase"] == "beat"]
    assert len(beats) >= 2 and beats[0]["gpu"] == 7


def test_model_settings_are_validated_and_split(tmp_path):
    cfg = SimpleNamespace(storage=SimpleNamespace(state_dir=tmp_path))
    preferences.set_model(cfg, "m", {"steps": 12, "temperature": 0.3, "drive_cache": 1, "context": 8192})
    assert preferences.generation_values(cfg, "m", media=True) == {"steps": 12}
    assert "drive_cache" not in preferences.load(cfg)["models"]["m"]
    # O padrão antigo do Qwen 2.1 dá lugar ao novo; valores escolhidos pela pessoa ficam.
    old = {"steps": 40, "cfg": 4, "width": 1024, "height": 1024, "seed": 7}
    preferences.set_model(cfg, "Qwen/Qwen-Image-2.1", old)
    assert preferences.generation_values(cfg, "Qwen/Qwen-Image-2.1", media=True) == {"seed": 7}
    preferences.set_model(cfg, "Qwen/Qwen-Image-2.1", {**old, "steps": 20})
    assert preferences.generation_values(cfg, "Qwen/Qwen-Image-2.1", media=True)["steps"] == 20
    preferences.set_model(cfg, "Qwen/Qwen-Image-2.1", {})
    assert preferences.generation_values(cfg, "m", media=False) == {"temperature": 0.3}
    for bad in ({"comando": 1}, {"steps": True}, {"steps": 2 ** 40}):
        with pytest.raises(ValueError):
            preferences.set_model(cfg, "m", bad)
    assert preferences.set_model(cfg, "m", {}) == {}


class Store:
    def __init__(self):
        self.files, self.writes = {}, []

    def read(self, name):
        return self.files.get(name)

    def write(self, name, doc):
        self.files[name] = doc
        self.writes.append(name)


def test_chat_mirror_is_opt_in_writes_on_change_and_erases():
    store, chats = Store(), [None]
    sync = device_sync.DeviceSync(store, snapshot=dict, execute=lambda c: {"ok": True}, chats=lambda: chats[0])
    sync.tick()
    assert "chats-pc.json" not in store.files
    chats[0] = [{"id": "thr_1", "title": "Oi", "messages": []}]
    sync.tick()
    sync.tick()
    assert store.writes.count("chats-pc.json") == 1 and store.files["chats-pc.json"]["chats"] == chats[0]
    chats[0] = [{"id": f"thr_{i}", "messages": [{"content": "x" * 100_000}]} for i in range(8)]
    sync.tick()
    assert 1 <= len(store.files["chats-pc.json"]["chats"]) < 5  # respeita o limite de tamanho
    chats[0] = None
    sync.tick()
    sync.tick()
    assert store.files["chats-pc.json"] == {} and store.writes.count("chats-pc.json") == 3


def test_drive_command_returns_plan_data():
    store = Store()
    sync = device_sync.DeviceSync(store, snapshot=dict, execute=lambda c: {"ok": True, "data": {"plan_id": "p1"}})
    store.files["commands-pc.json"] = [{"id": "cmd-12345678", "action": "plan_session", "channel": sync.channel,
                                        "args": {"gpu": "T4", "model_id": "m"}}]
    sync.tick()
    assert store.files["device-pc.json"]["results"]["cmd-12345678"]["data"] == {"plan_id": "p1"}
