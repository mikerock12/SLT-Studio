#!/usr/bin/env python3
"""Benchmark enxuto na VM Colab: latência, tokens/s, tool calling e pico de VRAM."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.request
from typing import Any


def _peak_vram_mib() -> int:
    try:
        proc = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return max(int(float(x.strip())) for x in proc.stdout.strip().splitlines())
    except Exception:
        pass
    return 0


def run_trial(base_url: str, model_id: str, context_length: int) -> dict[str, Any]:
    payload = {
        "model": model_id,
        "messages": [
            {
                "role": "system",
                "content": "Você é um assistente de engenharia de software conciso.",
            },
            {
                "role": "user",
                "content": "Use a ferramenta `run_pytest` com `path='tests/test_calc.py'` para validar a correção.",
            },
        ],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "run_pytest",
                    "description": "Executa testes unitários no caminho informado",
                    "parameters": {
                        "type": "object",
                        "properties": {"path": {"type": "string"}},
                        "required": ["path"],
                    },
                },
            }
        ],
        "max_tokens": 1024,
        "temperature": 0.0,
        "options": {"num_ctx": context_length},
    }
    req = urllib.request.Request(
        f"{base_url}/v1/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    t0 = time.monotonic()
    with urllib.request.urlopen(req, timeout=180) as resp:
        raw = resp.read().decode("utf-8")
    wall_sec = round(time.monotonic() - t0, 3)
    doc = json.loads(raw)

    usage = doc.get("usage") or {}
    comp_tokens = int(usage.get("completion_tokens") or 0)
    tps = round(comp_tokens / wall_sec, 2) if wall_sec > 0 and comp_tokens > 0 else None

    msg = ((doc.get("choices") or [{}])[0]).get("message") or {}
    tcs = msg.get("tool_calls") or []
    valid_tc = False
    if tcs:
        fn = tcs[0].get("function") or {}
        try:
            args = json.loads(fn.get("arguments", "{}"))
            valid_tc = fn.get("name") == "run_pytest" and args.get("path") == "tests/test_calc.py"
        except Exception:
            valid_tc = False

    return {
        "model_id": model_id,
        "context_length": context_length,
        "succeeded": bool(msg.get("content") or valid_tc),
        "valid_tool_calls": valid_tc,
        "wall_time_seconds": wall_sec,
        "completion_tokens": comp_tokens,
        "tokens_per_second": tps,
        "peak_vram_mib": _peak_vram_mib(),
    }


def main() -> int:
    model_id = os.environ.get("AIHUB_MODEL", "qwen3.5:9b")
    ctx_len = int(os.environ.get("AIHUB_CONTEXT_LENGTH", "8192"))
    port = int(os.environ.get("AIHUB_PORT", "11434"))
    res = run_trial(f"http://127.0.0.1:{port}", model_id, ctx_len)
    print(json.dumps(res, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
