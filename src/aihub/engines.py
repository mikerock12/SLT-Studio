"""Onde o modelo roda quando não há máquina do Colab conectada.

O padrão é sempre o Google Colab com CCUs. As opções abaixo só valem quando a
pessoa escolhe uma delas nos Ajustes e nenhuma VM do Colab está ativa:

* ``local``: Ollama no próprio PC, se a placa de vídeo comportar o modelo.
* ``ssh``: um servidor com GPU que a pessoa mesma criou (Google Cloud, outro
  provedor ou uma máquina dela), alcançado por um túnel SSH só em 127.0.0.1.
  O Studio não cria, liga nem paga servidores: eles são cobrados à parte.
* ``api``: a API paga de um provedor, com a chave da própria pessoa, guardada
  no cofre local (DPAPI). A cobrança é na conta dela junto ao provedor.

Nada disso é um fallback automático: sem escolha explícita, nada muda.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Any

import httpx

from aihub import preferences, secret_store
from aihub.settings import sanitize_text, win_no_window_kwargs

# Provedores com endpoint compatível com /v1/chat/completions, todos oficiais.
PROVIDERS: dict[str, dict[str, str]] = {
    "openai": {"name": "OpenAI", "base_url": "https://api.openai.com/v1",
               "keys_page": "https://platform.openai.com/api-keys"},
    "anthropic": {"name": "Anthropic (Claude)", "base_url": "https://api.anthropic.com/v1",
                  "keys_page": "https://console.anthropic.com/settings/keys"},
    "gemini": {"name": "Google Gemini", "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
               "keys_page": "https://aistudio.google.com/apikey"},
    "xai": {"name": "xAI (Grok)", "base_url": "https://api.x.ai/v1",
            "keys_page": "https://console.x.ai/"},
    "moonshot": {"name": "Moonshot (Kimi)", "base_url": "https://api.moonshot.ai/v1",
                 "keys_page": "https://platform.moonshot.ai/console/api-keys"},
    "deepseek": {"name": "DeepSeek", "base_url": "https://api.deepseek.com/v1",
                 "keys_page": "https://platform.deepseek.com/api_keys"},
    "minimax": {"name": "MiniMax", "base_url": "https://api.minimax.io/v1",
                "keys_page": "https://platform.minimax.io/user-center/basic-information/interface-key"},
    "openrouter": {"name": "OpenRouter", "base_url": "https://openrouter.ai/api/v1",
                   "keys_page": "https://openrouter.ai/settings/keys"},
}
TARGETS = ("colab", "local", "ssh", "api")
_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,120}$")
_HOST_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")
_USER_RE = re.compile(r"^[a-z_][a-z0-9_.-]{0,31}$")
SSH_LOCAL_PORT = 11437


def secret_name(provider: str) -> str:
    if provider not in PROVIDERS:
        raise ValueError("Provedor desconhecido.")
    return f"api-{provider}"


# --- Preferência de motor ----------------------------------------------------------------

def load_engine(settings) -> dict[str, Any]:
    return preferences.load(settings)["engine"]


def save_engine(settings, target: str, *, model: str = "", provider: str = "",
                ssh_host: str = "", ssh_user: str = "", ssh_port: int = 22, ssh_key: str = "") -> dict[str, Any]:
    if target not in TARGETS:
        raise ValueError("Motor inválido.")
    model = (model or "").strip()
    if target != "colab" and not _MODEL_RE.fullmatch(model):
        raise ValueError("Informe o nome do modelo como aparece no provedor ou no Ollama.")
    if ":cloud" in model.lower() or model.lower().endswith("-cloud"):
        raise ValueError("Modelos ':cloud' são proibidos.")
    if target == "api":
        secret_name(provider)
        if not secret_store.load_secret(settings, secret_name(provider)):
            raise ValueError("Salve a chave de API deste provedor antes de usá-lo.")
    if target == "ssh":
        if not _HOST_RE.fullmatch(ssh_host or "") or not _USER_RE.fullmatch(ssh_user or ""):
            raise ValueError("Informe o endereço e o usuário do servidor SSH.")
        if not 1 <= int(ssh_port) <= 65535:
            raise ValueError("Porta SSH inválida.")
        if ssh_key and not Path(ssh_key).is_file():
            raise ValueError("Arquivo da chave SSH não encontrado.")
    engine = {"target": target, "model": model if target != "colab" else "",
              "provider": provider if target == "api" else "",
              "ssh": {"host": ssh_host, "user": ssh_user, "port": int(ssh_port), "key": ssh_key}
              if target == "ssh" else {"host": "", "user": "", "port": 22, "key": ""}}
    preferences.update(settings, "engine", engine)
    return engine


# --- Chaves de API -----------------------------------------------------------------------

def providers_status(settings) -> list[dict[str, Any]]:
    return [{"id": pid, "name": p["name"], "keys_page": p["keys_page"],
             **secret_store.describe_secret(settings, secret_name(pid))} for pid, p in PROVIDERS.items()]


def save_api_key(settings, provider: str, key: str) -> dict[str, Any]:
    secret_store.save_secret(settings, secret_name(provider), key)
    return secret_store.describe_secret(settings, secret_name(provider))


def delete_api_key(settings, provider: str) -> bool:
    engine = load_engine(settings)
    if engine.get("target") == "api" and engine.get("provider") == provider:
        save_engine(settings, "colab")
    return secret_store.delete_secret(settings, secret_name(provider))


def api_request_parts(settings, provider: str) -> tuple[str, dict[str, str]]:
    key = secret_store.load_secret(settings, secret_name(provider))
    if not key:
        raise RuntimeError("Chave de API ausente. Salve a chave nos Ajustes.")
    headers = {"Authorization": f"Bearer {key}"}
    if provider == "openrouter":
        headers["X-Title"] = "SLT Studio"
    return PROVIDERS[provider]["base_url"], headers


def list_provider_models(settings, provider: str, timeout: float = 15.0) -> list[str]:
    """Lista os modelos que a chave enxerga (GET /models); não gera texto nem gasta tokens."""
    base, headers = api_request_parts(settings, provider)
    try:
        resp = httpx.get(f"{base}/models", headers=headers, timeout=timeout)
    except httpx.HTTPError as exc:
        raise RuntimeError("Não foi possível falar com " + PROVIDERS[provider]["name"] + ".") from exc
    if resp.status_code in (401, 403):
        raise RuntimeError("A chave foi recusada pelo provedor.")
    if resp.status_code >= 400:
        raise RuntimeError(f"O provedor respondeu com erro {resp.status_code}.")
    data = resp.json().get("data") or []
    return sorted({str(m.get("id")) for m in data if isinstance(m, dict) and m.get("id")})[:500]


# --- GPU local ---------------------------------------------------------------------------

def detect_local_gpus(run=subprocess.run) -> list[dict[str, Any]]:
    """Placas NVIDIA visíveis por nvidia-smi. Sem NVIDIA, a lista vem vazia (só CPU)."""
    exe = shutil.which("nvidia-smi")
    if not exe:
        return []
    try:
        proc = run([exe, "--query-gpu=name,memory.total,memory.free", "--format=csv,noheader,nounits"],
                   capture_output=True, text=True, timeout=10, check=False, **win_no_window_kwargs())
    except (OSError, subprocess.TimeoutExpired):
        return []
    gpus = []
    for line in (proc.stdout or "").splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) == 3:
            try:
                gpus.append({"name": parts[0], "vram_total_gib": round(int(parts[1]) / 1024, 1),
                             "vram_free_gib": round(int(parts[2]) / 1024, 1)})
            except ValueError:
                continue
    return gpus


def local_fit(models, gpus) -> list[dict[str, Any]]:
    """Quais modelos de chat cabem na placa local (estimativa, sem baixar nada)."""
    free = max((g["vram_free_gib"] for g in gpus), default=0.0)
    out = []
    for m in models:
        if free >= m.min_free_vram_gib:
            mode = "gpu"
        elif m.download_size_gb <= 6.0:
            mode = "cpu_lento"
        else:
            mode = "nao_cabe"
        out.append({"id": m.id, "mode": mode, "min_free_vram_gib": m.min_free_vram_gib})
    return out


# --- Servidor próprio por SSH ------------------------------------------------------------

class SSHTunnel:
    """Túnel `ssh -N -L 127.0.0.1:PORTA:127.0.0.1:11434` para o Ollama do servidor da pessoa.

    Usa o OpenSSH do sistema, exige a chave do servidor já conhecida (StrictHostKeyChecking)
    e só abre a porta em 127.0.0.1. Nunca liga, cria nem paga o servidor.
    """

    def __init__(self, popen=subprocess.Popen) -> None:
        self._popen = popen
        self._proc = None
        self._lock = threading.Lock()

    def command(self, ssh: dict[str, Any], local_port: int = SSH_LOCAL_PORT) -> list[str]:
        exe = shutil.which("ssh") or "ssh"
        cmd = [exe, "-N", "-o", "ExitOnForwardFailure=yes", "-o", "StrictHostKeyChecking=yes",
               "-o", "ServerAliveInterval=30", "-o", "BatchMode=yes",
               "-L", f"127.0.0.1:{local_port}:127.0.0.1:11434", "-p", str(int(ssh["port"]))]
        if ssh.get("key"):
            cmd += ["-i", str(ssh["key"])]
        cmd.append(f"{ssh['user']}@{ssh['host']}")
        return cmd

    def ensure(self, ssh: dict[str, Any]) -> None:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return
            self._proc = self._popen(self.command(ssh), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.PIPE, **win_no_window_kwargs())

    def stop(self) -> None:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                self._proc.terminate()
            self._proc = None

    def error(self) -> str:
        proc = self._proc
        if proc is None or proc.poll() is None or proc.stderr is None:
            return ""
        try:
            return sanitize_text(proc.stderr.read()[-400:])
        except Exception:
            return ""


def describe(settings, models) -> dict[str, Any]:
    gpus = detect_local_gpus()
    return {
        "engine": load_engine(settings),
        "providers": providers_status(settings),
        "local_gpus": gpus,
        "local_fit": local_fit(models, gpus),
    }


def to_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False)
