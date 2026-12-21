"""Validação e adaptação de chamadas nativas Ollama (/api/tags, /api/chat, /api/generate)."""

from __future__ import annotations

from typing import Any


class GatewayPolicyError(Exception):
    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def enforce_ollama_request_limits(
    payload: dict[str, Any],
    *,
    allowed_model: str | None,
    max_context_length: int,
    max_output_tokens: int,
) -> dict[str, Any]:
    """Valida modelo permitido, bloqueia tags `:cloud` e limita contexto/saída no payload Ollama."""
    model = str(payload.get("model") or "").strip()
    if not model:
        raise GatewayPolicyError(400, "missing_model", "Campo 'model' é obrigatório.")
    if ":cloud" in model.lower() or model.lower().endswith("-cloud"):
        raise GatewayPolicyError(
            403, "cloud_model_forbidden", f"Modelo '{model}' bloqueado: tags ':cloud' são proibidas."
        )
    if allowed_model and model != allowed_model:
        raise GatewayPolicyError(
            400,
            "model_mismatch",
            f"Modelo solicitado '{model}' difere do modelo carregado na sessão ativa ('{allowed_model}').",
        )

    out = dict(payload)
    options = dict(out.get("options") or {})

    requested_ctx = options.get("num_ctx")
    if requested_ctx is not None and int(requested_ctx) > max_context_length:
        raise GatewayPolicyError(
            400,
            "context_exceeded",
            f"Contexto solicitado ({requested_ctx}) excede o limite seguro da sessão ({max_context_length}).",
        )
    options["num_ctx"] = int(requested_ctx) if requested_ctx is not None else max_context_length

    requested_predict = options.get("num_predict")
    if requested_predict is None or int(requested_predict) > max_output_tokens:
        options["num_predict"] = max_output_tokens

    out["options"] = options
    return out
