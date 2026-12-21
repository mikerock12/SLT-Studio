"""Execução supervisionada de mídia na VM ativa. Não inicia sessões."""
import base64
import hashlib
import json
import math
import re
import subprocess
import tempfile
import uuid
from datetime import datetime
from pathlib import Path

from aihub import content_guard, hf_access
from aihub.storage import utc_now

ERRORS = {
    "drive_mount": "O Colab não montou o Drive. Confirme o acesso na conta do Colab antes de clicar em Já autorizei.",
    "drive_root": "O Drive foi montado, mas a pasta Meu Drive não ficou acessível.",
    "drive_space": "Não há espaço suficiente para o próximo arquivo do cache do Drive.",
    "drive": "Falha de leitura ou gravação da pasta de pesos no Drive.",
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


def parameters(model, changes):
    p = {**model["defaults"], **changes}
    if p.keys() != model["defaults"].keys():
        raise ValueError("Parâmetro inválido para este modelo.")
    bounds = {"steps": (1, 150), "cfg": (0, 30), "seed": (0, 4294967295),
              "width": (256, 2048), "height": (256, 2048), "frames": (9, 161), "fps": (1, 60)}
    for k, value in p.items():
        low, high = bounds[k]
        if type(value) not in (float, int) or not math.isfinite(value) or not low <= value <= high or (
                k != "cfg" and type(value) is not int):
            raise ValueError(f"Valor inválido para {k} ({low}–{high}).")
    kind = model["pipeline"]
    multiple = 32 if kind == "LTXPipeline" or "TI2V" in model["id"] else 16
    if p["width"] % multiple or p["height"] % multiple:
        raise ValueError(f"Use altura e largura múltiplas de {multiple}.")
    if "frames" in p:
        stride = 8 if kind == "LTXPipeline" else 4
        if (p["frames"] - 1) % stride or p["height"] * p["width"] > 1280 * 720:
            raise ValueError(f"Use até 720p e quadros em múltiplos de {stride} mais 1.")
        if kind == "CogVideoXPipeline" and p["frames"] > 49:
            raise ValueError("CogVideoX 2B aceita até 49 quadros.")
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
    try:
        data = base64.b64decode(encoded, validate=True)
    except ValueError:
        raise ValueError(ERRORS["reference"]) from None
    if len(data) > 2 * 1024**2 or not (
        data.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff")) or
        (data[:4] == b"RIFF" and data[8:12] == b"WEBP")
    ):
        raise ValueError(ERRORS["reference"])
    return strength


def invoke(sup, name, model, deadline, **task):
    on_gen = task.pop("on_progress", None)
    seconds = (datetime.fromisoformat(deadline.replace("Z", "+00:00")) - utc_now()).total_seconds()
    # A restauração pode exceder 20 min. Reserve tempo para o CLI retornar
    # e desmontar o Drive antes de expirar a sessão supervisionada.
    if task.get("drive_cache") and "prompt" not in task:
        timeout = int(seconds) - 155
    else:
        # Vídeo com offload por camada e nova tentativa pode passar de 20 min.
        limit = 3600 if model.get("category") == "Vídeo" else 1200
        timeout = min(limit, int(seconds) - 35)
    if timeout < 15:
        raise RuntimeError("Tempo restante insuficiente para preparar ou gerar mídia.")
    source = (sup.settings.root_dir / "colab/media_engine.py").read_text(encoding="utf-8")
    job = dict(model=model, timeout=timeout, source=source, **task)
    if model.get("gated") and "prompt" not in task:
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
    on_line = on_gen if "prompt" in task else (lambda line: _report_progress(sup, model, line))
    try:
        ok, out, _ = sup.colab.exec_inline_python(name, code, timeout=timeout + 15, on_line=on_line)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(ERRORS["timeout"]) from exc
    finally:
        if on_line and not on_gen:
            sup._update_progress(bytes_done=0, bytes_total=0, speed_mbps=0)
    results = [s.partition("STUDIO_MEDIA:")[2] for s in out.splitlines() if s.startswith("STUDIO_MEDIA:")]
    if not ok or not results:
        raise RuntimeError("O Colab não concluiu a tarefa de mídia. Confira o prazo da sessão e a RAM da máquina.")
    result = json.loads(results[-1])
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
    "drive_restore": "Restaurando pesos do Google Drive",
    "download": "Baixando pesos do Hugging Face",
    "drive_save": "Salvando pesos no Google Drive",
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


DRIVE_REASONS = {
    "timeout": "O prazo de autorização do Drive terminou.",
    "cancelled": "A autorização do Drive foi cancelada.",
}
DRIVE_DENIED = "O Google não confirmou o acesso para a conta do Colab."


def _check_cancel(sup):
    event = getattr(sup, "_cancel_requested", None)
    if event is not None and event.is_set():
        raise RuntimeError("Preparação cancelada.")


UNMOUNT_CODE = ("import os\nif os.path.ismount('/content/drive'):\n"
                "    from google.colab import drive\n    drive.flush_and_unmount()\n"
                "if not os.path.ismount('/content/drive'): print('STUDIO_UNMOUNTED')")


UNMOUNT_FAILED = ("Não foi possível confirmar a desmontagem do Drive; o Studio encerra a VM por segurança. "
                  "Tente de novo ou conecte sem o cache do Drive.")


def _restart_kernel(sup, name):
    restart = getattr(sup.colab, "restart_kernel", None)
    try:
        return bool(restart and restart(name))
    except Exception:
        return False


def _unmount(sup, name, timeout=90):
    """Desmonta e confirma. Se o kernel não responde (drive.mount() abandonado), reinicia e confere de novo."""
    for attempt in range(2):
        try:
            ok, out, _ = sup.colab.exec_inline_python(name, UNMOUNT_CODE, timeout=timeout)
            if ok and "STUDIO_UNMOUNTED" in out.splitlines():
                return True
        except Exception:
            pass
        if attempt == 0 and not _restart_kernel(sup, name):
            return False
    return False


def _mount_with_retries(sup, name, deadline):
    """Monta o Drive com até três tentativas.

    Devolve (montado, tentou). Com montado=False o chamador segue sem cache.
    Cancelamento interrompe tudo, sem iniciar download depois.
    """
    tried = False
    for attempt in range(3):
        _check_cancel(sup)
        remaining = (datetime.fromisoformat(deadline.replace("Z", "+00:00")) - utc_now()).total_seconds()
        left = min(180, int(remaining) - 90)  # reserva para preparar e desmontar
        if left < 45:
            return False, tried
        tried = True
        try:
            result = sup.colab.mount_drive(name, left, sup.wait_drive_confirmation)
            reason = "" if result else getattr(result, "reason", "cli_exit")
        except (TimeoutError, subprocess.TimeoutExpired):
            result, reason = None, "timeout"
        if not result:
            # O CLI do PC foi encerrado, mas drive.mount() pode seguir preso no kernel da VM.
            _restart_kernel(sup, name)
        _check_cancel(sup)
        if result:
            ok, out, _ = sup.colab.exec_inline_python(
                name, "import os\nif os.path.ismount('/content/drive'): print('STUDIO_MOUNTED')", timeout=20)
            if ok and "STUDIO_MOUNTED" in out.splitlines():
                return True, tried
            reason = "not_mounted"
        text = DRIVE_REASONS.get(reason, DRIVE_DENIED)
        if attempt == 2:
            return False, tried
        choice = sup.wait_drive_decision(text + " Tentar de novo ou continuar sem cache?")
        _check_cancel(sup)
        if choice != "retry":
            return False, tried
    return False, tried


def prepare(sup, name, model, deadline, *, drive_cache=False):
    if drive_cache:
        sup._update_progress(stage="pulling_model", percent=36, active_step_id="pulling_model",
                             detail="Autorize o Google Drive no navegador para reutilizar os pesos…")
        seconds = (datetime.fromisoformat(deadline.replace("Z", "+00:00")) - utc_now()).total_seconds()
        if seconds < 120:
            raise RuntimeError(ERRORS["timeout"])
        mounted, tried = _mount_with_retries(sup, name, deadline)
        if not mounted:
            # Uma tentativa interrompida pode ter deixado o Drive montado no kernel.
            if tried and not _unmount(sup, name):
                raise RuntimeError(UNMOUNT_FAILED)
            _check_cancel(sup)
            sup._update_progress(detail="Drive não montado: baixando do Hugging Face.")
            _prepare_weights(sup, name, model, deadline, False)
        else:
            error = None
            try:
                _prepare_weights(sup, name, model, deadline, True)
            except Exception as exc:
                error = exc
                raise
            finally:
                # Depois de gravar pesos no Drive, flush_and_unmount espera o envio terminar.
                if not _unmount(sup, name, timeout=300):
                    # Nunca esconder a falha original atrás da mensagem de desmontagem.
                    raise RuntimeError(f"{error} {UNMOUNT_FAILED}" if error else UNMOUNT_FAILED) from error
    else:
        _prepare_weights(sup, name, model, deadline, False)
    sup._update_progress(stage="warming_vram", percent=96, active_step_id="warming_vram",
                         detail="Pesos disponíveis. Preparando o chat…")


def _prepare_weights(sup, name, model, deadline, drive_cache):
    sup._update_progress(stage="pulling_model", percent=40, active_step_id="pulling_model", eta_seconds=None,
                         detail="Conferindo e sincronizando pesos com o Drive…" if drive_cache else
                         f"Preparando Diffusers e baixando {model['name']} no Colab…")
    if not invoke(sup, name, model, deadline, drive_cache=drive_cache).get("ready"):
        raise RuntimeError("O Colab não confirmou a preparação do modelo.")


GEN_PHASES = {
    "load": "Carregando os pesos na GPU…",
    "retry_memory": "Faltou memória: tentando de novo com economia de memória…",
    "encode": "Montando o vídeo…",
}


def generation_reporter(progress, label):
    """Converte STUDIO_PROGRESS da geração em etapa e porcentagem no chat."""
    def on_line(line):
        if not line.startswith("STUDIO_PROGRESS:"):
            return
        try:
            data = json.loads(line.partition(":")[2])
        except ValueError:
            return
        phase = data.get("phase")
        if phase == "generate" and isinstance(data.get("step"), int) and isinstance(data.get("total"), int) and data["total"] > 0:
            pct = max(0, min(100, round(100 * data["step"] / data["total"])))
            progress.update(detail=f"{label} · passo {data['step']} de {data['total']} ({pct}%)", percent=pct,
                            step=data["step"], max_steps=data["total"])
        elif phase in GEN_PHASES:
            progress.update(detail=GEN_PHASES[phase])
    return on_line


def generate(sup, snap, prompt, params, progress, reference=None):
    name = snap.session_name
    model = sup.media[snap.allowed_model]
    video = model["category"] == "Vídeo"
    filename = "studio-" + uuid.uuid4().hex + (".mp4" if video else ".png")
    while not sup._inference_lock.acquire(timeout=.25):
        if progress["cancelled"]:
            return
    sup._active_inferences += 1
    try:
        sess, current = sup.preflight_inference_guard()
        if (name, snap.allowed_model) != (current.session_name, current.allowed_model):
            raise RuntimeError("A sessão ou o modelo mudou. Envie o pedido de novo.")
        if progress["cancelled"]:
            return
        label = f"Gerando {model['category'].lower()} com {model['name']}"
        progress.update(step=0, max_steps=params.get("steps", 1), detail=label + "…")
        try:
            result = None
            # Uma nova tentativa automática quando a falha é passageira (rede, processo encerrado).
            for attempt in range(2):
                try:
                    result = invoke(sup, name, model, sess["lease_expires_at_utc"],
                                    prompt=prompt, params=params, filename=filename, reference=reference,
                                    strength=params.get("strength"), reference_mode=params.get("reference_mode"),
                                    on_progress=generation_reporter(progress, label))
                    break
                except RuntimeError as exc:
                    transient = str(exc).startswith((ERRORS["network"], ERRORS["worker"], "O Colab não concluiu"))
                    if attempt or not transient or progress["cancelled"]:
                        raise
                    progress.update(detail="A geração caiu no meio. Tentando de novo…",
                                    attempts=progress.get("attempts", 1)+1, percent=0, step=0)
            if progress["cancelled"]:
                return
            if result.get("degraded"):
                progress["degraded"] = [str(x)[:40] for x in result["degraded"]][:3]
            progress.update(detail="Recebendo o resultado do Colab…")
            data = None
            for attempt in range(3):
                try:
                    data = receive(sup, name, filename, video, result.get("sha256"), progress)
                    break
                except RuntimeError:
                    if attempt == 2 or progress["cancelled"]:
                        raise
                    import time
                    time.sleep(3 * (attempt + 1))
            return data
        finally:
            try:
                sup.colab.exec_inline_python(name, f"from pathlib import Path; Path('/content/{filename}').unlink(missing_ok=True)", timeout=20)
            except Exception:
                pass  # A VM é temporária. Nunca abre outra sessão para limpeza.
    finally:
        import time
        sup._active_inferences -= 1
        sup._last_activity_monotonic = time.monotonic()
        sup._inference_lock.release()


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
