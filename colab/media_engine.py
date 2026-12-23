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
    # O sentencepiece 0.2.3 exige protobuf 7.36 e o Colab carrega o 6.33 dele: o dicionário T5 do
    # LTX-Video e do CogVideoX não abria em nenhuma GPU. A 0.2.1 não tem essa exigência.
    "sentencepiece==0.2.1", "ftfy==6.3.1",
]
VIDEO_PACKAGES = ["imageio==2.38.2", "imageio-ffmpeg==0.8.2", "gguf==0.17.1", "av==19.1.0"]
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

    # Vídeo longo sai em trechos: (trecho atual, quantos trechos).
    part = (0, 1)

    def __init__(self, iterable=None, total=None):
        self.iterable = iterable
        steps = int(total if total is not None else len(iterable))
        index, count = StepBar.part
        self.total = steps * count
        self.step = steps * index
        emit_status("generate", step=self.step, total=self.total)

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
    absent = sum(weights_bytes(Path(folder) / name) for name, value in kw.items() if value is None)
    progress = LoadProgress(max(0, weights_bytes(folder) - absent))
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


def drop_other_models(hub, keep):
    """Apaga da máquina temporária os pesos dos outros modelos. Eles podem ser baixados de novo.

    O Hugging Face guarda os arquivos prontos em uma pasta comum (hub/blobs): apagar só a pasta
    do modelo não libera o disco.
    """
    hub = Path(hub)
    for folder in hub.glob("models--*"):
        if folder.name not in keep:
            shutil.rmtree(folder, ignore_errors=True)
    used = {path.resolve() for folder in hub.glob("models--*") for path in folder.rglob("*") if path.is_symlink()}
    for path in (hub / "blobs").rglob("*"):
        if path.is_file() and path.resolve() not in used:
            path.unlink(missing_ok=True)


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


# Pipelines em que o pedido negativo só vale com orientação acima de 1.
NEGATIVE_KINDS = {"StableDiffusionXLPipeline", "WanPipeline", "LTXPipeline", "CogVideoXPipeline"}


def options(kind, p, negative=None):
    kwargs = dict(width=p["width"], height=p["height"], num_inference_steps=p["steps"])
    if kind.startswith("Qwen"):
        kwargs["true_cfg_scale"] = p["cfg"]
        # Qwen-Image 2.1 foi feito para CFG 1. Sem orientação, o pedido negativo é ignorado.
        if p["cfg"] > 1:
            kwargs["negative_prompt"] = negative or " "
    elif kind != "HunyuanVideo15Pipeline":
        kwargs["guidance_scale"] = p["cfg"]
        if negative and p["cfg"] > 1 and kind in NEGATIVE_KINDS:
            kwargs["negative_prompt"] = negative
    if "frames" in p:
        kwargs.update(num_frames=p["frames"], output_type="pil")
    if kind.startswith("LTX"):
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
    for path in weight_files(folder):
        try:
            total += path.stat().st_size
        except OSError:
            pass
    return total


FIXED_ARGUMENTS = {"timesteps", "decode_timestep", "decode_noise_scale", "image_cond_noise_scale"}


def fixed_arguments(model):
    """Argumentos que o fabricante fixou para um modelo destilado. Só nomes conhecidos."""
    return {k: v for k, v in (model.get("fixed_arguments") or {}).items() if k in FIXED_ARGUMENTS}


def weight_files(folder):
    """Arquivos de pesos sem repetição: alguns modelos publicam a mesma parte em duas pastas."""
    return {path.resolve(): path for path in sorted(Path(folder).rglob("*.safetensors"), reverse=True)}.values()


def loaded_bytes(folder):
    """Bytes dos pesos depois de convertidos para 16 bits, lidos do cabeçalho de cada arquivo.

    Vários modelos são publicados em FP32 e ocupam metade disso na RAM. Usar o tamanho do
    arquivo recusava máquinas em que o modelo cabe. O VAE do Wan continua em FP32.
    """
    total = 0
    for path in weight_files(folder):
        try:
            with path.open("rb") as source:
                size = int.from_bytes(source.read(8), "little")
                if not 0 < size <= 100 * 1024**2:
                    raise ValueError("cabeçalho inválido")
                header = json.loads(source.read(size))
            for name, tensor in header.items():
                if name == "__metadata__":
                    continue
                start, end = tensor["data_offsets"]
                half = tensor["dtype"] == "F32" and path.parent.name != "vae"
                total += (end - start) // (2 if half else 1)
        except (OSError, ValueError, KeyError, TypeError):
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


VALID_FRAMES = {"WanPipeline": 4, "LTXPipeline": 8, "LTXConditionPipeline": 8, "HunyuanVideo15Pipeline": 4, "CogVideoXPipeline": 8,
                "LTX2Pipeline": 8}


def fewer_frames(kind, frames):
    """Cerca de 60% dos quadros, respeitando o formato n = k·m + 1 de cada modelo."""
    m = VALID_FRAMES.get(kind, 1)
    target = max(m + 1, int(frames * 0.6))
    return ((target - 1) // m) * m + 1


# Quadros finais de um trecho que o seguinte recebe para continuar o movimento.
OVERLAP = 17


def segment_plan(frames, limit, step):
    """(quantidade de trechos, quadros por trecho). Cada trecho novo repete OVERLAP quadros."""
    if not limit or frames <= limit:
        return 1, frames
    count = 2
    while True:
        need = -(-(frames + OVERLAP * (count - 1)) // count)
        length = -(-(need - 1) // step) * step + 1
        if length <= limit:
            return count, length
        count += 1


def video_condition(frames):
    from diffusers.pipelines.ltx.pipeline_ltx_condition import LTXVideoCondition
    return LTXVideoCondition(video=frames, frame_index=0)


def generate_long(pipe, text, args, seed, count, length):
    """Gera em trechos: cada um começa com os últimos quadros do anterior."""
    import torch
    from types import SimpleNamespace
    total, clip = args["num_frames"], []
    try:
        for index in range(count):
            StepBar.part = (index, count)
            part = {**args, "num_frames": length}
            if clip:
                part.pop("image", None)
                part["conditions"] = [video_condition(clip[-OVERLAP:])]
            generator = torch.Generator(device="cpu").manual_seed(seed + index)
            made = pipe(**text, generator=generator, **part).frames[0]
            clip.extend(made[OVERLAP:] if clip else made)
    finally:
        StepBar.part = (0, 1)
    return SimpleNamespace(frames=[clip[:total]])


def smaller_size(value):
    return max(256, int(value * 0.75) // 16 * 16)


# --- Pedido em inglês para os modelos cujo leitor de texto só entende inglês ---

TRANSLATOR = ("Helsinki-NLP/opus-mt-ROMANCE-en", "362fc13db55d61b97147439308fd5278e72c274b")
_ROMANCE = set("""a o as os um uma uns umas de do da dos das em no na nos nas com sem por para pelo pela que e ou ao
sobre entre esta está ela ele seu sua el la los las un una unos unas del al con sin y su en es son mujer hombre
mulher homem gato cachorro perro fundo cima baixo lado frente atrás dentro fora olhando sentado sentada""".split())
_ENGLISH = set("""the an of in on at with without and or is are to from by its her his their this that woman man
background wearing holding sitting standing looking into over under near behind""".split())


def needs_translation(text):
    """Verdadeiro quando o pedido parece português ou espanhol. Na dúvida, não mexe."""
    words = re.findall(r"[^\W\d_]+", re.sub(r'["“”][^"“”]*["“”]', " ", text.lower()))
    romance = sum(w in _ROMANCE for w in words) + sum(bool(re.search("[ãõçáéíóúâêôñ]", w)) for w in words)
    return romance > sum(w in _ENGLISH for w in words)


def adult_terms(text):
    """Moça e rapaz são adultos, mas o tradutor escreve "young girl" e "young boy"."""
    if re.search(r"(?<!\d)(1[0-7]|[1-9])\s*anos\b", text, re.IGNORECASE):
        return text
    for pattern, word in ((r"moça(s?)", "mulher"), (r"garota(s?)(?= jove(?:m|ns)\b)", "mulher"),
                          (r"rapaz(es)?", "homem")):
        plural = {"mulher": "mulheres", "homem": "homens"}[word]
        text = re.sub(rf"\b{pattern}\b" if "(?=" not in pattern else rf"\b{pattern}",
                      lambda m: plural if m[1] else word, text, flags=re.IGNORECASE)
    text = re.sub(r"\b(uma|a|da|na) jovem(?=[,.;]| (?:de|com|em|que|na|no)\b|$)", r"\1 mulher jovem", text, flags=re.IGNORECASE)
    return re.sub(r"\b(um|o|do|no) jovem(?=[,.;]| (?:de|com|em|que|na|no)\b|$)", r"\1 homem jovem", text, flags=re.IGNORECASE)


def translate(text, run):
    """Traduz por frases com `run(lista) -> lista`. O texto entre aspas chega intacto ao modelo."""
    quotes = []

    def hide(match):
        quotes.append(match[1])
        return f"QX{len(quotes)}"

    # O tradutor lê "ao fundo" como profundidade. As outras formas saem certas.
    text = re.sub(r"\bao fundo\b", "no plano de fundo", text, flags=re.IGNORECASE)
    text = adult_terms(text)
    masked = re.sub(r'["“”]([^"“”]+)["“”]', hide, text)
    parts = [p for p in re.split(r"(?<=[.!?;])\s+|\n+", masked) if p.strip()]
    out = " ".join(run(parts)).strip()
    for number, quote in enumerate(quotes, 1):
        token = f"QX{number}"
        # O tradutor pode perder a marca. O texto pedido nunca some.
        out = re.sub(rf"\b{token}\b", lambda _: f'"{quote}"', out) if re.search(rf"\b{token}\b", out) else \
            f'{out}, with the text "{quote}"'
    return out


def english_prompt(prompt):
    """Traduz na CPU da própria VM. Nada sai do Colab. Falha na tradução mantém o pedido original."""
    if not needs_translation(prompt):
        return prompt
    emit_status("translate")
    try:
        import torch
        from huggingface_hub import snapshot_download
        from transformers import MarianMTModel, MarianTokenizer
        repo, rev = TRANSLATOR
        folder = snapshot_download(repo, revision=rev, allow_patterns=["*.json", "*.spm", "model.safetensors"])
        tokenizer = MarianTokenizer.from_pretrained(folder)
        model = MarianMTModel.from_pretrained(folder, use_safetensors=True).eval()

        def run(parts):
            batch = tokenizer(parts, return_tensors="pt", padding=True, truncation=True, max_length=480)
            with torch.inference_mode():
                ids = model.generate(**batch, num_beams=4, max_new_tokens=480)
            return tokenizer.batch_decode(ids, skip_special_tokens=True)
        return translate(prompt, run) or prompt
    except Exception:
        return prompt


def token_chunks(ids, bos, eos, count=None):
    """Blocos de 77 posições (75 do pedido). O CLIP cortaria tudo depois do primeiro."""
    blocks = [ids[i:i + 75] for i in range(0, len(ids), 75)] or [[]]
    while count and len(blocks) < count:
        blocks.append([])
    return [[bos, *block, eos] + [eos] * (75 - len(block)) for block in blocks]


def exceeds_clip(pipe, prompt):
    tokenizer = getattr(pipe, "tokenizer", None)
    return bool(tokenizer) and len(tokenizer(prompt, add_special_tokens=False, truncation=False,
                                             verbose=False).input_ids) > 75


def long_prompt_sdxl(pipe, prompt, negative):
    """Codifica o pedido inteiro no SDXL, em blocos, sem o limite de 77 posições."""
    import torch
    device = pipe._execution_device
    tokenizers, encoders = (pipe.tokenizer, pipe.tokenizer_2), (pipe.text_encoder, pipe.text_encoder_2)

    def words(tokenizer, text):
        return tokenizer(text, add_special_tokens=False, truncation=False, verbose=False).input_ids

    ids = [[words(t, text) for t in tokenizers] for text in (prompt, negative or "")]
    count = max(1, *((len(x) + 74) // 75 for pair in ids for x in pair))
    result = []
    for pair in ids:
        columns, pooled = [], None
        for index, (tokenizer, encoder) in enumerate(zip(tokenizers, encoders)):
            blocks = token_chunks(pair[index], tokenizer.bos_token_id, tokenizer.eos_token_id, count)
            if index:  # O segundo tokenizador completa os blocos com 0, e não com o fim de texto.
                size = len(pair[index])
                blocks = [b[:min(75, max(0, size - 75 * n)) + 2] for n, b in enumerate(blocks)]
                blocks = [b + [tokenizer.pad_token_id] * (77 - len(b)) for b in blocks]
            output = encoder(torch.tensor(blocks, device=device), output_hidden_states=True)
            states = output.hidden_states[-2]
            columns.append(states.reshape(1, -1, states.shape[-1]))
            if index:
                pooled = output[0][:1]
        result.append((torch.cat(columns, dim=-1), pooled))
    (embeds, pooled), (negative_embeds, negative_pooled) = result
    return dict(prompt_embeds=embeds, pooled_prompt_embeds=pooled, negative_prompt_embeds=negative_embeds,
                negative_pooled_prompt_embeds=negative_pooled)


# O que o pipeline base precisa quando o transformer vem de um arquivo GGUF separado.
BASE_FILES = ["model_index.json", "scheduler/*", "tokenizer/*", "text_encoder/*", "vae/*", "transformer/config.json"]


def single_file(model, local=True):
    """Caminho do transformer GGUF na VM. Ao baixar, confere o SHA-256 do conteúdo; ao gerar, só o tamanho."""
    from huggingface_hub import hf_hub_download

    item = model["transformer_file"]
    path = Path(hf_hub_download(item["repo"], item["file"], revision=item["revision"], local_files_only=local))
    if path.stat().st_size != item["bytes"]:
        raise Failure("weights")
    if not local:
        with path.open("rb") as source:
            if hashlib.file_digest(source, "sha256").hexdigest() != item["sha256"]:
                raise Failure("weights")
    return path


# O codificador de texto vem de outro repositório, em 16 bits e com metade do tamanho.
AUDIO_FILES = [*(f for f in BASE_FILES if f != "text_encoder/*"), "connectors/*", "audio_vae/*", "vocoder/*"]
TEXT_FILES = ["config.json", "generation_config.json", "model*.safetensors", "model.safetensors.index.json"]


def base_files(model):
    return AUDIO_FILES if model.get("audio") else BASE_FILES


def encode_text(job):
    """Processo separado: o codificador de texto ocupa cerca de 25 GB de RAM, devolvidos quando ele termina."""
    import accelerate
    import torch
    from diffusers import LTX2Pipeline
    from huggingface_hub import snapshot_download
    from transformers import Gemma3ForConditionalGeneration

    model = job["model"]
    emit_status("load", part="text_encoder")
    source = model["text_encoder"]
    weights = snapshot_download(source["repo"], revision=source["revision"], allow_patterns=TEXT_FILES, local_files_only=True)
    encoder = Gemma3ForConditionalGeneration.from_pretrained(weights, dtype=torch.bfloat16, local_files_only=True).eval()
    pipe = LTX2Pipeline.from_pretrained(
        cached_pipeline(model["repo"], model["revision_digest"]), text_encoder=encoder, local_files_only=True,
        **dict.fromkeys(("transformer", "vae", "audio_vae", "vocoder", "connectors", "processor")))
    accelerate.cpu_offload(encoder, torch.device("cuda"))
    emit_status("text")
    with torch.no_grad():
        embeds, mask, *_ = pipe.encode_prompt(prompt=job["prompt"], do_classifier_free_guidance=False,
                                              device=torch.device("cuda"), dtype=torch.bfloat16)
    torch.save((embeds.cpu(), mask.cpu()), job["target"])
    return {"ready": True}


def encoded_text(job):
    """Pede o texto codificado ao processo separado. O arquivo é temporário e some depois da leitura."""
    import torch
    target = Path("/content/.studio-text.pt")
    child = {"inside": True, "stage": "text", "model": job["model"], "prompt": job["prompt"],
             "timeout": job["timeout"], "target": str(target)}
    result = {"error": "worker", "stage": "text"}
    try:
        with subprocess.Popen([sys.executable, "-c", job["source"]], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, text=True, encoding="utf-8") as proc:
            proc.stdin.write(json.dumps(child))
            proc.stdin.close()
            for line in proc.stdout:
                if line.startswith("STUDIO_PROGRESS:"):
                    sys.stdout.write(line)
                    sys.stdout.flush()
                elif line.startswith("STUDIO_MEDIA:"):
                    result = json.loads(line.partition(":")[2])
        if "error" in result:
            raise Failure(result.pop("error"), **result)
        embeds, mask = torch.load(target, weights_only=True)
        return {"prompt_embeds": embeds.cuda(), "prompt_attention_mask": mask.cuda()}
    finally:
        target.unlink(missing_ok=True)


def quantized_ltx2(model, folder, dtype):
    """Abre o GGUF do LTX-2.3. O texto chega codificado, sem o codificador na memória."""
    from diffusers import GGUFQuantizationConfig, LTX2VideoTransformer3DModel
    from diffusers.loaders import single_file_model

    emit_status("load", part="transformer")
    entry = single_file_model.SINGLE_FILE_LOADABLE_CLASSES["LTX2VideoTransformer3DModel"]
    original = entry["checkpoint_mapping_fn"]
    # O conversor do Diffusers 0.43 não renomeia duas peças novas da versão 2.3.
    entry["checkpoint_mapping_fn"] = lambda checkpoint, **kw: {
        key.replace("prompt_adaln_single", "prompt_adaln"): value for key, value in original(checkpoint, **kw).items()}
    try:
        core = LTX2VideoTransformer3DModel.from_single_file(
            str(single_file(model)), config=str(folder), subfolder="transformer", torch_dtype=dtype,
            quantization_config=GGUFQuantizationConfig(compute_dtype=dtype))
    finally:
        entry["checkpoint_mapping_fn"] = original
    return {"transformer": core, "text_encoder": None, "tokenizer": None, "processor": None}


def audio_arguments():
    """Ajustes do modelo destilado: oito passos fixos, sem orientação extra na imagem nem no som."""
    from diffusers.pipelines.ltx2.utils import DISTILLED_SIGMA_VALUES
    return dict(sigmas=DISTILLED_SIGMA_VALUES, num_inference_steps=len(DISTILLED_SIGMA_VALUES), guidance_scale=1.0,
                stg_scale=0.0, modality_scale=1.0, guidance_rescale=0.0, audio_guidance_scale=1.0,
                audio_stg_scale=0.0, audio_modality_scale=1.0, audio_guidance_rescale=0.0)


def louder(audio, peak=0.9, most=4.0):
    """O som sai baixo. Aumenta até 12 dB, sem estourar."""
    top = float(audio.abs().max())
    return audio * min(most, peak / top) if 0 < top < peak else audio


def quantized_transformer(model, folder, dtype):
    """Abre o GGUF como transformer do Wan e dispensa o segundo especialista do pipeline base."""
    from diffusers import GGUFQuantizationConfig, WanTransformer3DModel

    emit_status("load", part="transformer")
    core = WanTransformer3DModel.from_single_file(
        str(single_file(model)), config=str(folder), subfolder="transformer", torch_dtype=dtype,
        quantization_config=GGUFQuantizationConfig(compute_dtype=dtype))
    return {"transformer": core, "transformer_2": None, "boundary_ratio": None}


def generate_generic(cls, folder, kind, dtype, kw, free, job):
    import torch
    ref = job["model"].get("reference") if job.get("reference") else None
    # Os pesos passam pela RAM da VM antes da GPU. Sem RAM, o processo morre sem aviso (saída 137).
    quantized = job["model"].get("transformer_file")
    audio = job["model"].get("audio")
    text = None
    if audio:
        dtype = torch.bfloat16
        text = encoded_text(job)
    need = loaded_bytes(folder) + (quantized["bytes"] if quantized else 0)
    avail = available_ram()
    if avail is not None and need > avail * 0.95:
        raise Failure("ram", need_gib=round(need / 1024**3, 1), free_gib=round(avail / 1024**3, 1))
    if quantized:
        kw = {**kw, **(quantized_ltx2 if audio else quantized_transformer)(job["model"], folder, dtype)}
    pipe = load_pipeline(cls, folder, dtype=dtype, local_files_only=True, **kw)
    if quantized and not audio:
        # Modelo destilado para poucos passos: Euler com deslocamento fixo.
        from diffusers import FlowMatchEulerDiscreteScheduler
        pipe.scheduler = FlowMatchEulerDiscreteScheduler(shift=quantized["shift"])
    track_pipeline(pipe)
    # Decodificar em blocos economiza VRAM, mas deixa emendas visíveis em imagens. Até cerca de
    # 1024 × 1024 a imagem inteira cabe; se faltar memória, a segunda tentativa usa os blocos.
    if hasattr(pipe.vae, "enable_tiling") and ("frames" in job["params"] or
                                               job["params"]["width"] * job["params"]["height"] > 1_200_000):
        pipe.vae.enable_tiling()
    if kind == "WanPipeline":
        pipe.vae.to(dtype=torch.float32)
    if kind == "HunyuanVideo15Pipeline":
        pipe.guider = pipe.guider.new(guidance_scale=job["params"]["cfg"])
    emit_status("place")
    # Pesos grandes precisam de offload por camada. O processo libera a GPU ao sair.
    largest = max((m.num_parameters() for m in pipe.components.values()
                   if hasattr(m, "num_parameters")), default=0)
    # O GGUF já é compacto e não aceita offload por camada.
    sequential = not quantized and largest * 2 > (free - 5) * 1024**3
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
        args = options(kind, p, job["model"].get("negative_prompt"))
        args.update(reference_kwargs(job["model"], job, (p["width"], p["height"])))
        args.update(fixed_arguments(job["model"]))
        if audio:
            args.update(audio_arguments())
            if "image" in args:
                args["image_crf"] = 33  # Compressão usada no treino do modelo.
        if "timesteps" in args:
            args.pop("num_inference_steps", None)
        if ref and ref["pipeline"] == "StableDiffusionXLImg2ImgPipeline":
            # O img2img do SDXL usa o tamanho da imagem, já ajustada a largura × altura.
            args.pop("width")
            args.pop("height")
        try:
            with torch.inference_mode():
                if kind == "StableDiffusionXLPipeline" and exceeds_clip(pipe, job["prompt"]):
                    text = long_prompt_sdxl(pipe, job["prompt"], args.pop("negative_prompt", ""))
                elif not audio:
                    text = {"prompt": job["prompt"]}
                count, length = segment_plan(p.get("frames", 0), job["model"].get("segment_frames"), VALID_FRAMES.get(kind, 1))
                if count > 1:
                    output = generate_long(pipe, text, args, p["seed"], count, length)
                else:
                    output = pipe(**text, generator=generator, **args)
            if audio:
                output.sample_rate = pipe.vocoder.config.output_sampling_rate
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
            if not sequential and not quantized:
                if hasattr(pipe, "remove_all_hooks"):
                    pipe.remove_all_hooks()
                pipe.enable_sequential_cpu_offload()
                sequential = True
            for name in ("enable_attention_slicing",):
                if hasattr(pipe, name):
                    getattr(pipe, name)()
            for name in ("enable_slicing", "enable_tiling"):
                if hasattr(pipe.vae, name):
                    getattr(pipe.vae, name)()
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
        quantized = model.get("transformer_file")
        files = snapshot_download(repo, revision=rev, dry_run=True, allow_patterns=base_files(model) if quantized else [
            "*/*.safetensors", "*/*.json", "tokenizer/merges.txt", "model_index.json"])
        needed = sum((f.file_size or 0) for f in files if f.will_download and
                     (not f.filename.endswith(".safetensors") or
                      (".fp16." in f.filename) == ("variant" in kw)))
        extra = 0
        if quantized:
            from huggingface_hub import try_to_load_from_cache
            if not isinstance(try_to_load_from_cache(quantized["repo"], quantized["file"], revision=quantized["revision"]), str):
                extra = quantized["bytes"]
        reader = model.get("text_encoder")
        if reader:
            extra += sum(f.file_size or 0 for f in snapshot_download(
                reader["repo"], revision=reader["revision"], dry_run=True, allow_patterns=TEXT_FILES) if f.will_download)
        from huggingface_hub import constants
        from huggingface_hub.file_download import repo_folder_name
        hub = Path(constants.HF_HUB_CACHE)
        repo_cache = hub / repo_folder_name(repo_id=repo, repo_type="model")
        caches = [repo_cache]
        if quantized:
            caches.append(hub / repo_folder_name(repo_id=quantized["repo"], repo_type="model"))
        if reader:
            caches.append(hub / repo_folder_name(repo_id=reader["repo"], repo_type="model"))
        space = needed + extra + 3 * 1024**3
        if shutil.disk_usage("/content").free < space:
            drop_other_models(hub, {c.name for c in caches})
            if shutil.disk_usage("/content").free < space:
                return {"error": "disk"}
        # Bytes que faltam nesta máquina; a contagem vem do disco da VM. Cada arquivo pronto sai da
        # pasta do modelo e vai para a pasta comum.
        caches.append(hub / "blobs")
        baseline = sum(map(tree_bytes, caches))
        remaining = max(0, needed - sum(f.file_size or 0 for f in files if f.will_download and
                                        (repo_cache / "snapshots" / rev / f.filename).is_file()))
        PROGRESS.start("download", remaining + extra, lambda: sum(map(tree_bytes, caches)) - baseline)
        try:
            if quantized:
                folder = snapshot_download(repo, revision=rev, allow_patterns=base_files(model))
                single_file(model, local=False)
                if reader:
                    snapshot_download(reader["repo"], revision=reader["revision"], allow_patterns=TEXT_FILES)
            else:
                folder = cls.download(repo, **kw)
        except Failure:
            raise
        except Exception as exc:
            raise Failure(classify(str(exc), "download"), stage="download", type=type(exc).__name__) from None
        finally:
            PROGRESS.stop()
        if not (Path(folder) / "model_index.json").is_file():
            return {"error": "weights"}
        return {"ready": True}

    translated = ""
    if model.get("prompt_language") == "en":
        text = english_prompt(job["prompt"])
        if text != job["prompt"]:
            # O filtro do PC viu o pedido original. Confere também o texto que o modelo vai ler.
            scope = {"__name__": "content_guard"}
            exec(compile(job["guard"], "content_guard", "exec"), scope)
            if scope["check_prompt"](text, adult_model=bool(model.get("adult"))):
                return {"error": "refused"}
            job["prompt"] = translated = text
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
            if model.get("audio"):
                from diffusers.utils import encode_video
                encode_video(output.frames[0], fps=p["fps"], audio=louder(output.audio[0].float().cpu()),
                             audio_sample_rate=output.sample_rate, output_path=str(dst))
            else:
                export_to_video(output.frames[0], str(dst), fps=p["fps"], macro_block_size=1)
        else:
            emit_status("save")
            output.images[0].save(dst, format="PNG")
        if dst.stat().st_size > MAX_SIZE:
            dst.unlink()
            return {"error": "size"}
        return {"sha256": hashlib.sha256(dst.read_bytes()).hexdigest(), "bytes": dst.stat().st_size,
                "degraded": degraded, "size": [p["width"], p["height"], p.get("frames")], **({"prompt_en": translated[:4000]} if translated else {})}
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
            source = job["source"] if job["model"].get("audio") else job.pop("source")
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
            result = encode_text(job) if job.get("stage") == "text" else run(job)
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
