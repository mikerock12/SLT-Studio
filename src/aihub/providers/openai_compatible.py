"""Validação OpenAI Chat Completions e tradução oficial Responses API (/v1/responses) sem armazenamento de prompts."""

from __future__ import annotations

import json
import time
import uuid
from typing import Any

from aihub.providers.ollama import GatewayPolicyError


def validate_and_normalize_chat_request(
    payload: dict[str, Any],
    *,
    allowed_model: str | None,
    max_context_length: int,
    max_output_tokens: int,
) -> dict[str, Any]:
    """Valida payload `/v1/chat/completions` quanto a modelo, contexto estimado e tokens de saída."""
    model = str(payload.get("model") or "").strip()
    if not model:
        raise GatewayPolicyError(400, "missing_model", "Campo 'model' é obrigatório.")
    if ":cloud" in model.lower() or model.lower().endswith("-cloud"):
        raise GatewayPolicyError(
            403, "cloud_model_forbidden", f"Modelo '{model}' bloqueado: fallback para ':cloud' proibido."
        )
    if allowed_model and model != allowed_model:
        raise GatewayPolicyError(
            400,
            "model_mismatch",
            f"Modelo solicitado '{model}' difere do modelo ativo na sessão ('{allowed_model}').",
        )

    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        raise GatewayPolicyError(400, "invalid_format", "Campo 'messages' deve ser uma lista não vazia.")

    # Estimativa heurística conservadora (~3.5 chars/token) para barrar estouro óbvio de contexto antes de OOM
    approx_chars = sum(len(json.dumps(m, ensure_ascii=False)) for m in messages)
    approx_prompt_tokens = approx_chars // 3
    if approx_prompt_tokens > max_context_length:
        raise GatewayPolicyError(
            400,
            "context_exceeded",
            f"Prompt estimado (~{approx_prompt_tokens} tokens) excede o limite de contexto da sessão ({max_context_length}).",
        )

    out = dict(payload)
    req_max = out.get("max_tokens") or out.get("max_completion_tokens")
    if req_max is not None and int(req_max) > max_output_tokens:
        out["max_tokens"] = max_output_tokens
    elif req_max is None:
        out["max_tokens"] = max_output_tokens

    # Evita que modelos 'thinking' (ex.: qwen3.5) esgotem max_tokens apenas no bloco interno de raciocínio
    if "reasoning_effort" not in out:
        out["reasoning_effort"] = "low"

    # Repassa num_ctx seguro para motores compatíveis com Ollama
    opts = dict(out.get("options") or {})
    opts.setdefault("num_ctx", max_context_length)
    out["options"] = opts
    return out


def inspect_chat_completion_metrics(resp_json: dict[str, Any]) -> dict[str, Any]:
    """Extrai contagem de tokens e valida integridade JSON de tool_calls sem reter conteúdo de código/prompt."""
    usage = resp_json.get("usage") or {}
    prompt_tokens = usage.get("prompt_tokens")
    completion_tokens = usage.get("completion_tokens")

    tool_calls_count = 0
    tool_calls_valid = True
    for choice in resp_json.get("choices") or []:
        msg = choice.get("message") or {}
        tcs = msg.get("tool_calls") or []
        for tc in tcs:
            tool_calls_count += 1
            fn = tc.get("function") or {}
            args_raw = fn.get("arguments", "{}")
            if not fn.get("name"):
                tool_calls_valid = False
            if isinstance(args_raw, str):
                try:
                    parsed = json.loads(args_raw)
                    if not isinstance(parsed, dict):
                        tool_calls_valid = False
                except Exception:
                    tool_calls_valid = False
            elif not isinstance(args_raw, dict):
                tool_calls_valid = False

    return {
        "prompt_tokens": int(prompt_tokens) if prompt_tokens is not None else None,
        "completion_tokens": int(completion_tokens) if completion_tokens is not None else None,
        "tool_calls_count": tool_calls_count,
        "tool_calls_valid": tool_calls_valid,
    }


def responses_request_to_chat_request(payload: dict[str, Any]) -> dict[str, Any]:
    """Converte requisição OpenAI Responses API (`/v1/responses`) para `/v1/chat/completions`."""
    messages: list[dict[str, Any]] = []
    instructions = payload.get("instructions")
    if isinstance(instructions, str) and instructions.strip():
        messages.append({"role": "system", "content": instructions})

    raw_input = payload.get("input")
    if isinstance(raw_input, str):
        messages.append({"role": "user", "content": raw_input})
    elif isinstance(raw_input, list):
        for item in raw_input:
            if isinstance(item, str):
                messages.append({"role": "user", "content": item})
                continue
            if not isinstance(item, dict):
                continue
            item_type = item.get("type", "message")
            if item_type == "function_call_output":
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": item.get("call_id") or item.get("id") or "call_0",
                        "content": str(item.get("output", "")),
                    }
                )
            elif item_type == "function_call":
                messages.append(
                    {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": item.get("call_id") or item.get("id") or "call_0",
                                "type": "function",
                                "function": {
                                    "name": item.get("name", ""),
                                    "arguments": item.get("arguments", "{}"),
                                },
                            }
                        ],
                    }
                )
            else:
                role = item.get("role", "user")
                content = item.get("content", "")
                if isinstance(content, list):
                    text_parts = [
                        part.get("text", "")
                        for part in content
                        if isinstance(part, dict) and part.get("type") in ("input_text", "output_text", "text")
                    ]
                    content = "\n".join(p for p in text_parts if p)
                messages.append({"role": role, "content": str(content)})

    if not messages:
        raise GatewayPolicyError(400, "invalid_format", "Campo 'input' inválido ou vazio para Responses API.")

    chat_tools: list[dict[str, Any]] = []
    for t in payload.get("tools") or []:
        if not isinstance(t, dict):
            continue
        if t.get("type") == "function":
            if "function" in t and isinstance(t["function"], dict):
                chat_tools.append(t)
            else:
                chat_tools.append(
                    {
                        "type": "function",
                        "function": {
                            "name": t.get("name", ""),
                            "description": t.get("description", ""),
                            "parameters": t.get("parameters") or {"type": "object", "properties": {}},
                        },
                    }
                )

    chat_req: dict[str, Any] = {
        "model": payload.get("model"),
        "messages": messages,
        "stream": False,
    }
    if chat_tools:
        chat_req["tools"] = chat_tools
    if payload.get("max_output_tokens") is not None:
        chat_req["max_tokens"] = int(payload["max_output_tokens"])
    if payload.get("temperature") is not None:
        chat_req["temperature"] = payload["temperature"]
    return chat_req


def chat_response_to_responses_object(chat_resp: dict[str, Any], model: str) -> dict[str, Any]:
    """Converte resposta `/v1/chat/completions` para formato estruturado da Responses API."""
    resp_id = f"resp_{uuid.uuid4().hex[:24]}"
    created_at = int(time.time())
    output_items: list[dict[str, Any]] = []
    output_text_parts: list[str] = []

    choices = chat_resp.get("choices") or []
    first_msg = (choices[0].get("message") or {}) if choices else {}
    content = first_msg.get("content")
    if isinstance(content, str) and content:
        output_text_parts.append(content)
        output_items.append(
            {
                "id": f"msg_{uuid.uuid4().hex[:16]}",
                "type": "message",
                "status": "completed",
                "role": "assistant",
                "content": [
                    {
                        "type": "output_text",
                        "text": content,
                        "annotations": [],
                    }
                ],
            }
        )

    for tc in first_msg.get("tool_calls") or []:
        fn = tc.get("function") or {}
        call_id = tc.get("id") or f"call_{uuid.uuid4().hex[:16]}"
        args_val = fn.get("arguments", "{}")
        if not isinstance(args_val, str):
            args_val = json.dumps(args_val, ensure_ascii=False)
        output_items.append(
            {
                "id": f"fc_{uuid.uuid4().hex[:16]}",
                "type": "function_call",
                "status": "completed",
                "call_id": call_id,
                "name": fn.get("name", ""),
                "arguments": args_val,
            }
        )

    usage = chat_resp.get("usage") or {}
    in_tok = int(usage.get("prompt_tokens") or 0)
    out_tok = int(usage.get("completion_tokens") or 0)

    return {
        "id": resp_id,
        "object": "response",
        "created_at": created_at,
        "status": "completed",
        "model": model,
        "output": output_items,
        "output_text": "\n".join(output_text_parts),
        "usage": {
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "total_tokens": in_tok + out_tok,
        },
    }


def responses_object_to_sse_stream(resp_obj: dict[str, Any]) -> str:
    """Serializa objeto Responses API em eventos SSE compatíveis quando o cliente pede `stream: true`."""
    events: list[tuple[str, dict[str, Any]]] = [
        ("response.created", {"type": "response.created", "response": {**resp_obj, "status": "in_progress", "output": []}}),
    ]
    for idx, item in enumerate(resp_obj.get("output") or []):
        events.append(
            (
                "response.output_item.added",
                {"type": "response.output_item.added", "output_index": idx, "item": item},
            )
        )
        if item.get("type") == "message":
            for c_idx, part in enumerate(item.get("content") or []):
                txt = part.get("text", "")
                if txt:
                    events.append(
                        (
                            "response.output_text.delta",
                            {
                                "type": "response.output_text.delta",
                                "item_id": item["id"],
                                "output_index": idx,
                                "content_index": c_idx,
                                "delta": txt,
                            },
                        )
                    )
        events.append(
            (
                "response.output_item.done",
                {"type": "response.output_item.done", "output_index": idx, "item": item},
            )
        )
    events.append(("response.completed", {"type": "response.completed", "response": resp_obj}))

    chunks: list[str] = []
    for ev_name, data in events:
        chunks.append(f"event: {ev_name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n")
    return "".join(chunks)
