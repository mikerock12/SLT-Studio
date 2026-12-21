"""Backend local opcional (Ollama em loopback com modelos em D:\\SLT-Studio\\models\\ollama)."""

from __future__ import annotations

from typing import Any

import httpx

from aihub.settings import AppSettings, sanitize_text


class LocalOllamaBackend:
    def __init__(self, settings: AppSettings) -> None:
        self.settings = settings
        self.base_url = settings.local.ollama_base_url.rstrip("/")

    def check_health(self) -> dict[str, Any]:
        if not self.settings.hub.enable_local_backend:
            return {
                "enabled": False,
                "reachable": False,
                "models": [],
                "models_dir": str(self.settings.storage.models_dir),
                "note": "Backend local desabilitado por padrão (host sem GPU dedicada; prioridade Google Colab).",
            }
        try:
            with httpx.Client(timeout=3.0) as client:
                resp = client.get(f"{self.base_url}/api/tags")
                resp.raise_for_status()
                data = resp.json()
                models = [m.get("name", "") for m in data.get("models", [])]
                return {
                    "enabled": True,
                    "reachable": True,
                    "models": models,
                    "models_dir": str(self.settings.storage.models_dir),
                }
        except Exception as exc:
            return {
                "enabled": True,
                "reachable": False,
                "models": [],
                "models_dir": str(self.settings.storage.models_dir),
                "error": sanitize_text(str(exc)),
            }
