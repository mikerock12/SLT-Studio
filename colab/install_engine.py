#!/usr/bin/env python3
"""Instalação e inicialização supervisionada do motor de inferência na VM Colab (Fase E).

Emite telemetria em tempo real (`AIHUB_PROGRESS:{...}`) com porcentagem exata,
bytes baixados/totais, velocidade em MB/s e tempo estimado restante (ETA).
"""

import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from typing import Any

OLLAMA_VERSION = "0.40.25"
OLLAMA_URL = f"https://github.com/ollama/ollama/releases/download/v{OLLAMA_VERSION}/ollama-linux-amd64.tar.zst"
OLLAMA_SHA256 = "48dae470e2cf4a5d42d36dcf8a9364facef4bd277bf2a7a5e7518a9991d4ef99"
OLLAMA_BYTES = 1756992961


def emit_progress(
    stage: str,
    percent: float,
    detail: str,
    *,
    eta_seconds: int | None = None,
    bytes_done: int = 0,
    bytes_total: int = 0,
    speed_mbps: float = 0.0,
) -> None:
    payload = {
        "stage": stage,
        "percent": round(max(0.0, min(100.0, percent)), 1),
        "detail": detail,
        "eta_seconds": eta_seconds,
        "bytes_done": bytes_done,
        "bytes_total": bytes_total,
        "speed_mbps": round(speed_mbps, 1),
    }
    sys.stdout.write("AIHUB_PROGRESS:" + json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _http_json(method: str, url: str, payload: dict[str, Any] | None = None, timeout: float = 120.0) -> tuple[int, Any]:
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        return exc.code, raw


def install_verified_ollama() -> None:
    if sys.platform != "linux" or platform.machine() != "x86_64":
        raise RuntimeError("A instalação verificada exige Linux x86-64.")
    if shutil.disk_usage("/usr/local").free < 8 * 1024**3:
        raise RuntimeError("Espaço insuficiente para instalar o Ollama.")
    if not shutil.which("zstd"):
        subprocess.run(["apt-get", "update", "-qq"], check=True, timeout=90)
        subprocess.run(["apt-get", "install", "-y", "-qq", "zstd"], check=True, timeout=90)
    emit_progress("installing_ollama", 33.0, f"Baixando o Ollama {OLLAMA_VERSION} para a VM…")
    digest = hashlib.sha256()
    size = 0
    with tempfile.TemporaryDirectory(dir="/usr/local") as temp:
        archive = os.path.join(temp, "ollama.tar.zst")
        started = last = time.monotonic()
        with urllib.request.urlopen(OLLAMA_URL, timeout=45) as response, open(archive, "wb") as out:
            while chunk := response.read(1024 * 1024):
                size += len(chunk)
                if size > OLLAMA_BYTES:
                    raise RuntimeError("O pacote do Ollama ultrapassou o tamanho esperado.")
                digest.update(chunk)
                out.write(chunk)
                now = time.monotonic()
                if now - last >= 1:
                    last, speed = now, size / (now - started)
                    emit_progress("installing_ollama", 33.0 + 5 * size / OLLAMA_BYTES,
                                  f"Baixando o Ollama {OLLAMA_VERSION}: {size / 1024**3:.2f} / "
                                  f"{OLLAMA_BYTES / 1024**3:.2f} GB",
                                  eta_seconds=int((OLLAMA_BYTES - size) / speed), bytes_done=size,
                                  bytes_total=OLLAMA_BYTES, speed_mbps=speed / 1024**2)
        if size != OLLAMA_BYTES or digest.hexdigest() != OLLAMA_SHA256:
            raise RuntimeError("Falha na verificação de integridade do pacote do Ollama.")
        emit_progress("installing_ollama", 38.0, "SHA-256 confirmado. Extraindo o Ollama…")
        subprocess.run(["tar", "--zstd", "-xf", archive, "-C", "/usr/local"], check=True, timeout=120)


def ensure_ollama_installed() -> str:
    if shutil.which("ollama") is None:
        install_verified_ollama()

    ver = subprocess.run(["ollama", "--version"], capture_output=True, text=True, timeout=10, check=True)
    version_str = ver.stdout.strip() or ver.stderr.strip()
    emit_progress("installing_ollama", 40.0, f"Motor instalado ({version_str}).")
    return version_str


def ensure_ollama_daemon_running(context_length: int, port: int = 11434) -> None:
    base_url = f"http://127.0.0.1:{port}"
    try:
        status, _ = _http_json("GET", f"{base_url}/api/tags", timeout=2.0)
        if status == 200:
            emit_progress("installing_ollama", 42.0, "Servidor Ollama loopback (127.0.0.1:11434) ativo.")
            return
    except Exception:
        pass

    emit_progress("installing_ollama", 41.0, "Iniciando daemon `ollama serve` em 127.0.0.1:11434...")
    env = dict(os.environ)
    env["OLLAMA_HOST"] = f"127.0.0.1:{port}"
    env["OLLAMA_NO_CLOUD"] = "1"
    env["OLLAMA_CONTEXT_LENGTH"] = str(context_length)
    env["OLLAMA_NUM_PARALLEL"] = "1"
    env["OLLAMA_MAX_LOADED_MODELS"] = "1"
    env["OLLAMA_KEEP_ALIVE"] = "10m"

    log_f = open("/tmp/aihub_ollama.log", "a", encoding="utf-8")
    subprocess.Popen(
        ["ollama", "serve"],
        stdout=log_f,
        stderr=log_f,
        env=env,
        start_new_session=True,
    )

    deadline = time.monotonic() + 25.0
    while time.monotonic() < deadline:
        try:
            st, _ = _http_json("GET", f"{base_url}/api/tags", timeout=2.0)
            if st == 200:
                emit_progress("installing_ollama", 42.0, "Daemon Ollama pronto em loopback.")
                return
        except Exception:
            time.sleep(0.6)
    raise RuntimeError("Daemon `ollama serve` não respondeu em 127.0.0.1 dentro do tempo limite.")


def stream_ollama_pull(base_url: str, model_id: str) -> float:
    """Faz pull via HTTP streaming (/api/pull) emitindo porcentagem real, GBs, MB/s e ETA."""
    emit_progress("pulling_model", 43.0, f"Consultando manifesto oficial do modelo {model_id}...")
    req = urllib.request.Request(
        f"{base_url}/api/pull",
        data=json.dumps({"name": model_id, "stream": True}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    t0 = time.monotonic()
    last_emit = 0.0
    layer_totals: dict[str, int] = {}
    layer_completed: dict[str, int] = {}

    with urllib.request.urlopen(req, timeout=780) as resp:
        for raw_line in resp:
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            doc = json.loads(line)
            if doc.get("error"):
                raise RuntimeError(f"Erro no pull de {model_id}: {doc['error']}")

            status_txt = str(doc.get("status") or "")
            digest = doc.get("digest")
            tot = doc.get("total")
            comp = doc.get("completed")

            if digest and isinstance(tot, int) and tot > 0:
                layer_totals[digest] = tot
                if isinstance(comp, int):
                    layer_completed[digest] = min(tot, comp)

            now = time.monotonic()
            if now - last_emit >= 0.7 or status_txt == "success":
                last_emit = now
                sum_total = sum(layer_totals.values())
                sum_done = sum(layer_completed.values())

                if sum_total > 0:
                    frac = min(1.0, sum_done / sum_total)
                    # Mapeia download entre 43% e 88% do progresso global da conexão
                    overall_pct = 43.0 + (frac * 45.0)
                    elapsed = max(0.2, now - t0)
                    bps = sum_done / elapsed
                    speed_mbps = bps / (1024 * 1024)
                    rem_bytes = max(0, sum_total - sum_done)
                    eta_sec = int(rem_bytes / bps) if bps > 50_000 else None
                    gb_done = sum_done / (1024**3)
                    gb_tot = sum_total / (1024**3)
                    emit_progress(
                        "pulling_model",
                        overall_pct,
                        f"Baixando {model_id}: {gb_done:.2f} / {gb_tot:.2f} GB ({speed_mbps:.0f} MB/s)",
                        eta_seconds=eta_sec,
                        bytes_done=sum_done,
                        bytes_total=sum_total,
                        speed_mbps=speed_mbps,
                    )
                else:
                    emit_progress("pulling_model", 44.0, f"Preparando {model_id}: {status_txt}")

    return round(time.monotonic() - t0, 2)


def pull_and_verify_model(model_id: str, context_length: int, port: int = 11434) -> dict[str, Any]:
    if ":cloud" in model_id.lower() or model_id.lower().endswith("-cloud"):
        raise ValueError(f"Modelo ':cloud' proibido: {model_id}")

    disk_free_gib = shutil.disk_usage("/content" if os.path.exists("/content") else "/").free / (1024**3)
    if disk_free_gib < 8.0:
        raise RuntimeError(f"Espaço em disco insuficiente na VM ({disk_free_gib:.2f} GiB livres).")

    base_url = f"http://127.0.0.1:{port}"
    pull_seconds = stream_ollama_pull(base_url, model_id)

    st_tags, tags_doc = _http_json("GET", f"{base_url}/api/tags", timeout=10.0)
    if st_tags != 200:
        raise RuntimeError(f"Endpoint /api/tags falhou com status {st_tags}")

    digest = ""
    size_bytes = 0
    for item in tags_doc.get("models", []):
        if item.get("name") == model_id or item.get("model") == model_id:
            digest = item.get("digest", "")
            size_bytes = int(item.get("size") or 0)
            break

    # O Ollama não informa quanto já carregou: mostre o tempo real, sem porcentagem inventada.
    size_label = f" ({size_bytes / 1024**3:.1f} GB)" if size_bytes > 0 else ""
    stop_warmup_hb = threading.Event()

    def _warmup_heartbeat() -> None:
        t_w0 = time.monotonic()
        while not stop_warmup_hb.wait(1.5):
            el = time.monotonic() - t_w0
            emit_progress(
                "warming_vram",
                89.0,
                f"Carregando {model_id}{size_label} na GPU e testando uma resposta há {int(el)} s",
            )

    emit_progress("warming_vram", 89.0, f"Carregando {model_id}{size_label} na GPU…")
    hb_thread = threading.Thread(target=_warmup_heartbeat, daemon=True)
    hb_thread.start()

    smoke_payload = {
        "model": model_id,
        "messages": [
            {
                "role": "user",
                "content": "Chame a ferramenta `ping_workspace` passando `target='fixture'`.",
            }
        ],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "ping_workspace",
                    "description": "Verifica disponibilidade do workspace de teste",
                    "parameters": {
                        "type": "object",
                        "properties": {"target": {"type": "string"}},
                        "required": ["target"],
                    },
                },
            }
        ],
        "max_tokens": 1024,
        "temperature": 0.0,
        "options": {"num_ctx": min(context_length, 16384)},
    }
    try:
        st_chat, chat_doc = _http_json("POST", f"{base_url}/v1/chat/completions", smoke_payload, timeout=360.0)
    finally:
        stop_warmup_hb.set()
        hb_thread.join(timeout=1.0)

    if st_chat != 200 or not isinstance(chat_doc, dict):
        raise RuntimeError(f"Falha no smoke test /v1/chat/completions ({st_chat}): {str(chat_doc)[:300]}")

    choices = chat_doc.get("choices") or []
    msg = (choices[0].get("message") or {}) if choices else {}
    tool_calls = msg.get("tool_calls") or []
    tool_ok = False
    if tool_calls:
        fn = tool_calls[0].get("function") or {}
        try:
            parsed_args = json.loads(fn.get("arguments", "{}"))
            tool_ok = fn.get("name") == "ping_workspace" and parsed_args == {"target": "fixture"}
        except Exception:
            tool_ok = False

    result = "Chamada de ferramenta validada." if tool_ok else "Chamada de ferramenta não confirmada."
    emit_progress("warming_vram", 97.5, f"Modelo {model_id} carregado. {result}")
    return {
        "model": model_id,
        "digest": digest,
        "pull_seconds": pull_seconds,
        "chat_completions_ok": True,
        "tool_calling_verified": tool_ok,
        "assistant_reply_present": bool(msg.get("content") or tool_calls),
    }


def main() -> int:
    engine = os.environ.get("AIHUB_ENGINE", "ollama").strip().lower()
    model_id = os.environ.get("AIHUB_MODEL", "qwen3.5:9b").strip()
    ctx_len = int(os.environ.get("AIHUB_CONTEXT_LENGTH", "16384"))
    port = int(os.environ.get("AIHUB_PORT", "11434"))

    if engine != "ollama":
        print(json.dumps({"ok": False, "error": f"Motor '{engine}' não habilitado no perfil MVP; use 'ollama'."}))
        return 1

    version = ensure_ollama_installed()
    ensure_ollama_daemon_running(context_length=ctx_len, port=port)
    verify = pull_and_verify_model(model_id=model_id, context_length=ctx_len, port=port)

    result = {
        "ok": True,
        "engine": "ollama",
        "ollama_version": version,
        "bind": f"127.0.0.1:{port}",
        "context_length": ctx_len,
        **verify,
    }
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
