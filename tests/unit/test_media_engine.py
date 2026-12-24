"""Contratos da instalação remota. Não baixa pesos nem solicita GPU."""
import json
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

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


def test_remote_time_limit_respects_the_lease():
    limits = []

    def remote(name, code, timeout, on_line=None):
        limits.append(timeout)
        return True, 'STUDIO_MEDIA:{"ready":true}', ""

    sup = SimpleNamespace(settings=SimpleNamespace(root_dir=Path(__file__).parents[2]),
                          colab=SimpleNamespace(exec_inline_python=remote), _update_progress=lambda **k: None)
    deadline = (utc_now() + timedelta(minutes=30)).isoformat()
    invoke(sup, "test", {}, deadline)
    invoke(sup, "test", {}, deadline, prompt="test")
    assert limits == [1215, 1215]
    with pytest.raises(RuntimeError, match="Tempo restante"):
        invoke(sup, "test", {}, (utc_now()+timedelta(seconds=45)).isoformat())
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
            return SimpleNamespace(name="output")

    monkeypatch.setitem(sys.modules, "torch", _fake_torch())
    monkeypatch.setattr(engine, "reference_image", lambda data, size: ("IMG", size))
    if model.get("audio"):
        # O texto chega codificado por outro processo; aqui basta ver qual pedido foi enviado.
        monkeypatch.setattr(engine, "encoded_text", lambda job: {"prompt": job["prompt"]})
        monkeypatch.setattr(engine, "quantized_ltx2", lambda *a: {})
        monkeypatch.setattr(engine, "audio_arguments", dict)
        monkeypatch.setattr(engine, "available_ram", lambda: None)
        Pipe.vocoder = SimpleNamespace(config=SimpleNamespace(output_sampling_rate=48000))
    job = dict(model=model, params=params, prompt="praia", reference=png, strength=strength, reference_mode=mode)
    job["prompt"] = engine.reference_prompt(model["pipeline"], mode, job["prompt"])
    assert engine.generate_generic(Pipe, "folder", model["pipeline"], "bf16", {}, 80, job)[0].name == "output"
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


# --- RAM real, pedido em inglês e pedidos longos ---

def _weights(path, tensors):
    header, offset = {}, 0
    for name, dtype, size in tensors:
        header[name] = {"dtype": dtype, "shape": [size], "data_offsets": [offset, offset + size]}
        offset += size
    raw = json.dumps(header).encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(len(raw).to_bytes(8, "little") + raw + b"\0" * offset)


def test_ram_estimate_counts_fp32_as_16_bits_but_keeps_vae(tmp_path):
    _weights(tmp_path / "transformer/a.safetensors", [("x", "F32", 4000), ("y", "BF16", 1000)])
    _weights(tmp_path / "vae/a.safetensors", [("x", "F32", 400)])
    assert engine.loaded_bytes(tmp_path) == 2000 + 1000 + 400
    # Cabeçalho ilegível: usa o tamanho do arquivo, sem inventar economia.
    (tmp_path / "vae/b.safetensors").write_bytes(b"\xff" * 100)
    assert engine.loaded_bytes(tmp_path) == 3400 + 100


def test_negative_prompt_and_guidance_follow_the_pipeline():
    p = dict(width=1024, height=1024, steps=30, cfg=1, seed=1)
    qwen = engine.options("QwenImage21Pipeline", p, "ruim")
    assert qwen["true_cfg_scale"] == 1 and "negative_prompt" not in qwen
    assert engine.options("QwenImagePipeline", {**p, "cfg": 4})["negative_prompt"] == " "
    assert engine.options("StableDiffusionXLPipeline", {**p, "cfg": 6}, "ruim")["negative_prompt"] == "ruim"
    assert "negative_prompt" not in engine.options("Flux2KleinPipeline", {**p, "cfg": 4}, "ruim")
    assert "negative_prompt" not in engine.options("HunyuanVideo15Pipeline", {**p, "frames": 33, "fps": 24}, "ruim")


@pytest.mark.parametrize("text, expected", [
    ("Três gatos laranja sentados em um sofá azul", True),
    ("uma mulher de jaqueta vermelha na chuva", True),
    ("tres gatos en un sofá azul", True),
    ("Three orange cats sitting on a blue sofa", False),
    ('A wooden sign with the text "PADARIA DO ZÉ" in front of the house', False),
    ("portrait, 85mm, cinematic lighting", False),
])
def test_only_translates_portuguese_or_spanish(text, expected):
    assert engine.needs_translation(text) is expected


def test_translation_keeps_quoted_text():
    seen = []

    def run(parts):
        seen.extend(parts)
        return [p.replace("Uma placa com", "A sign with").replace("Fundo branco", "White background") for p in parts]

    assert engine.translate('Uma placa com "PADARIA DO ZÉ". Fundo branco.', run) == \
        'A sign with "PADARIA DO ZÉ". White background.'
    assert all("PADARIA" not in part for part in seen)
    assert engine.translate('Uma placa com "OI"', lambda parts: ["A sign"]) == 'A sign, with the text "OI"'


def test_failed_translation_keeps_the_original(monkeypatch):
    monkeypatch.setitem(sys.modules, "transformers", None)
    assert engine.english_prompt("uma mulher de jaqueta na chuva") == "uma mulher de jaqueta na chuva"


def test_long_prompts_are_split_instead_of_cut():
    blocks = engine.token_chunks(list(range(100)), 900, 901)
    assert [len(b) for b in blocks] == [77, 77]
    assert blocks[0][1:76] == list(range(75)) and blocks[1][1:26] == list(range(75, 100))
    assert len(engine.token_chunks([], 900, 901, 2)) == 2


def test_adult_terms_do_not_become_girl_or_boy():
    from aihub.content_guard import check_prompt

    assert engine.adult_terms("Uma moça jovem de jaqueta") == "Uma mulher jovem de jaqueta"
    assert engine.adult_terms("Duas moças e dois rapazes") == "Duas mulheres e dois homens"
    assert engine.adult_terms("garotas jovens na praia") == "mulheres jovens na praia"
    assert engine.adult_terms("Uma jovem de 25 anos") == "Uma mulher jovem de 25 anos"
    assert engine.adult_terms("Um jovem, de terno") == "Um homem jovem, de terno"
    assert engine.adult_terms("uma jovem mulher") == "uma jovem mulher"
    # Idade menor nunca é trocada, e a trava continua valendo.
    minor = "uma moça de 15 anos"
    assert engine.adult_terms(minor) == minor
    assert check_prompt(minor, adult_model=True)


def test_sentencepiece_works_with_colab_protobuf():
    # A 0.2.3 recusa o protobuf do Colab, e o T5 do LTX-Video e do CogVideoX não abre.
    assert "sentencepiece==0.2.1" in engine.PACKAGES


def test_quantized_transformer_replaces_the_specialists(monkeypatch, tmp_path):
    model = _catalog()["Phr00t/WAN2.2-14B-Rapid-AllInOne"]
    item = model["transformer_file"]
    assert model["adult"] and not model.get("reference")
    blob = tmp_path / item["sha256"]
    blob.write_bytes(b"")
    calls = {}

    class Core:
        @classmethod
        def from_single_file(cls, path, **kw):
            calls["core"] = (path, kw)
            return "CORE"

    class Pipe:
        vae = SimpleNamespace(enable_tiling=lambda: None, to=lambda **k: None)
        # Um GGUF de 14B passaria do limite do offload por camada, que ele não aceita.
        components = {"transformer": SimpleNamespace(num_parameters=lambda: 14_000_000_000)}

        @classmethod
        def from_pretrained(cls, folder, **kw):
            calls["pipe"] = kw
            return cls()

        def set_progress_bar_config(self, **k):
            pass

        def enable_model_cpu_offload(self):
            calls["offload"] = True

        def __call__(self, **kwargs):
            calls["call"] = kwargs
            return "output"

    monkeypatch.setitem(sys.modules, "torch", _fake_torch())
    monkeypatch.setitem(sys.modules, "diffusers", SimpleNamespace(
        WanTransformer3DModel=Core, GGUFQuantizationConfig=lambda **k: k,
        FlowMatchEulerDiscreteScheduler=lambda shift: ("euler", shift)))
    monkeypatch.setattr(engine, "single_file", lambda m: blob)
    job = dict(model=model, params=model["defaults"], prompt="corredor escuro")
    assert engine.generate_generic(Pipe, tmp_path, "WanPipeline", "bf16", {}, 22, job)[0] == "output"
    assert calls["pipe"]["transformer"] == "CORE" and calls["pipe"]["transformer_2"] is None
    assert calls["pipe"]["boundary_ratio"] is None and calls["offload"]
    assert calls["call"]["num_inference_steps"] == 4 and calls["call"]["guidance_scale"] == 1


def test_single_file_checks_size_and_hash(monkeypatch, tmp_path):
    import hashlib
    item = {"repo": "a/b", "file": "x.gguf", "revision": "r", "bytes": 3, "sha256": hashlib.sha256(b"123").hexdigest()}
    # O nome do arquivo no cache não importa: o Hub já mudou a organização das pastas.
    path = tmp_path / "qualquer-nome"
    monkeypatch.setitem(sys.modules, "huggingface_hub", SimpleNamespace(hf_hub_download=lambda *a, **k: str(path)))
    path.write_bytes(b"123")
    assert engine.single_file({"transformer_file": item}, local=False) == path
    assert engine.single_file({"transformer_file": item}) == path
    path.write_bytes(b"124")
    with pytest.raises(engine.Failure):
        engine.single_file({"transformer_file": item}, local=False)
    path.write_bytes(b"1234")
    with pytest.raises(engine.Failure):
        engine.single_file({"transformer_file": item})


def test_distilled_ltx_uses_the_fixed_schedule(monkeypatch, tmp_path):
    from aihub.media import parameters

    model = _catalog()["Lightricks/LTX-Video-0.9.8-13B-distilled"]
    params, calls = parameters(model, {}), {}
    with pytest.raises(ValueError):
        parameters(model, {"frames": 81 + 4})

    class Pipe:
        vae = SimpleNamespace(enable_tiling=lambda: None)
        components = {"transformer": SimpleNamespace(num_parameters=lambda: 13_000_000_000)}

        @classmethod
        def from_pretrained(cls, folder, **kw):
            return cls()

        def set_progress_bar_config(self, **k):
            pass

        def enable_sequential_cpu_offload(self):
            calls["sequential"] = True

        def __call__(self, **kwargs):
            calls["call"] = kwargs
            return "output"

    monkeypatch.setitem(sys.modules, "torch", _fake_torch())
    job = dict(model=model, params=params, prompt="coffee")
    assert engine.generate_generic(Pipe, tmp_path, model["pipeline"], "bf16", {}, 22, job)[0] == "output"
    call = calls["call"]
    assert calls["sequential"] and "num_inference_steps" not in call and len(call["timesteps"]) == params["steps"]
    assert call["frame_rate"] == 24 and call["num_frames"] == 97 and call["decode_timestep"] == .05
    assert engine.fixed_arguments({"fixed_arguments": {"output_type": "x", "timesteps": [1]}}) == {"timesteps": [1]}


def test_repeated_weights_count_once(tmp_path, monkeypatch):
    blob = tmp_path / "blob"
    blob.write_bytes(b"x" * 100)
    for part in ("transformer", "vae/transformer"):
        (tmp_path / "s" / part).mkdir(parents=True)
        (tmp_path / "s" / part / "a.safetensors").write_bytes(b"x" * 100)
    (tmp_path / "s" / "vae" / "b.safetensors").write_bytes(b"y" * 7)
    assert engine.weights_bytes(tmp_path / "s") == 207
    # No cache do Hub as duas pastas apontam para o mesmo arquivo.
    real = Path.resolve
    monkeypatch.setattr(Path, "resolve", lambda self, *a, **k: blob if self.name == "a.safetensors" else real(self, *a, **k))
    assert engine.weights_bytes(tmp_path / "s") == engine.loaded_bytes(tmp_path / "s") == 107


@pytest.mark.parametrize("frames,expected", [(97, 1), (241, 1), (257, 1), (361, 2), (481, 2), (721, 3)])
def test_long_video_is_split_in_valid_segments(frames, expected):
    count, length = engine.segment_plan(frames, 257, 8)
    assert count == expected and length <= 257 and (length - 1) % 8 == 0
    if count > 1:
        assert length + (count - 1) * (length - engine.OVERLAP) >= frames
    assert engine.segment_plan(frames, None, 8) == (1, frames)


def test_long_video_continues_from_the_last_frames(monkeypatch):
    calls = []

    class Pipe:
        def __call__(self, generator, **kw):
            engine.StepBar([1, 2])
            start = 100 * len(calls)
            calls.append(kw)
            return SimpleNamespace(frames=[list(range(start, start + kw["num_frames"]))])

    status = []
    monkeypatch.setattr(engine, "emit_status", lambda phase, **data: status.append((data["step"], data["total"])))
    monkeypatch.setitem(sys.modules, "torch", _fake_torch())
    monkeypatch.setattr(engine, "video_condition", lambda frames: frames)
    clip = engine.generate_long(Pipe(), {"prompt": "x"}, {"num_frames": 60, "image": "IMG"}, 42, 2, 41).frames[0]
    assert len(clip) == 60
    assert calls[0]["image"] == "IMG" and "conditions" not in calls[0]
    assert "image" not in calls[1] and calls[1]["conditions"] == [list(range(24, 41))]
    assert clip[41] == 117  # Os quadros repetidos não aparecem duas vezes.
    assert status == [(0, 4), (2, 4)] and engine.StepBar.part == (0, 1)


def test_drop_other_models_frees_shared_files(tmp_path, monkeypatch):
    shared = tmp_path / "blobs" / "ab"
    shared.mkdir(parents=True)
    for name in ("mine", "other"):
        (shared / name).write_bytes(b"x" * 50)
        (tmp_path / f"models--{name}" / "blobs").mkdir(parents=True)
        (tmp_path / f"models--{name}" / "blobs" / "link").write_bytes(b"")
    # Links simbólicos exigem privilégio no Windows: simula os dois.
    real = Path.resolve
    monkeypatch.setattr(Path, "is_symlink", lambda self: self.name == "link")
    monkeypatch.setattr(Path, "resolve", lambda self, *a, **k: shared / self.parent.parent.name[8:]
                        if self.name == "link" else real(self, *a, **k))
    engine.drop_other_models(tmp_path, {"models--mine"})
    assert (shared / "mine").is_file() and not (shared / "other").exists()
    assert (tmp_path / "models--mine").is_dir() and not (tmp_path / "models--other").exists()


@pytest.mark.parametrize("model_id", [m for m, v in _catalog().items() if v["category"] == "Vídeo"])
def test_every_offered_duration_is_accepted(model_id):
    from aihub.media import frames_for, parameters

    model = _catalog()[model_id]
    fps, seconds = model["defaults"]["fps"], model["durations"]
    assert seconds == sorted(seconds)
    for value in seconds:
        frames = frames_for(model, value, fps)
        assert parameters(model, {"frames": frames})["frames"] == frames and abs(frames / fps - value) < .5
    assert model["defaults"]["frames"] in [frames_for(model, s, fps) for s in seconds]
    with pytest.raises(ValueError):
        parameters(model, {"frames": frames_for(model, seconds[-1], fps) + 8})


@pytest.mark.parametrize("side,blocks", [(1024, []), (2048, ["tiling"])])
def test_images_are_decoded_whole_when_they_fit(monkeypatch, side, blocks):
    """Decodificar em blocos deixava emendas verticais no fundo das imagens."""
    monkeypatch.setitem(sys.modules, "torch", _oom_torch())
    monkeypatch.setattr(engine, "available_ram", lambda: None)
    events = []

    class Pipe:
        vae = SimpleNamespace(enable_tiling=lambda: events.append("tiling"))
        components = {}

        @classmethod
        def from_pretrained(cls, folder, **kw):
            return cls()

        def set_progress_bar_config(self, **k):
            pass

        def enable_model_cpu_offload(self):
            pass

        def __call__(self, **kwargs):
            return "imagem"

    params = {"steps": 8, "cfg": 1, "width": side, "height": side, "seed": 1}
    engine.generate_generic(Pipe, "folder", "QwenImage21Pipeline", "bf16", {}, 80,
                            {"model": {"id": "m", "category": "Imagem"}, "params": params, "prompt": "mar"})
    assert events == blocks


def test_ltx23_uses_encoded_text_and_returns_sound(monkeypatch):
    model = _catalog()["Lightricks/LTX-2.3"]
    assert model["audio"] and model["transformer_file"]["sha256"] and not model.get("gated")
    torch = _oom_torch()
    monkeypatch.setitem(sys.modules, "torch", torch)
    monkeypatch.setattr(engine, "available_ram", lambda: 40 * 1024**3)
    monkeypatch.setattr(engine, "loaded_bytes", lambda folder: 8 * 1024**3)
    monkeypatch.setattr(engine, "encoded_text", lambda job: {"prompt_embeds": "E", "prompt_attention_mask": "M"})
    monkeypatch.setattr(engine, "quantized_ltx2", lambda *a: {"transformer": "gguf", "text_encoder": None})
    monkeypatch.setattr(engine, "audio_arguments", lambda: {"num_inference_steps": 8, "guidance_scale": 1.0})
    calls = {}

    class Pipe:
        vae = SimpleNamespace(enable_tiling=lambda: None)
        vocoder = SimpleNamespace(config=SimpleNamespace(output_sampling_rate=48000))
        components = {}

        @classmethod
        def from_pretrained(cls, folder, **kw):
            calls["load"] = kw
            return cls()

        def enable_model_cpu_offload(self):
            pass

        def __call__(self, **kw):
            calls["run"] = kw
            return SimpleNamespace(frames=[["q"]], audio=["som"])

    params = {**model["defaults"], "frames": 121}
    out, _, degraded = engine.generate_generic(Pipe, "folder", "LTX2Pipeline", "fp16", {}, 20,
                                               {"model": model, "params": params, "prompt": "mar", "source": ""})
    run = calls["run"]
    assert run["prompt_embeds"] == "E" and "prompt" not in run and run["num_frames"] == 121 and run["frame_rate"] == 24
    assert calls["load"]["text_encoder"] is None and calls["load"]["dtype"] == torch.bfloat16
    assert out.sample_rate == 48000 and not degraded


def test_text_process_error_reaches_the_user(monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "torch", _fake_torch())
    code = "import sys; sys.stdin.read(); print('STUDIO_PROGRESS:{}'); print('STUDIO_MEDIA:{\"error\": \"memory\"}')"
    job = {"model": {"id": "m"}, "prompt": "mar", "timeout": 5, "source": code}
    with pytest.raises(engine.Failure) as caught:
        engine.encoded_text(job)
    assert caught.value.report["error"] == "memory"


def test_quiet_sound_gets_louder_without_clipping():
    class Wave(float):
        abs = max = lambda self: self

        def __mul__(self, gain):
            return Wave(float(self) * gain)

    assert engine.louder(Wave(.1)) == pytest.approx(.4)
    assert engine.louder(Wave(.6)) == pytest.approx(.9)
    assert engine.louder(Wave(.95)) == .95 and engine.louder(Wave(0)) == 0


@pytest.mark.parametrize("model_id", list(_catalog()))
def test_every_quick_choice_is_accepted(model_id):
    from aihub.media import frames_for, parameters

    model = _catalog()[model_id]
    quick, defaults = model["quick"], model["defaults"]
    sizes = [size for tier in quick["sizes"].values() for size in tier]
    assert [defaults["width"], defaults["height"]] in quick["sizes"]["padrao"]
    assert len({len(tier) for tier in quick["sizes"].values()}) == 1  # Mesmos formatos em todos os tamanhos.
    assert defaults["steps"] in quick["steps"] and defaults.get("fps") in quick.get("fps", [None])
    for steps, tier in quick["quality"].values():
        assert steps in quick["steps"] and tier in quick["sizes"]
    for width, height in sizes:
        for steps in quick["steps"]:
            assert parameters(model, {"width": width, "height": height, "steps": steps})
    for fps in quick.get("fps", []):
        limit = frames_for(model, model["durations"][-1], defaults["fps"])
        frames = [frames_for(model, s, fps) for s in model["durations"]]
        for value in [f for f in frames if f <= limit]:
            assert parameters(model, {"fps": fps, "frames": value})
