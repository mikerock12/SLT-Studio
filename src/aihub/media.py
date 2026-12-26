"""Execução supervisionada de mídia na VM ativa. Não inicia sessões."""
import base64
import ctypes
import hashlib
import json
import math
import os
import re
import subprocess
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path

from aihub import benchmarks, content_guard, hf_access
from aihub.progress import StageTracker, expected_seconds, remember_seconds
from aihub.storage import to_utc_iso, utc_now

ERRORS = {
    "reference": "A imagem de referência é inválida. Use um PNG, JPEG ou WebP menor.",
    "precision": "O modelo produziu valores inválidos. Tente outra semente ou use uma GPU com BF16.",
    "access": "O Hugging Face exige autorização para estes pesos. Aceite a licença e autentique a VM pelo Hugging Face, ou escolha outro modelo.",
    "gpu": "A máquina não tem CUDA disponível.",
    "vram": "VRAM livre insuficiente. Escolha outra GPU ou um modelo menor.",
    "disk": "Não há disco livre suficiente para esses pesos na VM.",
    "memory": ("Faltou memória de vídeo mesmo depois de tentar com economia de memória e com menos quadros ou "
               "resolução menor. Use uma GPU com mais VRAM (A100) ou um modelo menor."),
    "ram": ("A RAM da máquina do Colab é menor que os pesos deste modelo, e o processo seria encerrado no meio. "
            "Escolha uma máquina com mais RAM (A100 ou H100, ou ative a RAM alta no Colab) ou um modelo menor."),
    "refused": content_guard.REFUSAL_MINOR,
    "venv": "Não foi possível criar o ambiente Python isolado no Colab.",
    "pip": "O instalador de dependências da VM falhou antes do download dos pesos.",
    "conflict": "O Python ou os pacotes da VM são incompatíveis com as dependências do modelo.",
    "distribution": "Uma dependência não possui versão disponível para o Python desta VM.",
    "import": "O ambiente remoto não conseguiu importar uma biblioteca do modelo.",
    "worker": "O processo de mídia terminou sem retornar o resultado.",
    "timeout": "A operação ultrapassou o prazo disponível para esta sessão.",
    "network": "A VM não conseguiu acessar o repositório de pacotes ou de pesos. Tente novamente mais tarde.",
    "download": "O download da revisão do modelo falhou no Hugging Face.",
    "install": "Falha na preparação do modelo na VM.",
    "size": "O resultado excedeu 48 MiB. Reduza as dimensões ou a duração.",
    "generation": "Falha na geração. Confira a memória e os parâmetros do modelo.",
}


def catalog(settings):
    path = settings.root_dir / "config/media.json"
    if not path.is_file():
        return {}
    return {m["id"]: m for m in json.loads(path.read_text(encoding="utf-8"))}


def frames_for(model, seconds, fps):
    """Quadros válidos para a duração pedida: um múltiplo do passo do modelo mais 1."""
    stride = 8 if model["pipeline"].startswith("LTX") else 4
    return max(1, round(seconds * fps / stride)) * stride + 1


def parameters(model, changes):
    p = {**model["defaults"], **changes}
    if p.keys() != model["defaults"].keys():
        raise ValueError("Parâmetro inválido para este modelo.")
    bounds = {"steps": (1, 150), "cfg": (0, 30), "seed": (0, 4294967295),
              "width": (256, 2048), "height": (256, 2048), "frames": (9, 961), "fps": (1, 60)}
    for k, value in p.items():
        low, high = bounds[k]
        if type(value) not in (float, int) or not math.isfinite(value) or not low <= value <= high or (
                k != "cfg" and type(value) is not int):
            raise ValueError(f"Valor inválido para {k} ({low}–{high}).")
    kind = model["pipeline"]
    multiple = 32 if kind.startswith("LTX") or "TI2V" in model["id"] else 16
    if p["width"] % multiple or p["height"] % multiple:
        raise ValueError(f"Use altura e largura múltiplas de {multiple}.")
    if "frames" in p:
        stride = 8 if kind.startswith("LTX") else 4
        if (p["frames"] - 1) % stride or p["height"] * p["width"] > 1280 * 720:
            raise ValueError(f"Use até 720p e quadros em múltiplos de {stride} mais 1.")
        longest = model.get("durations", [0])[-1]
        limit = frames_for(model, longest, model["defaults"]["fps"]) if longest else 161
        if p["frames"] > limit:
            raise ValueError(f"Este modelo aceita até {limit} quadros" + (f" ({longest} segundos)." if longest else "."))
    return p


# Dois modos apenas. A intensidade vale só nos pipelines img2img que a documentam.
REFERENCE_MODES = {"preserve": 0.6, "reinterpret": 0.85}


def validate_reference(model, encoded, mode, params):
    """Valida a referência e devolve a intensidade aplicável (ou None)."""
    if model.get("adult"):
        raise ValueError(content_guard.REFUSAL_REFERENCE)
    ref = model.get("reference")
    if not ref:
        raise ValueError(f"{model['name']} não aceita imagem de referência.")
    if mode not in REFERENCE_MODES:
        raise ValueError("Escolha preservar a pessoa ou criar nova composição.")
    strength = REFERENCE_MODES[mode] if ref.get("strength") else None
    if strength is not None and params["steps"] * strength < 1:
        raise ValueError("Aumente os passos para usar a imagem de referência.")
    image_type(encoded)
    return strength


def image_type(encoded):
    """Confere tamanho e assinatura de um PNG, JPEG ou WebP em base64. Devolve o tipo MIME."""
    try:
        data = base64.b64decode(encoded, validate=True)
    except ValueError:
        raise ValueError(ERRORS["reference"]) from None
    if len(data) > 2 * 1024**2 or not (
        data.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff")) or
        (data[:4] == b"RIFF" and data[8:12] == b"WEBP")
    ):
        raise ValueError(ERRORS["reference"])
    return "image/png" if data[0] == 0x89 else "image/jpeg" if data[0] == 0xFF else "image/webp"


def invoke(sup, name, model, deadline, **task):
    seconds = (datetime.fromisoformat(deadline.replace("Z", "+00:00")) - utc_now()).total_seconds()
    # Vale só para o preparo e o download. A geração não tem prazo: veja `run_to_end`.
    limit = 3600 if model.get("category") == "Vídeo" else 1200
    timeout = min(limit, int(seconds) - 35)
    if timeout < 15:
        raise RuntimeError("Tempo restante insuficiente para preparar ou gerar mídia.")
    source = (sup.settings.root_dir / "colab/media_engine.py").read_text(encoding="utf-8")
    job = dict(model=model, timeout=timeout, source=source, **task)
    if model.get("gated"):
        # Só a preparação baixa pesos. O token segue cifrado em Base64 pelo stdin do CLI.
        token = hf_access.load_token(sup.settings)
        if not token:
            raise RuntimeError(hf_access.MESSAGES["no_auth"])
        job["hf_token"] = token
    # O CLI recebe código pelo stdin. O processo filho recebe somente dados JSON no stdin.
    payload = base64.b64encode(json.dumps(job).encode()).decode()
    code = (
        "import subprocess, sys, base64, json\n"
        "def _studio_run(data):\n"
        "    job=json.loads(data)\n"
        "    p=subprocess.Popen([sys.executable,'-c',job['source']],stdin=subprocess.PIPE,"
        "stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)\n"
        "    p.stdin.write(data); p.stdin.close()\n"
        "    for raw in p.stdout:\n"
        "        line=raw.decode(errors='replace').rstrip()\n"
        "        if line.startswith(('STUDIO_MEDIA:','STUDIO_PROGRESS:')): print(line,flush=True)\n"
        "    p.wait(timeout=job['timeout']+10)\n"
        f"_studio_run(base64.b64decode('{payload}'))\n"
    )
    on_line = lambda line: _report_progress(sup, model, line)  # noqa: E731
    try:
        ok, out, _ = sup.colab.exec_inline_python(name, code, timeout=timeout + 15, on_line=on_line)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(ERRORS["timeout"]) from exc
    finally:
        sup._update_progress(bytes_done=0, bytes_total=0, speed_mbps=0)
    results = [s.partition("STUDIO_MEDIA:")[2] for s in out.splitlines() if s.startswith("STUDIO_MEDIA:")]
    if not ok or not results:
        raise RuntimeError("O Colab não concluiu a tarefa de mídia. Confira o prazo da sessão e a RAM da máquina.")
    return _checked(json.loads(results[-1]))


# A geração roda solta na VM. O PC acompanha em trechos curtos, em segundos.
SEGMENT = 30
RETRY_PAUSE = 5.0
# Vida máxima de uma máquina do Colab, em segundos. Nenhuma geração chega perto disso.
VM_LIFETIME = 86400


def _hold(sup, name, progress, **changes):
    """Prazo da sessão e gasto na tela. Uma falha aqui nunca derruba a geração."""
    try:
        progress.update(**{**sup.hold_for_generation(name), **changes})
    except Exception:
        pass


def _vm_gone(sup, name):
    """True só quando o Colab respondeu e a máquina não está na lista."""
    try:
        listed, sessions, _ = sup.colab.list_sessions()
    except Exception:
        return False
    return listed and all(s.name != name for s in sessions)


def run_to_end(sup, name, model, progress, on_line, **task):
    """Gera sem prazo: só a pessoa cancela. Se a conexão cair, volta a acompanhar o mesmo trabalho.

    Devolve None quando a pessoa cancelou.
    """
    root = sup.settings.root_dir / "colab"
    helper = (root / "media_follow.py").read_text(encoding="utf-8")
    key = uuid.uuid4().hex
    job = dict(model=model, timeout=VM_LIFETIME, job_id=key,
               source=(root / "media_engine.py").read_text(encoding="utf-8"), **task)
    if model.get("prompt_language") == "en":
        # O filtro também confere, na VM, o texto já traduzido que o modelo vai ler.
        job["guard"] = Path(content_guard.__file__).read_text(encoding="utf-8")
    payload = base64.b64encode(json.dumps(job).encode()).decode()
    call, empty, missing, drops = f"_studio_run(base64.b64decode('{payload}'), {SEGMENT})", 0, 0, 0
    finished = False
    try:
        while not progress["cancelled"]:
            _hold(sup, name, progress)
            try:
                ok, out, _ = sup.colab.exec_inline_python(name, helper + "\nimport base64\n" + call + "\n",
                                                          timeout=SEGMENT + 90, on_line=on_line)
            except (subprocess.TimeoutExpired, OSError):
                ok, out = False, ""
            marks = [s for s in out.splitlines() if s.startswith(("STUDIO_MEDIA:", "STUDIO_MORE:", "STUDIO_LOST"))]
            if marks and marks[-1].startswith("STUDIO_MEDIA:"):
                finished = True
                return _checked(json.loads(marks[-1].partition(":")[2]))
            if marks and marks[-1] == "STUDIO_LOST":
                raise RuntimeError(ERRORS["worker"])
            if marks:
                call, empty, missing, drops = f"_studio_follow('{key}', {int(marks[-1][12:])}, {SEGMENT})", 0, 0, 0
                continue
            # Sem resposta: o trabalho pode seguir na VM. Desiste só quando a máquina deixou de existir.
            call = f"_studio_follow('{key}', -1, {SEGMENT})"
            empty, drops = empty + bool(ok), drops + 1
            missing = missing + 1 if _vm_gone(sup, name) else 0
            if empty >= 3:
                raise RuntimeError("O Colab não concluiu a tarefa de mídia. Confira a sessão e a RAM da máquina.")
            if missing >= 2:
                raise RuntimeError("A máquina do Colab foi encerrada antes do fim da geração.")
            _hold(sup, name, progress,
                  detail="Sem conexão com o Colab. A geração continua na VM, e o Studio tenta voltar…")
            pause = time.monotonic() + min(30.0, RETRY_PAUSE * drops)
            while time.monotonic() < pause and not progress["cancelled"]:
                time.sleep(min(.25, RETRY_PAUSE))
        return None
    finally:
        if not finished:
            try:
                sup.colab.exec_inline_python(name, f"{helper}\n_studio_stop('{key}')\n", timeout=SEGMENT + 90)
            except Exception:
                pass  # Sem conexão ou sem máquina não há o que encerrar daqui.


def _checked(result):
    if result.get("error"):
        details = []
        if result.get("stage") in {"venv", "pip", "worker", "download"}:
            details.append(result["stage"])
        if isinstance(result.get("code"), int):
            details.append(f"saída {result['code']}")
        if isinstance(result.get("need_gib"), (int, float)) and isinstance(result.get("free_gib"), (int, float)):
            details.append(f"pesos {result['need_gib']} GB, RAM livre {result['free_gib']} GB")
        for key in ("type", "module"):
            value = result.get(key)
            if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_.]{1,60}", value):
                details.append(value)
        suffix = " (" + ", ".join(details) + ")" if details else ""
        raise RuntimeError(ERRORS.get(result["error"], "Falha nos pesos do modelo.") + suffix)
    return result


PHASES = {
    "install": "Instalando Diffusers e dependências na VM…",
    "download": "Baixando pesos do Hugging Face",
}


def _fmt_bytes(n):
    gib = n / 1024**3
    return (f"{gib:.2f} GB" if gib >= 1 else f"{n / 1024**2:.0f} MB").replace(".", ",")


def _report_progress(sup, model, line):
    """Converte STUDIO_PROGRESS da VM em status, bytes, velocidade, % e ETA reais no painel."""
    if not line.startswith("STUDIO_PROGRESS:"):
        return
    data = json.loads(line.partition(":")[2])
    phase = data.get("phase")
    if phase in ("received", "beat") and hasattr(sup, "note_vm_signal"):
        sup.note_vm_signal({k: v for k, v in data.items() if k in MACHINE_KEYS and isinstance(v, int)})
    if phase not in PHASES:
        return
    if "total" not in data:
        sup._update_progress(detail=PHASES[phase], eta_seconds=None, bytes_total=0)
        return
    done, total = int(data["done"]), int(data["total"])
    speed = max(0, int(data.get("speed") or 0))
    frac = done / total if total > 0 else 1.0
    if data.get("final"):
        sup._update_progress(detail=f"{PHASES[phase]}: concluído · {_fmt_bytes(done)}",
                             bytes_done=done, bytes_total=total, speed_mbps=0, eta_seconds=0)
        return
    detail = (f"{PHASES[phase]} · {_fmt_bytes(done)} de {_fmt_bytes(total)} ({frac * 100:.1f}%)"
              f" · {speed / 1024**2:.1f} MB/s".replace(".", ","))
    if total == 0:
        detail = f"{PHASES[phase]} · nada a transferir"
    eta = data.get("eta")
    sup._update_progress(stage="pulling_model", active_step_id="pulling_model",
                         percent=40 + 55 * min(1.0, frac), detail=detail,
                         bytes_done=done, bytes_total=total, speed_mbps=round(speed / 1024**2, 1),
                         eta_seconds=int(eta) if isinstance(eta, (int, float)) else None,
                         extra={"download_phase": phase, "model_id": model["id"]})


def _check_cancel(sup):
    event = getattr(sup, "_cancel_requested", None)
    if event is not None and event.is_set():
        raise RuntimeError("Preparação cancelada.")


def prepare(sup, name, model, deadline):
    _prepare_weights(sup, name, model, deadline)
    sup._update_progress(stage="warming_vram", percent=96, active_step_id="warming_vram",
                         detail="Pesos disponíveis. Preparando o chat…")


def _prepare_weights(sup, name, model, deadline):
    sup._update_progress(stage="pulling_model", percent=40, active_step_id="pulling_model", eta_seconds=None,
                         detail=f"Preparando Diffusers e baixando {model['name']} no Colab…")
    if not invoke(sup, name, model, deadline).get("ready"):
        raise RuntimeError("O Colab não confirmou a preparação do modelo.")


MACHINE_KEYS = ("gpu", "vram_used", "vram_total", "ram_used", "ram_total")

# Etapas informadas pelo worker na VM. O texto diz o que está sendo executado lá.
GEN_PHASES = {
    "received": "Pedido recebido pela VM. Abrindo o processo de geração",
    "translate": "Traduzindo o pedido para inglês na própria VM",
    "imports": "Abrindo PyTorch e Diffusers na VM",
    "load_text": "Carregando o leitor de texto na GPU",
    "load": "Carregando os pesos do disco da VM",
    "place": "Distribuindo os pesos entre RAM e GPU",
    "text": "Lendo a descrição",
    "reference": "Lendo a imagem de referência",
    "generate": "Gerando",
    "decode": "Convertendo o resultado em pixels",
    "save": "Gravando o PNG na VM",
    "encode": "Montando o MP4 na VM",
}


def generation_reporter(progress, label, tracker=None):
    """Converte STUDIO_PROGRESS da geração em etapa, porcentagem medida e tempo restante no chat."""
    track = tracker or StageTracker(progress)

    def on_line(line):
        if not line.startswith("STUDIO_PROGRESS:"):
            return
        try:
            data = json.loads(line.partition(":")[2])
        except ValueError:
            return
        phase = data.get("phase")
        if phase == "beat":
            track.signal({k: v for k, v in data.items() if k in MACHINE_KEYS and isinstance(v, int)})
            return
        track.signal()
        if phase == "retry_memory":
            track.stage("retry", "Faltou memória: tentando de novo com economia de memória", step=0)
            return
        if phase not in GEN_PHASES:
            return
        step, total, done = data.get("step"), data.get("total"), data.get("done")
        text = label if phase == "generate" else GEN_PHASES[phase]
        track.stage(phase, GEN_PHASES[phase], text + "…")
        if phase == "generate" and isinstance(step, int) and isinstance(total, int) and total > 0:
            track.measured(step, total, f"{label} · passo {step} de {total} ({int(100 * step / total)}%)",
                           steps=True, step=step, max_steps=total)
        elif phase == "load" and isinstance(done, int) and isinstance(total, int) and total > 0:
            part = str(data.get("part") or "")
            name = f" · {part}" if re.fullmatch(r"[a-z0-9_]{1,40}", part) else ""
            track.measured(done, total, f"{text}{name} · {_fmt_bytes(done)} de {_fmt_bytes(total)}")
    return on_line


def _keep_pc_awake(on):
    """Impede a suspensão automática do Windows só enquanto este pedido gera. Vale para a thread atual."""
    if os.name == "nt":
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000001 if on else 0x80000000)


def _work(params, reference):
    return {"steps": params.get("steps", 1), "reference": bool(reference),
            "pixels": params.get("width", 1) * params.get("height", 1) * params.get("frames", 1)}


def generate(sup, snap, prompt, params, progress, reference=None):
    name = snap.session_name
    model = sup.media[snap.allowed_model]
    video = model["category"] == "Vídeo"
    filename = "studio-" + uuid.uuid4().hex + (".mp4" if video else ".png")
    track = StageTracker(progress)
    while not sup._inference_lock.acquire(timeout=.25):
        track.stage("queue", "Na fila: a GPU está atendendo outro pedido")
        if progress["cancelled"]:
            return
    sup._active_inferences += 1
    holding = False
    try:
        sess, current = sup.preflight_inference_guard()
        if (name, snap.allowed_model) != (current.session_name, current.allowed_model):
            raise RuntimeError("A sessão ou o modelo mudou. Envie o pedido de novo.")
        if progress["cancelled"]:
            return
        # Daqui até o arquivo chegar, nenhum limite automático encerra a máquina.
        sup.generating += 1
        holding = True
        _keep_pc_awake(True)
        _hold(sup, name, progress, ccu_since=time.monotonic())
        label = f"Gerando {model['category'].lower()} com {model['name']}"
        # O histórico de etapas usado nas previsões não recebe conversas privadas.
        history = getattr(progress, "storage", None)
        gpu, work = sess.get("detected_gpu") or sess.get("requested_gpu") or "", _work(params, reference)
        if history is not None:
            track.expected = expected_seconds(history, model["id"], gpu, work)
        track.stage("send", "Enviando o pedido ao Colab", step=0, max_steps=params.get("steps", 1))
        track.signal()
        try:
            result = None
            # Uma nova tentativa automática quando a falha é passageira (rede, processo encerrado).
            for attempt in range(2):
                try:
                    result = run_to_end(sup, name, model, progress, generation_reporter(progress, label, track),
                                        prompt=prompt, params=params, filename=filename, reference=reference,
                                        strength=params.get("strength"), reference_mode=params.get("reference_mode"))
                    break
                except RuntimeError as exc:
                    transient = str(exc).startswith((ERRORS["network"], ERRORS["worker"], "O Colab não concluiu"))
                    if attempt or not transient or progress["cancelled"]:
                        raise
                    track.stage("retry", "A geração caiu no meio. Enviando de novo", step=0,
                                attempts=progress.get("attempts", 1)+1)
            if progress["cancelled"] or not result:
                return
            if result.get("degraded"):
                progress["degraded"] = [str(x)[:40] for x in result["degraded"]][:3]
            if isinstance(result.get("prompt_en"), str):
                progress["prompt_en"] = result["prompt_en"][:4000]
            size = result.get("bytes")
            track.stage("download", "Trazendo o arquivo para o PC",
                        "Trazendo o arquivo para o PC" + (f" · {_fmt_bytes(size)}" if isinstance(size, int) else "") + "…")
            data = None
            for attempt in range(3):
                try:
                    data = receive(sup, name, filename, video, result.get("sha256"), progress)
                    break
                except RuntimeError:
                    if attempt == 2 or progress["cancelled"]:
                        raise
                    time.sleep(3 * (attempt + 1))
            seconds = track.finish()
            if data:
                try:
                    # Vale também para conversas privadas: o registro não diz de qual conversa veio.
                    ram = (progress.get("machine") or {}).get("ram_total")
                    progress["benchmark"] = benchmarks.record(sup.storage, model["id"], gpu, ram,
                                                              {**params, **final_size(result.get("size"))}, seconds)
                except Exception:
                    pass  # O registro nunca derruba um arquivo já pronto.
            if data and history is not None and not result.get("degraded") and "retry" not in seconds:
                try:
                    remember_seconds(history, model["id"], gpu, work, seconds, to_utc_iso())
                except Exception:
                    pass  # A estimativa futura nunca derruba um arquivo já pronto.
            return data
        finally:
            try:
                sup.colab.exec_inline_python(
                    name, "from pathlib import Path\nfor p in [Path('/content/" + filename + "'), "
                    "*Path('/content').glob('.studio-*')]: p.unlink(missing_ok=True)\n", timeout=20)
            except Exception:
                pass  # A VM é temporária. Nunca abre outra sessão para limpeza.
    finally:
        if holding:
            sup.generating -= 1
            _keep_pc_awake(False)
        sup._active_inferences -= 1
        sup._last_activity_monotonic = time.monotonic()
        sup._inference_lock.release()


def final_size(size):
    """Tamanho que saiu de fato. Sem memória, a VM reduz quadros ou resolução."""
    if not (isinstance(size, list) and len(size) == 3 and all(type(v) is int and 0 < v <= 4096 for v in size[:2])):
        return {}
    frames = {"frames": size[2]} if type(size[2]) is int and 0 < size[2] <= 1000 else {}
    return {"width": size[0], "height": size[1], **frames}


def receive(sup, name, filename, video, digest, progress):
    """A raiz de arquivos do Jupyter pode ser /content ou /."""
    with tempfile.TemporaryDirectory(dir=sup.settings.storage.state_dir) as folder:
        path = Path(folder) / filename
        for remote in ("content/" + filename, filename):
            if progress["cancelled"]:
                return None
            try:
                proc = sup.colab.run_cli(["download", "-s", name, remote, str(path)], timeout=120)
            except subprocess.TimeoutExpired:
                raise RuntimeError("O Colab demorou demais para entregar o resultado.") from None
            if proc.returncode or not path.is_file():
                continue
            if not 0 < path.stat().st_size <= 48 * 1024**2:
                raise RuntimeError("O tamanho da mídia recebida é inválido.")
            data = path.read_bytes()
            if hashlib.sha256(data).hexdigest() != digest or not (
                    data[4:8] == b"ftyp" if video else data.startswith(b"\x89PNG\r\n\x1a\n")):
                raise RuntimeError("O arquivo recebido está incompleto ou inválido.")
            return data
    raise RuntimeError("Falha ao receber a mídia do Colab na máquina local.")
