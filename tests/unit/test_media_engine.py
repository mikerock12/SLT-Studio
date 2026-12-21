"""Contratos da instalação remota. Não baixa pesos nem solicita GPU."""
import hashlib
import json
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from aihub.backends.colab import DriveMountResult

from colab import media_engine as engine
from aihub.media import invoke
from aihub.storage import utc_now
from datetime import timedelta


def test_install_without_ensurepip_and_cache(tmp_path, monkeypatch):
    env = tmp_path / "runtime"
    python = env / "bin/python"
    monkeypatch.setattr(engine, "ENV", env)
    monkeypatch.setattr(engine, "PYTHON", python)
    monkeypatch.setattr(sys, "base_prefix", sys.prefix)
    monkeypatch.setattr("importlib.metadata.version", lambda name: "2.10.0+cu128")
    calls = []

    def run(args, **kwargs):
        assert 0 < kwargs["timeout"] <= 60
        calls.append(args)
        if "venv" in args:
            assert "--without-pip" in args
            python.parent.mkdir(exist_ok=True, parents=True)
            python.touch()
        else:
            assert args[:5] == [sys.executable, "-m", "pip", "--python", str(python)]
            assert "torch==2.10.0+cu128" in args
        return subprocess.CompletedProcess(args, 0, b"", b"")

    monkeypatch.setattr(engine.subprocess, "run", run)
    for _ in range(2):
        engine.prepare(False, time.monotonic() + 60)
    assert len(calls) == 2 and not set(engine.VIDEO_PACKAGES).intersection(calls[-1])
    engine.prepare(True, time.monotonic() + 60)
    assert set(engine.VIDEO_PACKAGES).issubset(calls[-1])


@pytest.mark.parametrize("stderr, exit_code, expected", [
    ("failed to build https://private.example/abc?token=secret", 1, "pip"),
    ("No space left on device", 1, "disk"),
    ("No matching distribution found", 1, "distribution"),
    ("ResolutionImpossible", 1, "conflict"),
    ("", -9, "memory"),
])
def test_subprocess_reports_stage_without_leaking(stderr, exit_code, expected, monkeypatch):
    monkeypatch.setattr(engine.subprocess, "run",
                        lambda args, **kw: subprocess.CompletedProcess(args, exit_code, b"", stderr.encode()))
    with pytest.raises(engine.Failure) as exc:
        engine.command(["python", "sensitive"], "pip", time.monotonic() + 10)
    assert exc.value.report == {"error": expected, "stage": "pip", "code": exit_code}


def test_error_message_identifies_stage_and_does_not_echo_cli_output():
    def remote(*args, **kwargs):
        result = {"error":"conflict", "stage":"pip", "code":1, "type":"bad sensitive data"}
        return True, "STUDIO_MEDIA:" + json.dumps(result), "do not log this"

    sup = SimpleNamespace(settings=SimpleNamespace(root_dir=Path(__file__).parents[2]),
                          colab=SimpleNamespace(exec_inline_python=remote), _update_progress=lambda **k: None)
    with pytest.raises(RuntimeError) as exc:
        invoke(sup, "slt-aihub-test", {}, (utc_now()+timedelta(minutes=2)).isoformat())
    assert "pip, saída 1" in str(exc.value)
    assert "sensitive" not in str(exc.value)


def test_deadline_prevents_install_after_timeout():
    with pytest.raises(engine.Failure) as exc:
        engine.command(["must-not-run"], "venv", time.monotonic() - 1)
    assert exc.value.report == {"error":"timeout", "stage":"venv"}


def test_drive_restore_uses_lease_with_time_for_unmount():
    limits = []

    def remote(name, code, timeout, on_line=None):
        limits.append(timeout)
        return True, 'STUDIO_MEDIA:{"ready":true}', ""

    sup = SimpleNamespace(settings=SimpleNamespace(root_dir=Path(__file__).parents[2]),
                          colab=SimpleNamespace(exec_inline_python=remote), _update_progress=lambda **k: None)
    deadline = (utc_now() + timedelta(minutes=30)).isoformat()
    invoke(sup, "test", {}, deadline, drive_cache=True)
    invoke(sup, "test", {}, deadline, prompt="test")
    assert 1655 <= limits[0] <= 1660
    assert limits[1] == 1215
    with pytest.raises(RuntimeError, match="Tempo restante"):
        invoke(sup, "test", {}, (utc_now()+timedelta(seconds=150)).isoformat(), drive_cache=True)
    assert len(limits) == 2


def test_pipeline_cache_uses_index_without_requiring_alternative_weights(tmp_path, monkeypatch):
    folder = tmp_path / "snapshots" / ("a" * 40)
    folder.mkdir(parents=True)
    index = folder / "model_index.json"
    index.write_text("{}")

    def fetch(repo, file, **opts):
        assert file == index.name and repo == "Tongyi-MAI/Z-Image-Turbo"
        assert opts == {"revision": folder.name, "local_files_only": True}
        return str(index)

    monkeypatch.setitem(sys.modules, "huggingface_hub", SimpleNamespace(hf_hub_download=fetch))
    assert engine.cached_pipeline("Tongyi-MAI/Z-Image-Turbo", folder.name) == folder



@pytest.mark.parametrize("folder", ["MyDrive", "My Drive", "Meu Drive"])
def test_drive_cache_roundtrip_and_corruption(tmp_path, monkeypatch, folder):
    drive = tmp_path / "drive" / folder
    drive.mkdir(parents=True)
    monkeypatch.setattr(engine, "DRIVE_MOUNT", drive.parent)
    monkeypatch.setattr(engine.os.path, "ismount", lambda path: path == drive.parent)
    data = b"example checkpoint"
    sha = hashlib.sha256(data).hexdigest()
    rev = "a" * 40
    name = "transformer/example.safetensors"
    entry = SimpleNamespace(lfs=SimpleNamespace(sha256=sha), size=len(data), rfilename=name)
    info = SimpleNamespace(sha=rev, siblings=[entry])
    api = SimpleNamespace(model_info=lambda *args, **kwargs: info)
    monkeypatch.setitem(sys.modules, "huggingface_hub", SimpleNamespace(
        HfApi=lambda: api, constants=SimpleNamespace(HF_HUB_CACHE=tmp_path)))
    monkeypatch.setitem(sys.modules, "huggingface_hub.file_download",
                        SimpleNamespace(repo_folder_name=lambda **kwargs: "model"))
    local = tmp_path / "model/snapshots" / rev / name
    local.parent.mkdir(parents=True)
    local.write_bytes(data)
    weights = {name:True}
    args = ("org/model", rev, weights)
    assert engine.sync_weights(*args, restore=False) == 1
    assert engine.sync_weights(*args, restore=False) == 0
    local.unlink()
    assert engine.sync_weights(*args, restore=True) == 1
    assert local.read_bytes() == data
    local.unlink()
    saved = next(drive.rglob("*.safetensors"))
    saved.write_bytes(b"!" * len(data))
    assert engine.sync_weights(*args, restore=True) == 0
    assert not local.exists() and not list(tmp_path.rglob("*.part"))
    local.write_bytes(data)
    assert engine.sync_weights(*args, restore=False) == 1
    assert saved.read_bytes() == data
    assert not list(drive.rglob("*.json"))

    # Duas cópias simultâneas, uma delas corrompida. Não publique a parcial.
    import threading
    second = "transformer/second.safetensors"
    other = hashlib.sha256(data + data).hexdigest()
    info.siblings.append(SimpleNamespace(lfs=SimpleNamespace(sha256=other),
                                         size=len(data)*2, rfilename=second))
    saved.with_name(other + ".safetensors").write_bytes(b"!" * (len(data)*2))
    local.unlink()
    weights.update({name: True, second: True})
    barrier = threading.Barrier(2, timeout=10)
    original = engine.copy_weight

    def simultaneous(*args):
        barrier.wait()
        return original(*args)

    monkeypatch.setattr(engine, "copy_weight", simultaneous)
    assert engine.sync_weights(*args, restore=True) == 1
    assert weights == {name: True, second: False}
    assert local.read_bytes() == data and not (local.parent / "second.safetensors").exists()
    assert not list(tmp_path.rglob("*.part"))


def _drive_sup(tmp_path, mount, decide=lambda reason: "skip", mounted=True):
    calls = []

    def worker(*args, **kwargs):
        calls.append("worker-drive" if kwargs["drive_cache"] else "worker-download")
        if kwargs["drive_cache"] and calls.count("worker-drive") and mounted == "worker":
            raise RuntimeError("drive failure")
        return {"ready": True}

    def execute(name, code, **kwargs):
        if "STUDIO_MOUNTED" in code:
            return True, "STUDIO_MOUNTED" if mounted is True or mounted == "worker" else "", ""
        assert "flush_and_unmount" in code
        calls.append("unmount")
        return True, "STUDIO_UNMOUNTED", ""

    def counted(name, timeout, confirm):
        calls.append("mount")
        return mount(name, timeout, confirm)

    sup = SimpleNamespace(settings=SimpleNamespace(storage=SimpleNamespace(state_dir=tmp_path)),
                          colab=SimpleNamespace(mount_drive=counted, exec_inline_python=execute),
                          wait_drive_confirmation=lambda timeout, url="": True,
                          wait_drive_decision=lambda reason, timeout=120.0: calls.append("ask") or decide(reason),
                          _update_progress=lambda **kwargs: None)
    return sup, calls, worker


@pytest.mark.parametrize("failure", ["worker", None])
def test_drive_mount_cleanup(tmp_path, monkeypatch, failure):
    from aihub import media

    sup, calls, worker = _drive_sup(tmp_path, lambda *a: DriveMountResult(True, "ok"),
                                    mounted="worker" if failure else True)
    monkeypatch.setattr(media, "invoke", worker)
    args = (sup, "session", {"name": "Model"}, (utc_now()+timedelta(minutes=10)).isoformat())
    if failure:
        with pytest.raises(RuntimeError, match="drive failure"):
            media.prepare(*args, drive_cache=True)
    else:
        media.prepare(*args, drive_cache=True)
    assert calls == ["mount", "worker-drive", "unmount"]


def test_drive_failure_retries_then_succeeds(tmp_path, monkeypatch):
    from aihub import media

    results = iter([DriveMountResult(False, "propagation_failed:403"), DriveMountResult(True, "ok")])
    reasons = []
    sup, calls, worker = _drive_sup(tmp_path, lambda *a: next(results),
                                    decide=lambda reason: reasons.append(reason) or "retry")
    monkeypatch.setattr(media, "invoke", worker)
    media.prepare(sup, "s", {"name": "M"}, (utc_now()+timedelta(minutes=10)).isoformat(), drive_cache=True)
    assert calls == ["mount", "ask", "mount", "worker-drive", "unmount"]
    assert "conta do Colab" in reasons[0]


@pytest.mark.parametrize("mounted", [True, False])
def test_drive_skip_downloads_without_cache(tmp_path, monkeypatch, mounted):
    from aihub import media

    def mount(*args):
        if mounted:
            raise TimeoutError()
        return DriveMountResult(False, "cli_exit")

    sup, calls, worker = _drive_sup(tmp_path, mount)
    monkeypatch.setattr(media, "invoke", worker)
    media.prepare(sup, "s", {"name": "M"}, (utc_now()+timedelta(minutes=10)).isoformat(), drive_cache=True)
    assert calls == ["mount", "ask", "unmount", "worker-download"]


@pytest.mark.parametrize("cancel_at", ["confirm", "decision"])
def test_drive_cancel_never_starts_download(tmp_path, monkeypatch, cancel_at):
    import threading
    from aihub import media

    cancel = threading.Event()

    def mount(*args):
        if cancel_at == "confirm":
            cancel.set()
            raise TimeoutError()
        return DriveMountResult(False, "propagation_failed:403")

    sup, calls, worker = _drive_sup(tmp_path, mount,
                                    decide=lambda reason: cancel.set() or "skip")
    sup._cancel_requested = cancel
    monkeypatch.setattr(media, "invoke", worker)
    with pytest.raises(RuntimeError, match="cancelada"):
        media.prepare(sup, "s", {"name": "M"}, (utc_now()+timedelta(minutes=10)).isoformat(), drive_cache=True)
    assert not any(c.startswith("worker") for c in calls)


def test_drive_unconfirmed_unmount_blocks_download(tmp_path, monkeypatch):
    from aihub import media

    sup, calls, worker = _drive_sup(tmp_path, lambda *a: DriveMountResult(False, "cli_exit"))
    sup.colab.exec_inline_python = lambda *a, **k: (False, "", "")
    monkeypatch.setattr(media, "invoke", worker)
    with pytest.raises(RuntimeError, match="desmontagem"):
        media.prepare(sup, "s", {"name": "M"}, (utc_now()+timedelta(minutes=10)).isoformat(), drive_cache=True)
    assert not any(c.startswith("worker") for c in calls)


def test_drive_cli_waits_for_confirmation(tmp_path, monkeypatch):
    from aihub.backends.colab import ColabBackend

    cli = ColabBackend(SimpleNamespace(storage=SimpleNamespace(state_dir=tmp_path)))
    fake = tmp_path / "fake.py"
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "perfil normal"))
    url = "https://accounts.google.com/o/oauth2/auth?secret=1"
    fake.write_text("import os,sys,base64\nassert os.environ['USERPROFILE']==sys.argv[1]\n"
                    "print('STUDIO_DRIVE_URL:'+base64.urlsafe_b64encode(sys.argv[2].encode()).decode(),flush=True)\n"
                    "print('Press Enter after you have granted access... ',end='',flush=True)\n"
                    "sys.exit(0 if sys.stdin.readline()==chr(10) else 1)\n")
    monkeypatch.setattr(cli, "_drive_cmd", lambda scratch, name: [
        sys.executable, str(fake), str(tmp_path / "perfil normal"), url
    ])
    seen = []
    result = cli.mount_drive("test", 20, lambda seconds, link: seen.append((seconds, link)) or True)
    assert result.ok and len(seen) == 1 and 0 < seen[0][0] <= 10 and seen[0][1] == url
    with pytest.raises(TimeoutError):
        cli.mount_drive("test", 20, lambda seconds, link: False)


def test_drive_cli_reports_failure_and_rejects_foreign_link(tmp_path, monkeypatch):
    from aihub.backends.colab import ColabBackend

    cli = ColabBackend(SimpleNamespace(storage=SimpleNamespace(state_dir=tmp_path)))
    fake = tmp_path / "fake.py"
    fake.write_text("import sys,base64\n"
                    "print('STUDIO_DRIVE_URL:'+base64.urlsafe_b64encode(b'https://evil.example/x').decode(),flush=True)\n"
                    "print('Press Enter after you have granted access... ',end='',flush=True)\n"
                    "sys.stdin.readline()\nprint('STUDIO_DRIVE_FAIL:403',flush=True)\n")
    monkeypatch.setattr(cli, "_drive_cmd", lambda scratch, name: [sys.executable, str(fake)])
    links = []
    result = cli.mount_drive("test", 20, lambda seconds, link: links.append(link) or True)
    assert not result and result.reason == "propagation_failed:403" and links == [""]


def test_drive_cli_isolates_only_its_files(tmp_path, monkeypatch):
    from aihub.backends import drive_cli
    from aihub.backends.colab import ColabBackend

    python = tmp_path / "google-colab-cli/Scripts/python.exe"
    python.parent.mkdir(parents=True)
    python.touch()
    cfg = SimpleNamespace(storage=SimpleNamespace(uv_tool_dir=tmp_path),
                          colab=SimpleNamespace(cli_binary="colab.exe", auth_provider="oauth2",
                                                sessions_config_path=tmp_path / "sessions.json"))
    scratch = tmp_path / "temporário"
    cmd = ColabBackend(cfg)._drive_cmd(str(scratch), "test")
    assert cmd[:5] == [str(python), "-I", "-X", "utf8", "-u"]
    assert Path(cmd[5]) == Path(drive_cli.__file__)
    monkeypatch.setattr(sys, "argv", cmd[5:])
    original = engine.os.path.expanduser
    normal = original("~")

    def fake_main():
        assert sys.argv[1:] == ["--config", str(cfg.colab.sessions_config_path),
                                "--auth", "oauth2", "drivemount", "-s", "test"]
        assert engine.os.path.expanduser("~") == normal
        assert engine.os.path.expanduser("~/.config/other") == original("~/.config/other")
        for path in ("~/.config/colab-cli", "~/.config/colab-cli/history", "~/.colab-cli-oauth-config.json"):
            assert Path(engine.os.path.expanduser(path)) == scratch / path[2:]
        raise SystemExit(0)

    auto = SimpleNamespace(show_drive_auth_url=lambda uri: False,
                           _report_propagation_failure=lambda *args: None)
    monkeypatch.setitem(sys.modules, "colab_cli.cli", SimpleNamespace(main=fake_main))
    monkeypatch.setitem(sys.modules, "colab_cli.commands", SimpleNamespace(automation=auto))
    with pytest.raises(SystemExit) as result:
        drive_cli.main()
    assert result.value.code == 0
    assert engine.os.path.expanduser is original


def _fake_torch():
    import contextlib

    class Generator:
        def __init__(self, device):
            pass

        def manual_seed(self, seed):
            return self

    return SimpleNamespace(float16="fp16", float32="fp32", bfloat16="bf16", Generator=Generator,
                           inference_mode=contextlib.nullcontext)


def _catalog():
    root = Path(__file__).resolve().parents[2]
    return {m["id"]: m for m in json.loads((root / "config/media.json").read_text(encoding="utf-8"))}


@pytest.mark.parametrize("mode", ["preserve", "reinterpret"])
@pytest.mark.parametrize("model_id", [m for m, v in _catalog().items()
                                      if v.get("reference") and v["pipeline"] != "ZImagePipeline"])
def test_reference_pipelines_receive_image(monkeypatch, model_id, mode):
    from aihub.media import parameters, validate_reference
    import base64

    model = _catalog()[model_id]
    params = parameters(model, {})
    png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"0" * 16).decode()
    strength = validate_reference(model, png, mode, params)
    assert (strength is not None) == model["reference"]["strength"]
    calls = {}

    class Pipe:
        vae = SimpleNamespace(enable_tiling=lambda: None, to=lambda **k: None)
        components = {}

        @classmethod
        def from_pretrained(cls, folder, **kw):
            calls["load"] = kw
            return cls()

        def set_progress_bar_config(self, **k):
            pass

        def enable_model_cpu_offload(self):
            pass

        def __call__(self, **kwargs):
            calls["call"] = kwargs
            return "output"

    monkeypatch.setitem(sys.modules, "torch", _fake_torch())
    monkeypatch.setattr(engine, "reference_image", lambda data, size: ("IMG", size))
    job = dict(model=model, params=params, prompt="praia", reference=png, strength=strength, reference_mode=mode)
    job["prompt"] = engine.reference_prompt(model["pipeline"], mode, job["prompt"])
    assert engine.generate_generic(Pipe, "folder", model["pipeline"], "bf16", {}, 80, job)[0] == "output"
    kwargs = calls["call"]
    assert kwargs["image"] == ("IMG", (params["width"], params["height"]))
    assert ("strength" in kwargs) == model["reference"]["strength"]
    sdxl = model["reference"]["pipeline"] == "StableDiffusionXLImg2ImgPipeline"
    assert ("width" in kwargs) != sdxl
    assert kwargs["prompt"].endswith("praia")
    assert (kwargs["prompt"] != "praia") != sdxl
    if model["pipeline"] == "LTXPipeline":
        assert kwargs["frame_rate"] == params["fps"]


def test_reference_rejected_for_text_only_models():
    from aihub.media import parameters, validate_reference

    for model in _catalog().values():
        if model.get("reference"):
            continue
        with pytest.raises(ValueError, match="não aceita"):
            validate_reference(model, "AAAA", "preserve", parameters(model, {}))
    z = _catalog()["Tongyi-MAI/Z-Image-Turbo"]
    with pytest.raises(ValueError, match="preservar"):
        validate_reference(z, "AAAA", "strong", parameters(z, {}))


def test_generic_without_reference_keeps_text_pipeline(monkeypatch):
    model = _catalog()["stabilityai/stable-diffusion-xl-base-1.0"]
    assert engine.reference_kwargs(model, {"reference": None}, (64, 64)) == {}
    assert engine.reference_prompt("FluxPipeline", None, "x") == "x"


def test_progress_reports_bytes_speed_and_eta():
    events, done = [], [0]
    progress = engine.Progress(interval=0.05, emit=events.append)
    progress.start("download", 1000, lambda: done[0])
    for _ in range(4):
        time.sleep(0.4)
        done[0] += 100
    progress.stop()
    assert events[0] == {"phase": "download", "done": 0, "total": 1000, "speed": 0, "eta": None, "final": False}
    moving = [e for e in events if e["speed"] > 0 and not e["final"]]
    assert moving and all(e["eta"] > 0 for e in moving)
    assert 100 < moving[-1]["speed"] < 600
    assert events[-1]["final"] and events[-1]["done"] == 400 and events[-1]["eta"] is None


def test_tree_bytes_counts_partial_files(tmp_path):
    (tmp_path / "blobs").mkdir()
    (tmp_path / "blobs" / "abc.incomplete").write_bytes(b"x" * 700)
    (tmp_path / "snapshots").mkdir()
    (tmp_path / "snapshots" / "w.part").write_bytes(b"x" * 300)
    assert engine.tree_bytes(tmp_path) == 1000
    assert engine.tree_bytes(tmp_path / "missing") == 0


def test_panel_receives_real_download_metrics():
    from aihub import media

    calls = []
    sup = SimpleNamespace(_update_progress=lambda **k: calls.append(k))
    model = {"id": "m"}
    media._report_progress(sup, model, "ruído qualquer")
    media._report_progress(sup, model, 'STUDIO_PROGRESS:{"phase":"hack","done":1,"total":2}')
    assert not calls
    media._report_progress(sup, model, 'STUDIO_PROGRESS:{"phase":"install"}')
    gib = 1024**3
    media._report_progress(sup, model, "STUDIO_PROGRESS:" + json.dumps(
        {"phase": "download", "done": 3 * gib, "total": 12 * gib, "speed": 80 * 1024**2, "eta": 115, "final": False}))
    live = calls[-1]
    assert live["bytes_done"] == 3 * gib and live["bytes_total"] == 12 * gib
    assert live["speed_mbps"] == 80.0 and live["eta_seconds"] == 115
    assert live["percent"] == pytest.approx(40 + 55 * 0.25)
    assert "3,00 GB de 12,00 GB (25,0%)" in live["detail"] and "80,0 MB/s" in live["detail"]
    assert live["extra"]["download_phase"] == "download"
    media._report_progress(sup, model, "STUDIO_PROGRESS:" + json.dumps(
        {"phase": "download", "done": 12 * gib, "total": 12 * gib, "speed": 0, "eta": None, "final": True}))
    assert "concluído" in calls[-1]["detail"] and calls[-1]["eta_seconds"] == 0


def test_invoke_streams_progress_before_worker_ends(tmp_path):
    """Executa o código gerado para o kernel num Python local, com um worker falso lento."""
    from aihub import media

    (tmp_path / "colab").mkdir()
    (tmp_path / "colab/media_engine.py").write_text(
        "import json, sys, time\n"
        "json.load(sys.stdin)\n"
        "for i in range(3):\n"
        "    print('STUDIO_PROGRESS:' + json.dumps({'phase':'download','done':i*10,'total':30,"
        "'speed':10,'eta':3-i,'final':False}), flush=True)\n"
        "    time.sleep(0.4)\n"
        "print('ignorado')\n"
        "print('STUDIO_MEDIA:' + json.dumps({'ready': True}), flush=True)\n", encoding="utf-8")
    seen = []

    def remote(name, code, timeout, on_line=None):
        proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
        lines = []
        for line in proc.stdout:
            lines.append(line)
            on_line(line.rstrip())
            seen.append((time.monotonic(), proc.poll()))
        proc.wait()
        return proc.returncode == 0, "".join(lines), ""

    updates = []
    sup = SimpleNamespace(settings=SimpleNamespace(root_dir=tmp_path),
                          colab=SimpleNamespace(exec_inline_python=remote),
                          _update_progress=lambda **k: updates.append(k))
    result = media.invoke(sup, "s", {"id": "m"}, (utc_now() + timedelta(minutes=10)).isoformat())
    assert result == {"ready": True}
    assert [u["bytes_done"] for u in updates if u.get("bytes_total")] == [0, 10, 20]
    # As linhas chegam enquanto o worker ainda está rodando.
    assert seen[0][1] is None
    assert updates[-1] == {"bytes_done": 0, "bytes_total": 0, "speed_mbps": 0}


def test_colab_exec_streaming_delivers_lines_live(tmp_path, monkeypatch):
    from aihub.backends.colab import ColabBackend
    from aihub.settings import load_settings

    cfg = load_settings()
    cfg.storage.state_dir = tmp_path
    cli = ColabBackend(cfg)
    fake = tmp_path / "fake_colab.py"
    fake.write_text("import sys, time\ncode = sys.stdin.read()\n"
                    "print('a', flush=True)\ntime.sleep(0.5)\nprint('b', flush=True)\n", encoding="utf-8")
    monkeypatch.setattr(cli, "_base_cmd", lambda: [sys.executable, str(fake)])
    stamps = []
    start = time.monotonic()
    ok, out, _ = cli.exec_inline_python("s", "print(1)", timeout=20,
                                        on_line=lambda line: stamps.append((line, time.monotonic() - start)))
    assert ok and out.split() == ["a", "b"]
    assert [s[0] for s in stamps] == ["a", "b"] and stamps[1][1] - stamps[0][1] >= 0.4
    with pytest.raises(RuntimeError):
        cli.run_cli_streaming(["new"], timeout=5, stdin_text="", on_line=print)


def _stuck_kernel(sup, calls, clears_after=1):
    """drive.mount() abandonado prende o kernel até um restart-kernel."""
    state = {"stuck": False, "restarts": 0}
    mount, execute = sup.colab.mount_drive, sup.colab.exec_inline_python

    def stuck_mount(*args):
        state["stuck"] = True  # o CLI do PC morreu, a célula seguiu presa na VM
        return mount(*args)

    def maybe_stuck(name, code, **kwargs):
        if state["stuck"]:
            calls.append("timeout")
            return False, "", "timeout"
        return execute(name, code, **kwargs)

    def restart(name):
        calls.append("restart")
        state["restarts"] += 1
        if state["restarts"] >= clears_after:
            state["stuck"] = False
        return True

    sup.colab.mount_drive, sup.colab.exec_inline_python = stuck_mount, maybe_stuck
    sup.colab.restart_kernel = restart
    return state


@pytest.mark.parametrize("clears_after", [1, 2])
def test_abandoned_drive_mount_is_cleared_and_download_continues(tmp_path, monkeypatch, clears_after):
    from aihub import media

    def mount(*args):
        raise TimeoutError()

    sup, calls, worker = _drive_sup(tmp_path, mount)
    _stuck_kernel(sup, calls, clears_after)
    monkeypatch.setattr(media, "invoke", worker)
    media.prepare(sup, "s", {"name": "M"}, (utc_now()+timedelta(minutes=10)).isoformat(), drive_cache=True)
    if clears_after == 1:
        assert calls == ["mount", "restart", "ask", "unmount", "worker-download"]
    else:  # a desmontagem não responde: reinicia de novo e confere antes de baixar
        assert calls == ["mount", "restart", "ask", "timeout", "restart", "unmount", "worker-download"]


def test_drive_error_is_not_hidden_by_unmount_failure(tmp_path, monkeypatch):
    from aihub import media

    sup, calls, _ = _drive_sup(tmp_path, lambda *a: DriveMountResult(True, "ok"))

    def worker(*args, **kwargs):
        raise RuntimeError("Sem espaço em disco na VM.")

    def execute(name, code, **kwargs):
        if "STUDIO_MOUNTED" in code:
            return True, "STUDIO_MOUNTED", ""
        return False, "", "timeout"

    sup.colab.exec_inline_python = execute
    sup.colab.restart_kernel = lambda name: calls.append("restart") or True
    monkeypatch.setattr(media, "invoke", worker)
    with pytest.raises(RuntimeError) as err:
        media.prepare(sup, "s", {"name": "M"}, (utc_now()+timedelta(minutes=10)).isoformat(), drive_cache=True)
    assert "Sem espaço em disco" in str(err.value) and "desmontagem" in str(err.value)
    assert calls == ["mount", "restart"]


def test_restart_kernel_uses_official_cli_without_creating_vm(tmp_path, monkeypatch):
    import subprocess
    from aihub.backends.colab import ColabBackend

    cli = ColabBackend(SimpleNamespace(storage=SimpleNamespace(state_dir=tmp_path)))
    seen = []
    monkeypatch.setattr(cli, "run_cli", lambda args, timeout=60.0: seen.append(args) or
                        subprocess.CompletedProcess(args, 0, "", ""))
    assert cli.restart_kernel("slt-aihub-x") and seen == [["restart-kernel", "-s", "slt-aihub-x"]]

    def slow(args, timeout=60.0):
        raise subprocess.TimeoutExpired(args, timeout)

    monkeypatch.setattr(cli, "run_cli", slow)
    assert cli.restart_kernel("slt-aihub-x") is False



def _oom_torch():
    class OutOfMemoryError(RuntimeError):
        pass

    t = _fake_torch()
    t.cuda = SimpleNamespace(OutOfMemoryError=OutOfMemoryError, is_available=lambda: True,
                             empty_cache=lambda: None, ipc_collect=lambda: None)
    return t


def test_video_out_of_memory_retries_with_offload_then_fewer_frames(monkeypatch):
    torch = _oom_torch()
    monkeypatch.setitem(sys.modules, "torch", torch)
    monkeypatch.setattr(engine, "available_ram", lambda: None)
    events, calls = [], []
    monkeypatch.setattr(engine, "emit_status", events.append)

    class Pipe:
        vae = SimpleNamespace(enable_tiling=lambda: None, enable_slicing=lambda: events.append("vae_slicing"),
                              to=lambda **k: None)
        components = {}

        @classmethod
        def from_pretrained(cls, folder, **kw):
            return cls()

        def set_progress_bar_config(self, **k):
            pass

        def enable_model_cpu_offload(self):
            events.append("model_offload")

        def enable_sequential_cpu_offload(self):
            events.append("sequential")

        def remove_all_hooks(self):
            pass

        def __call__(self, **kwargs):
            calls.append(kwargs.get("num_frames"))
            if len(calls) < 3:
                raise torch.cuda.OutOfMemoryError("CUDA out of memory. Tried to allocate 2.00 GiB")
            return "video"

    model = {"id": "m", "category": "Vídeo"}
    params = {"steps": 30, "cfg": 5, "width": 832, "height": 480, "frames": 81, "fps": 16, "seed": 1}
    out, p, degraded = engine.generate_generic(Pipe, "folder", "WanPipeline", "bf16", {}, 80,
                                               {"model": model, "params": params, "prompt": "mar"})
    assert out == "video"
    assert calls[:2] == [81, 81] and calls[2] == 45 and (calls[2] - 1) % 4 == 0
    assert p["frames"] == 45 and params["frames"] == 81
    assert degraded == ["economia de memória", "45 quadros"]
    assert "sequential" in events and "vae_slicing" in events and events.count("retry_memory") == 2


def test_out_of_memory_three_times_reports_memory(monkeypatch):
    torch = _oom_torch()
    monkeypatch.setitem(sys.modules, "torch", torch)
    monkeypatch.setattr(engine, "available_ram", lambda: None)
    monkeypatch.setattr(engine, "emit_status", lambda phase: None)

    class Pipe:
        vae = SimpleNamespace(enable_tiling=lambda: None, to=lambda **k: None)
        components = {}
        from_pretrained = classmethod(lambda cls, folder, **kw: cls())
        set_progress_bar_config = lambda self, **k: None
        enable_model_cpu_offload = enable_sequential_cpu_offload = lambda self: None

        def __call__(self, **kwargs):
            raise torch.cuda.OutOfMemoryError("CUDA out of memory")

    params = {"steps": 4, "cfg": 1, "width": 1024, "height": 1024, "seed": 1}
    with pytest.raises(engine.Failure) as exc:
        engine.generate_generic(Pipe, "folder", "FluxPipeline", "bf16", {}, 80,
                                {"model": {"id": "x"}, "params": params, "prompt": "p"})
    assert exc.value.report["error"] == "memory"


def test_weights_bigger_than_ram_stop_before_loading(monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "torch", _oom_torch())
    (tmp_path / "transformer").mkdir()
    (tmp_path / "transformer" / "w.safetensors").write_bytes(b"0" * 2048)
    monkeypatch.setattr(engine, "available_ram", lambda: 1024)

    class Pipe:
        @classmethod
        def from_pretrained(cls, *a, **k):
            raise AssertionError("não deveria carregar")

    with pytest.raises(engine.Failure) as exc:
        engine.generate_generic(Pipe, tmp_path, "WanPipeline", "bf16", {}, 80,
                                {"model": {"id": "x"}, "params": {}, "prompt": "p"})
    assert exc.value.report["error"] == "ram"


def test_classify_separates_vm_ram_from_gpu_memory():
    assert engine.classify("RuntimeError: DefaultCPUAllocator: can't allocate memory", "x") == "ram"
    assert engine.classify("OSError: [Errno 12] Cannot allocate memory", "x") == "ram"
    assert engine.classify("torch.OutOfMemoryError: CUDA out of memory", "x") == "memory"


@pytest.mark.parametrize("kind,frames,expected", [("WanPipeline", 81, 45), ("LTXPipeline", 161, 89),
                                                   ("CogVideoXPipeline", 49, 25)])
def test_fewer_frames_keeps_model_frame_rule(kind, frames, expected):
    assert engine.fewer_frames(kind, frames) == expected


def test_generation_progress_shows_step_and_percent():
    from aihub.media import generation_reporter
    progress = {"cancelled": False}
    on_line = generation_reporter(progress, "Gerando vídeo com Wan")
    on_line('STUDIO_PROGRESS:{"phase": "generate", "step": 15, "total": 30}')
    assert progress["percent"] == 50 and "passo 15 de 30 (50%)" in progress["detail"]
    on_line('STUDIO_PROGRESS:{"phase": "retry_memory"}')
    assert "economia de memória" in progress["detail"]
    on_line("lixo")
