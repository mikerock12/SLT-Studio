"""Worker de uma tarefa do Studio, executado em subprocesso na VM já autorizada."""
import hashlib
import json
import os
import re
import site
import sysconfig
import time
import shutil
import subprocess
import sys
from pathlib import Path

# Reutiliza o PyTorch CUDA do runtime. O ambiente auxiliar nunca precisa de ensurepip.
PACKAGES = [
    "diffusers==0.43.0", "transformers==5.27.1", "accelerate==1.16.0",
    "huggingface-hub==2.7.0", "tokenizers==0.23.3", "safetensors==0.8.0",
    "sentencepiece==0.2.3", "ftfy==6.3.1",
]
VIDEO_PACKAGES = ["imageio==2.38.2", "imageio-ffmpeg==0.8.2"]
ENV = Path("/content/.studio-media-121")
PYTHON = ENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
MAX_SIZE = 48 * 1024**2


class Failure(Exception):
    def __init__(self, reason, **details):
        super().__init__(reason)
        self.report = {"error": reason, **details}


def classify(message, default):
    text = message.lower()
    if "no space left" in text or "disk quota" in text:
        return "disk"
    if "cannot allocate memory" in text or "defaultcpuallocator" in text:
        return "ram"
    if "out of memory" in text:
        return "memory"
    if any(x in text for x in ("401 client error", "403 forbidden", "gated repo", "unauthorized")):
        return "access"
    if "resolutionimpossible" in text or "conflicting dependencies" in text:
        return "conflict"
    if "no matching distribution" in text or "could not find a version" in text:
        return "distribution"
    if any(x in text for x in ("connection error", "connectionerror", "timed out", "connection refused", "429 too many", "temporary failure")):
        return "network"
    return default


def command(args, stage, deadline, **kwargs):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise Failure("timeout", stage=stage)
    try:
        proc = subprocess.run(args, timeout=remaining, capture_output=True, **kwargs)
    except subprocess.TimeoutExpired:
        raise Failure("timeout", stage=stage) from None
    if proc.returncode:
        # Nunca exponha argumentos, prompt, URLs de download ou a saída bruta de pip.
        reason = "memory" if proc.returncode in (-9, 137) else classify(
            (proc.stderr + proc.stdout).decode(errors="replace"), stage)
        raise Failure(reason, stage=stage, code=proc.returncode)
    return proc.stdout


class Progress:
    """Mede bytes reais a cada 2 s e imprime STUDIO_PROGRESS para o Studio no PC."""

    def __init__(self, interval=2.0, emit=None):
        import threading
        self.interval = interval
        self.emit = emit or (lambda data: print("STUDIO_PROGRESS:" + json.dumps(data), flush=True))
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.thread = None
        self.phase = None

    def start(self, phase, total, counter):
        import threading
        self.stop()
        self.phase, self.total, self.counter = phase, int(total), counter
        self.stop_event = threading.Event()
        self.started = time.monotonic()
        self.samples = [(self.started, 0)]
        self.report()
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def _loop(self):
        while not self.stop_event.wait(self.interval):
            self.report()

    def report(self, final=False):
        with self.lock:
            if self.phase is None:
                return
            try:
                done = max(0, int(self.counter()))
            except Exception:
                return
            now = time.monotonic()
            self.samples = [x for x in self.samples if now - x[0] <= 20] + [(now, done)]
            t0, d0 = self.samples[0]
            # Média móvel de ~20 s: estável, mas acompanha quedas de velocidade.
            speed = (done - d0) / (now - t0) if now - t0 >= 1 else 0.0
            total = max(self.total, done)
            eta = int((total - done) / speed) if speed > 0 and not final else None
            self.emit({"phase": self.phase, "done": done, "total": total, "speed": round(speed),
                       "eta": eta, "final": final})

    def stop(self):
        if self.thread:
            self.stop_event.set()
            self.thread.join(timeout=5)
            self.thread = None
        if self.phase is not None:
            self.report(final=True)
        self.phase = None


PROGRESS = Progress()


def emit_status(phase, **data):
    print("STUDIO_PROGRESS:" + json.dumps({"phase": phase, **data}), flush=True)


def machine_usage():
    """Uso real da GPU e da RAM da VM, lido só enquanto um pedido está em execução."""
    usage = {}
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=utilization.gpu,memory.used,memory.total",
                              "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=5).stdout
        util, used, total = (int(float(x)) for x in out.splitlines()[0].split(","))
        usage.update(gpu=util, vram_used=used, vram_total=total)
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        pass
    try:
        info = dict(line.split(":", 1) for line in Path("/proc/meminfo").read_text().splitlines())
        total, free = (int(info[k].split()[0]) // 1024 for k in ("MemTotal", "MemAvailable"))
        usage.update(ram_used=total - free, ram_total=total)
    except (OSError, KeyError, ValueError):
        pass
    return usage


class LoadProgress:
    """Bytes de pesos já carregados. Emite no máximo uma linha por segundo."""

    def __init__(self, total, phase="load"):
        self.total, self.phase, self.done, self.last = int(total), phase, 0, 0.0

    def part(self, name):
        self.name = name
        self.emit()

    def add(self, size):
        self.done += int(size)
        if time.monotonic() - self.last >= 1:
            self.emit()

    def emit(self):
        self.last = time.monotonic()
        emit_status(self.phase, done=min(self.done, self.total), total=self.total, part=self.name)


class StepBar:
    """Substitui a barra do Diffusers: informa os passos que o pipeline realmente vai executar."""

    def __init__(self, iterable=None, total=None):
        self.iterable = iterable
        self.total = int(total if total is not None else len(iterable))
        self.step = 0
        emit_status("generate", step=0, total=self.total)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def __iter__(self):
        for item in self.iterable:
            yield item
            self.update()

    def update(self, n=1):
        self.step += n
        emit_status("generate", step=min(self.step, self.total), total=self.total)

    def close(self):
        pass

    set_postfix = set_description = lambda self, *a, **k: None


def announce(owner, name, phase):
    """Avisa a etapa quando o pipeline chama este método de verdade."""
    method = getattr(owner, name, None)
    if not callable(method):
        return

    def wrapped(*args, **kwargs):
        emit_status(phase)
        return method(*args, **kwargs)

    try:
        setattr(owner, name, wrapped)
    except Exception:
        pass  # Sem o aviso, a etapa anterior continua sendo mostrada.


def track_pipeline(pipe):
    announce(pipe, "encode_prompt", "text")
    announce(getattr(pipe, "vae", None), "encode", "reference")
    announce(getattr(pipe, "vae", None), "decode", "decode")
    try:
        pipe.progress_bar = StepBar
    except Exception:
        pass


def load_pipeline(cls, folder, **kw):
    """from_pretrained com bytes reais: soma cada componente assim que termina de carregar."""
    try:
        from diffusers.pipelines import pipeline_utils
        original = pipeline_utils.load_sub_model
    except (ImportError, AttributeError):
        emit_status("load")
        return cls.from_pretrained(folder, **kw)
    progress = LoadProgress(weights_bytes(folder))
    progress.part("")

    def counted(*args, **kwargs):
        name = str(kwargs.get("name", ""))
        size = weights_bytes(Path(folder) / name) if name else 0
        if size:
            progress.part(name)
        model = original(*args, **kwargs)
        progress.add(size)
        return model

    pipeline_utils.load_sub_model = counted
    try:
        pipe = cls.from_pretrained(folder, **kw)
    finally:
        pipeline_utils.load_sub_model = original
    progress.emit()
    return pipe


def tree_bytes(folder):
    """Bytes em arquivos regulares (inclui .incomplete e .part), ignorando links do snapshot."""
    total = 0
    for root, _, names in os.walk(folder):
        for name in names:
            try:
                st = os.lstat(os.path.join(root, name))
            except OSError:
                continue
            if not os.path.islink(os.path.join(root, name)):
                total += st.st_size
    return total


def stream_command(args, stage, deadline, data, beat=3.0):
    """Executa o worker interno repassando linhas de progresso assim que aparecem.

    O sinal de vida sai deste processo, que não depende do Python ocupado do worker.
    """
    import threading
    lock, finished = threading.Lock(), threading.Event()

    def forward(line):
        with lock:
            sys.stdout.write(line)
            sys.stdout.flush()

    def heartbeat(proc):
        while not finished.wait(beat):
            if proc.poll() is None:
                forward("STUDIO_PROGRESS:" + json.dumps({"phase": "beat", **machine_usage()}) + "\n")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise Failure("timeout", stage=stage)
    out, err = [], []
    with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
        def pump():
            for line in proc.stdout:
                out.append(line)
                if line.startswith(b"STUDIO_PROGRESS:"):
                    forward(line.decode(errors="replace"))
        reader = threading.Thread(target=pump, daemon=True)
        drain = threading.Thread(target=lambda: err.append(proc.stderr.read()), daemon=True)
        reader.start()
        drain.start()
        threading.Thread(target=heartbeat, args=(proc,), daemon=True).start()
        try:
            proc.stdin.write(data)
            proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            raise Failure("timeout", stage=stage) from None
        finally:
            finished.set()
        reader.join(timeout=5)
        drain.join(timeout=5)
    stdout, stderr = b"".join(out), b"".join(err)
    if proc.returncode:
        reason = "memory" if proc.returncode in (-9, 137) else classify(
            (stderr + stdout).decode(errors="replace"), stage)
        raise Failure(reason, stage=stage, code=proc.returncode)
    return stdout


def prepare(video, deadline):
    packages = PACKAGES + (VIDEO_PACKAGES if video else [])
    marker = ENV / "versions"
    stamp = "\n".join(packages)
    if PYTHON.is_file() and marker.is_file() and marker.read_text() == stamp:
        return
    marker.unlink(missing_ok=True)
    emit_status("install")
    if shutil.disk_usage(ENV.parent).free < 2 * 1024**3:
        raise Failure("disk")
    command([sys.executable, "-m", "venv", "--without-pip", "--system-site-packages", str(ENV)],
            "venv", deadline)
    # Alguns runtimes já executam dentro de outro ambiente virtual. Preserve seus
    # pacotes CUDA sem substituir, baixar ou atualizar o torch do Colab.
    if sys.prefix != sys.base_prefix:
        target = Path(sysconfig.get_path("purelib", vars={"base": str(ENV), "platbase": str(ENV)}))
        if not target.is_relative_to(ENV):
            raise Failure("venv")
        target.mkdir(exist_ok=True, parents=True)
        inherited = [s for s in site.getsitepackages() if Path(s).is_dir()]
        (target / "studio-runtime.pth").write_text("\n".join(inherited) + "\n", encoding="utf-8")
    from importlib.metadata import version
    torch_version = version("torch")
    command([sys.executable, "-m", "pip", "--python", str(PYTHON), "install", "--quiet",
             "--no-input", "--disable-pip-version-check", "--no-cache-dir", "--retries", "2",
             "--timeout", "60", "torch==" + torch_version, *packages], "pip", deadline)
    marker.write_text(stamp)


def options(kind, p):
    kwargs = dict(width=p["width"], height=p["height"], num_inference_steps=p["steps"])
    if kind.startswith("Qwen"):
        kwargs.update(true_cfg_scale=p["cfg"], negative_prompt=" ")
    elif kind != "HunyuanVideo15Pipeline":
        kwargs["guidance_scale"] = p["cfg"]
    if "frames" in p:
        kwargs.update(num_frames=p["frames"], output_type="pil")
    if kind == "LTXPipeline":
        kwargs["frame_rate"] = p["fps"]
    return kwargs


# CLIP do SDXL trunca em 77 tokens: a instrução tomaria o lugar do pedido.
REFERENCE_HINTS = {
    "preserve": ("Keep the same person or main subject from the reference image, with the same identity, "
                 "face and distinctive features. Change only what this request describes: "),
    "reinterpret": ("Use the person or image from the reference as inspiration for a new composition, pose "
                    "and framing, in the same setting or a different one as this request describes: "),
}


def reference_prompt(kind, mode, prompt):
    if kind == "StableDiffusionXLPipeline" or mode not in REFERENCE_HINTS:
        return prompt
    return REFERENCE_HINTS[mode] + prompt


def reference_kwargs(model, job, size):
    """Argumentos extras do pipeline de referência. Sem referência, nenhum."""
    ref = model.get("reference")
    if not job.get("reference") or not ref:
        return {}
    extra = {"image": reference_image(job["reference"], size)}
    if ref.get("strength"):
        extra["strength"] = job["strength"]
    return extra


def available_ram():
    """RAM livre da VM em bytes (MemAvailable), ou None fora do Linux."""
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) * 1024
    except OSError:
        pass
    return None


def weights_bytes(folder):
    """Bytes dos .safetensors da revisão (segue os links do snapshot para os blobs)."""
    total = 0
    for path in Path(folder).rglob("*.safetensors"):
        try:
            total += path.stat().st_size
        except OSError:
            pass
    return total


def is_oom(exc):
    import torch
    return isinstance(exc, torch.cuda.OutOfMemoryError) or "out of memory" in str(exc).lower()


def release_gpu():
    import gc
    import torch
    gc.collect()
    if torch.cuda.is_available():
        torch.cuda.empty_cache()
        torch.cuda.ipc_collect()


VALID_FRAMES = {"WanPipeline": 4, "LTXPipeline": 8, "HunyuanVideo15Pipeline": 4, "CogVideoXPipeline": 8}


def fewer_frames(kind, frames):
    """Cerca de 60% dos quadros, respeitando o formato n = k·m + 1 de cada modelo."""
    m = VALID_FRAMES.get(kind, 1)
    target = max(m + 1, int(frames * 0.6))
    return ((target - 1) // m) * m + 1


def smaller_size(value):
    return max(256, int(value * 0.75) // 16 * 16)


def generate_generic(cls, folder, kind, dtype, kw, free, job):
    import torch
    ref = job["model"].get("reference") if job.get("reference") else None
    # Os pesos passam pela RAM da VM antes da GPU. Sem RAM, o processo morre sem aviso (saída 137).
    need, avail = weights_bytes(folder), available_ram()
    if avail is not None and need > avail * 0.95:
        raise Failure("ram", need_gib=round(need / 1024**3, 1), free_gib=round(avail / 1024**3, 1))
    pipe = load_pipeline(cls, folder, dtype=dtype, local_files_only=True, **kw)
    track_pipeline(pipe)
    if hasattr(pipe.vae, "enable_tiling"):
        pipe.vae.enable_tiling()
    if kind == "WanPipeline":
        pipe.vae.to(dtype=torch.float32)
    if kind == "HunyuanVideo15Pipeline":
        pipe.guider = pipe.guider.new(guidance_scale=job["params"]["cfg"])
    emit_status("place")
    # Pesos grandes precisam de offload por camada. O processo libera a GPU ao sair.
    largest = max((m.num_parameters() for m in pipe.components.values()
                   if hasattr(m, "num_parameters")), default=0)
    sequential = largest * 2 > (free - 5) * 1024**3
    if sequential:
        pipe.enable_sequential_cpu_offload()
    else:
        pipe.enable_model_cpu_offload()
    p = dict(job["params"])
    degraded = []
    # Escada contra falta de VRAM: 1) como pedido; 2) offload por camada e fatiamento;
    # 3) menos quadros (vídeo) ou resolução 25% menor (imagem). Cada mudança é avisada.
    for attempt in range(3):
        generator = torch.Generator(device="cpu").manual_seed(p["seed"])
        args = options(kind, p)
        args.update(reference_kwargs(job["model"], job, (p["width"], p["height"])))
        if ref and ref["pipeline"] == "StableDiffusionXLImg2ImgPipeline":
            # O img2img do SDXL usa o tamanho da imagem, já ajustada a largura × altura.
            args.pop("width")
            args.pop("height")
        try:
            with torch.inference_mode():
                output = pipe(prompt=job["prompt"], generator=generator, **args)
            return output, p, degraded
        except Exception as exc:
            if not is_oom(exc):
                raise
            if attempt == 2:
                release_gpu()
                raise Failure("memory", degraded=degraded) from None
        release_gpu()
        emit_status("retry_memory")
        if attempt == 0:
            if not sequential:
                if hasattr(pipe, "remove_all_hooks"):
                    pipe.remove_all_hooks()
                pipe.enable_sequential_cpu_offload()
                sequential = True
            for name in ("enable_attention_slicing",):
                if hasattr(pipe, name):
                    getattr(pipe, name)()
            if hasattr(pipe.vae, "enable_slicing"):
                pipe.vae.enable_slicing()
            degraded.append("economia de memória")
        elif "frames" in p and p["frames"] > VALID_FRAMES.get(kind, 1) + 1:
            p["frames"] = fewer_frames(kind, p["frames"])
            degraded.append(f"{p['frames']} quadros")
        else:
            p["width"], p["height"] = smaller_size(p["width"]), smaller_size(p["height"])
            degraded.append(f"{p['width']}×{p['height']}")
    raise Failure("memory")


def z_transformer(folder, device, dtype):
    """A revisão fixada tem 24,6 GB em FP32. Converta um tensor por vez."""
    from accelerate import init_empty_weights
    from diffusers import ZImageTransformer2DModel
    from safetensors import safe_open

    with init_empty_weights():
        core = ZImageTransformer2DModel.from_config(ZImageTransformer2DModel.load_config(folder))
    state = {}
    progress = LoadProgress(weights_bytes(folder))
    progress.part("transformer")
    for shard in sorted(folder.glob("diffusion_pytorch_model*.safetensors")):
        with safe_open(str(shard), framework="pt", device="cpu") as source:
            for key in source.keys():
                tensor = source.get_tensor(key)
                state[key] = tensor.to(device=device, dtype=dtype)
                progress.add(tensor.numel() * tensor.element_size())
    core.load_state_dict(state, strict=True, assign=True)
    import torch
    if dtype == torch.float16:
        stabilize_z_fp16(core)
    return core.eval()


def stabilize_z_fp16(core):
    """Reduz picos antes da normalização em GPUs sem BF16 nativo."""
    import torch
    from diffusers.models.transformers.transformer_z_image import ZImageTransformerBlock

    with torch.no_grad():
        for block in core.modules():
            if not isinstance(block, ZImageTransformerBlock):
                continue
            # RMSNorm(x/k, eps/k²) = RMSNorm(x, eps). As projeções não têm
            # bias. Escalar o ramo linear antes do produto evita overflow no SiLU.
            block.feed_forward.w3.weight.div_(32)
            block.ffn_norm2.eps /= 32 ** 2
            block.attention.to_out[0].weight.div_(4)
            block.attention_norm2.eps /= 4 ** 2


def reference_image(encoded, size):
    import base64
    import io
    from PIL import Image, ImageOps

    try:
        with Image.open(io.BytesIO(base64.b64decode(encoded, validate=True)), formats=["JPEG", "PNG", "WEBP"]) as img:
            if max(img.size) > 4096 or img.width * img.height > 8_388_608:
                raise ValueError()
            return ImageOps.fit(ImageOps.exif_transpose(img).convert("RGB"), size, Image.Resampling.LANCZOS)
    except Exception:
        raise Failure("reference") from None


def generate_z(folder, job, device, dtype):
    import gc
    import torch
    from diffusers import AutoencoderKL, FlowMatchEulerDiscreteScheduler, ZImagePipeline, ZImageImg2ImgPipeline
    from diffusers.image_processor import VaeImageProcessor
    from transformers import AutoTokenizer, Qwen3Model

    def release():
        gc.collect()
        if device.type == "cuda":
            torch.cuda.empty_cache()

    p = job["params"]
    ref = job.get("reference")
    emit_status("load_text")
    scheduler = FlowMatchEulerDiscreteScheduler.from_pretrained(folder / "scheduler", local_files_only=True)
    tokenizer = AutoTokenizer.from_pretrained(folder / "tokenizer", local_files_only=True)
    encoder = Qwen3Model.from_pretrained(folder / "text_encoder", dtype=dtype, use_safetensors=True,
                                         device_map={"": str(device)}, local_files_only=True)
    pipe = ZImagePipeline(scheduler=scheduler, vae=None, transformer=None, text_encoder=encoder, tokenizer=tokenizer)
    emit_status("text")
    positive, negative = pipe.encode_prompt(job["prompt"], device=device, do_classifier_free_guidance=p["cfg"] > 0)
    del pipe, encoder, tokenizer
    release()

    # Pré-codifica a referência antes de ocupar a VRAM com o transformer.
    vae = AutoencoderKL.from_pretrained(folder / "vae", dtype=torch.float32, local_files_only=True,
                                        use_safetensors=True).eval()
    vae.enable_tiling()
    scale = 2 ** (len(vae.config.block_out_channels) - 1)
    processor = VaeImageProcessor(vae_scale_factor=scale * 2, vae_latent_channels=vae.config.latent_channels)
    args = options("ZImagePipeline", p)
    if ref:
        emit_status("reference")
        image = reference_image(ref, (p["width"], p["height"]))
        posterior = vae.to(device).encode(processor.preprocess(image).to(device)).latent_dist
        args["image"] = (posterior.mode() - vae.config.shift_factor) * vae.config.scaling_factor
        args["strength"] = job["strength"]
        vae.cpu()
        del posterior
        release()

    pipeline = ZImageImg2ImgPipeline if ref else ZImagePipeline
    pipe = pipeline(scheduler=scheduler, vae=None, text_encoder=None, tokenizer=None,
                    transformer=z_transformer(folder / "transformer", device, dtype))
    pipe.vae_scale_factor = scale
    pipe.image_processor = processor
    pipe.progress_bar = StepBar
    generator = torch.Generator(device="cpu").manual_seed(p["seed"])
    output = pipe(prompt_embeds=positive, negative_prompt_embeds=negative, generator=generator,
                  output_type="latent", **args)
    emit_status("decode")
    del pipe, positive, negative
    release()

    latents = output.images.float() / vae.config.scaling_factor + vae.config.shift_factor
    if not torch.isfinite(latents).all():
        raise Failure("precision")
    pixels = vae.to(device).decode(latents, return_dict=False)[0]
    if not torch.isfinite(pixels).all():
        raise Failure("precision")
    output.images = processor.postprocess(pixels, output_type="pil")
    return output


import threading as _threading
COPIED = [0]
COPIED_LOCK = _threading.Lock()


def copy_weight(source, destination, expected, size):
    """Só publica o arquivo completo, validado contra o SHA-256 da revisão oficial."""
    import uuid

    if source.stat().st_size != size:
        return False
    destination.parent.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(destination.parent).free < size + 512 * 1024**2:
        raise Failure("drive_space")
    tmp = destination.with_name(uuid.uuid4().hex + ".part")
    digest = hashlib.sha256()
    try:
        with source.open("rb") as inp, tmp.open("xb") as out:
            for chunk in iter(lambda: inp.read(8 * 1024**2), b""):
                digest.update(chunk)
                out.write(chunk)
                with COPIED_LOCK:
                    COPIED[0] += len(chunk)
        if digest.hexdigest() != expected:
            return False
        tmp.replace(destination)
        return True
    finally:
        tmp.unlink(missing_ok=True)


DRIVE_MOUNT = Path("/content/drive")


def drive_root():
    # DriveFS pode expor o nome com ou sem espaço. Nunca crie a raiz da conta.
    if not os.path.ismount(DRIVE_MOUNT):
        raise Failure("drive_mount")
    for name in ("MyDrive", "My Drive", "Meu Drive"):
        path = DRIVE_MOUNT / name
        if path.is_dir() and path.resolve().is_relative_to(DRIVE_MOUNT.resolve()):
            return path
    raise Failure("drive_root")


def sync_weights(repo, rev, files, *, restore):
    from huggingface_hub import HfApi, constants
    from huggingface_hub.file_download import repo_folder_name

    root = drive_root()
    cache = root / "SmellsLikeTech-AIHub-Modelos" / "sha256"
    snapshot = Path(constants.HF_HUB_CACHE) / repo_folder_name(repo_id=repo, repo_type="model") / "snapshots" / rev
    info = HfApi().model_info(repo, revision=rev, files_metadata=True)
    if info.sha != rev:
        raise Failure("weights")
    count = 0
    pending = {}
    for entry in info.siblings:
        name = entry.rfilename
        if name not in files or not re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+\.safetensors", name):
            continue
        sha = entry.lfs.sha256 if entry.lfs else ""
        if not re.fullmatch("[0-9a-f]{64}", sha) or not entry.size:
            continue
        local, saved = snapshot / name, cache / (sha + ".safetensors")
        if restore:
            if not local.exists() and saved.is_file():
                pending[name] = (saved, local, sha, entry.size)
        elif local.is_file() and (not files[name] or not saved.exists() or saved.stat().st_size != entry.size):
            pending[name] = (local, saved, sha, entry.size)
    if pending:
        start = COPIED[0]
        PROGRESS.start("drive_restore" if restore else "drive_save",
                       sum(item[3] for item in pending.values()), lambda: COPIED[0] - start)
    try:
        return count + _copy_pending(pending, files, restore)
    finally:
        if pending:
            PROGRESS.stop()


def _copy_pending(pending, files, restore):
    from concurrent.futures import ThreadPoolExecutor
    count = 0
    if pending and not restore:
        for name, item in pending.items():
            if not copy_weight(*item):
                raise Failure("weights")
            count += 1
        return count
    if pending:
        # Duas leituras do Drive por vez. Comece pelos maiores para evitar
        # uma última transferência grande sem outra cópia em paralelo.
        names = sorted(pending, key=lambda name: pending[name][3], reverse=True)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = pool.map(lambda name: copy_weight(*pending[name]), names)
            for name, valid in zip(names, results):
                if valid:
                    count += 1
                else:
                    # Uma cópia danificada será substituída após baixar o original.
                    files[name] = False
    return count


def cached_pipeline(repo, revision):
    from huggingface_hub import hf_hub_download

    # Diffusers baixa só os componentes necessários. snapshot_download sem filtros
    # exige até os artefatos alternativos. Preserve o caminho do link no snapshot.
    index = hf_hub_download(repo, "model_index.json", revision=revision, local_files_only=True)
    return Path(index).parent


def run(job):
    if "prompt" in job:
        emit_status("imports")
    import diffusers
    import torch
    from huggingface_hub import HfApi

    model = job["model"]
    kind = model["pipeline"]
    cls = getattr(diffusers, kind)
    repo = model.get("repo", model["id"])
    rev = model["revision_digest"]
    kw = dict(revision=rev, use_safetensors=True)
    if kind == "StableDiffusionXLPipeline":
        kw["variant"] = "fp16"
    if not torch.cuda.is_available():
        return {"error": "gpu"}
    free = torch.cuda.mem_get_info()[0] / 1024**3
    if free < model["min_free_vram_gib"]:
        return {"error": "vram"}
    if "prompt" not in job:
        # Confere licença/acesso e calcula o espaço da revisão antes de baixar os pesos.
        if model.get("gated"):
            HfApi().auth_check(repo_id=repo, repo_type="model")
        from huggingface_hub import snapshot_download
        # Consulta apenas metadados. Exclui pesos duplicados da raiz e variantes alternativas.
        files = snapshot_download(repo, revision=rev, dry_run=True,
                                  allow_patterns=["*/*.safetensors", "*/*.json", "tokenizer/merges.txt", "model_index.json"])
        needed = sum((f.file_size or 0) for f in files if f.will_download and
                     (not f.filename.endswith(".safetensors") or
                      (".fp16." in f.filename) == ("variant" in kw)))
        if shutil.disk_usage("/content").free < needed + 3 * 1024**3:
            return {"error": "disk"}
        weights = {f.filename: True for f in files if f.filename.endswith(".safetensors")
                   and (".fp16." in f.filename) == ("variant" in kw)}
        from huggingface_hub import constants
        from huggingface_hub.file_download import repo_folder_name
        repo_cache = Path(constants.HF_HUB_CACHE) / repo_folder_name(repo_id=repo, repo_type="model")
        restored = saved = 0
        if job.get("drive_cache"):
            try:
                restored = sync_weights(repo, rev, weights, restore=True)
            except OSError:
                raise Failure("drive") from None
        # Bytes que ainda faltam após a restauração do Drive; a contagem vem do disco da VM.
        baseline = tree_bytes(repo_cache)
        remaining = max(0, needed - sum(f.file_size or 0 for f in files if f.will_download and
                                        (repo_cache / "snapshots" / rev / f.filename).is_file()))
        PROGRESS.start("download", remaining, lambda: tree_bytes(repo_cache) - baseline)
        try:
            folder = cls.download(repo, **kw)
        except Exception as exc:
            raise Failure(classify(str(exc), "download"), stage="download", type=type(exc).__name__) from None
        finally:
            PROGRESS.stop()
        if not (Path(folder) / "model_index.json").is_file():
            return {"error": "weights"}
        if job.get("drive_cache"):
            try:
                saved = sync_weights(repo, rev, weights, restore=False)
            except OSError:
                raise Failure("drive") from None
        return {"ready": True, "restored": restored, "saved": saved}

    if job.get("reference"):
        if not model.get("reference"):
            return {"error": "reference"}
        # Mesmos arquivos da revisão; muda só a classe usada na geração.
        cls = getattr(diffusers, model["reference"]["pipeline"])
        job["prompt"] = reference_prompt(kind, job.get("reference_mode"), job["prompt"])
    dst = Path("/content") / job["filename"]
    dtype = torch.float16 if kind in ("CogVideoXPipeline", "StableDiffusionXLPipeline") or not torch.cuda.is_bf16_supported(including_emulation=False) else torch.bfloat16
    folder = cached_pipeline(repo, rev)
    degraded = []
    p = job["params"]
    if kind == "ZImagePipeline":
        with torch.no_grad():
            output = generate_z(folder, job, torch.device("cuda:0"), dtype)
    else:
        output, p, degraded = generate_generic(cls, folder, kind, dtype, kw, free, job)
    try:
        if "frames" in p:
            from diffusers.utils import export_to_video
            emit_status("encode")
            export_to_video(output.frames[0], str(dst), fps=p["fps"], macro_block_size=1)
        else:
            emit_status("save")
            output.images[0].save(dst, format="PNG")
        if dst.stat().st_size > MAX_SIZE:
            dst.unlink()
            return {"error": "size"}
        return {"sha256": hashlib.sha256(dst.read_bytes()).hexdigest(), "bytes": dst.stat().st_size,
                "degraded": degraded}
    except Exception:
        dst.unlink(missing_ok=True)
        raise


def main():
    job = json.load(sys.stdin)
    deadline = time.monotonic() + job["timeout"]
    try:
        os.environ.update(HF_HUB_DISABLE_TELEMETRY="1", HF_HUB_DISABLE_PROGRESS_BARS="1",
                          HF_HUB_DOWNLOAD_TIMEOUT="90", HF_HUB_ETAG_TIMEOUT="30",
                          TOKENIZERS_PARALLELISM="false", PYTHONNOUSERSITE="1",
                          PYTORCH_CUDA_ALLOC_CONF="expandable_segments:True")
        if not job.get("inside"):
            emit_status("received")
            if "prompt" not in job:
                prepare(job["model"]["category"] == "Vídeo", deadline)
            if not PYTHON.is_file():
                raise Failure("venv")
            source = job.pop("source")
            job["inside"] = True
            output = stream_command([str(PYTHON), "-c", source], "worker", deadline,
                                    json.dumps(job).encode())
            lines = [s for s in output.splitlines() if s.startswith(b"STUDIO_MEDIA:")]
            if not lines:
                raise Failure("worker")
            result = json.loads(lines[-1].partition(b":")[2])
        else:
            # Token só em memória do processo filho, para baixar pesos gated.
            token = job.pop("hf_token", None)
            if token:
                os.environ["HF_TOKEN"] = token
            result = run(job)
    except Failure as exc:
        result = exc.report
    except Exception as exc:
        default = "generation" if "prompt" in job else "install"
        if isinstance(exc, ImportError):
            default = "import"
        result = {"error": classify(str(exc), default), "type": type(exc).__name__}
        if isinstance(exc, ImportError) and re.fullmatch(r"[a-zA-Z0-9_.]{1,60}", exc.name or ""):
            result["module"] = exc.name
    print("STUDIO_MEDIA:" + json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
