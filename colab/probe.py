#!/usr/bin/env python3
"""Sonda de hardware real na VM do Google Colab (Fase C).

Coleta GPU(s), VRAM por dispositivo em MiB (sem somar VRAM ingenuamente),
compute capability, driver, CUDA, RAM e disco livre em /content.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
from typing import Any


def _run(cmd: list[str]) -> tuple[int, str]:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15, check=False)
        return proc.returncode, (proc.stdout or "").strip()
    except Exception:
        return 1, ""


def _sanitize_uuid(raw_uuid: str) -> str:
    val = raw_uuid.strip()
    if not val:
        return "unknown"
    digest = hashlib.sha256(val.encode("utf-8")).hexdigest()[:10]
    return f"gpu-{digest}"


def probe_gpus() -> tuple[list[dict[str, Any]], str, bool]:
    rc, out = _run(
        [
            "nvidia-smi",
            "--query-gpu=index,name,uuid,memory.total,memory.free,driver_version,compute_cap",
            "--format=csv,noheader,nounits",
        ]
    )
    gpus: list[dict[str, Any]] = []
    if rc == 0 and out:
        for line in out.splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 6:
                total_mib = int(float(parts[3]))
                free_mib = int(float(parts[4]))
                gpus.append(
                    {
                        "index": int(parts[0]),
                        "name": parts[1],
                        "uuid_sanitized": _sanitize_uuid(parts[2]),
                        "memory_total_mib": total_mib,
                        "memory_free_mib": free_mib,
                        "memory_total_gib": round(total_mib / 1024.0, 2),
                        "memory_free_gib": round(free_mib / 1024.0, 2),
                        "driver_version": parts[5],
                        "compute_capability": parts[6] if len(parts) > 6 else "",
                    }
                )

    cuda_version = ""
    rc_smi, smi_header = _run(["nvidia-smi"])
    if rc_smi == 0 and smi_header:
        m = re.search(r"CUDA Version:\s*([0-9.]+)", smi_header)
        if m:
            cuda_version = m.group(1)

    has_nvlink = False
    if len(gpus) > 1:
        rc_topo, topo_out = _run(["nvidia-smi", "topo", "-m"])
        if rc_topo == 0 and "NV" in topo_out:
            has_nvlink = True

    return gpus, cuda_version, has_nvlink


def probe_ram_mib() -> tuple[int, int]:
    total_mib = 0
    avail_mib = 0
    meminfo = "/proc/meminfo"
    if os.path.exists(meminfo):
        with open(meminfo, "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    total_mib = int(line.split()[1]) // 1024
                elif line.startswith("MemAvailable:"):
                    avail_mib = int(line.split()[1]) // 1024
    return total_mib, avail_mib


def probe_cpu() -> dict[str, Any]:
    rc, out = _run(["lscpu"])
    model_name = platform.processor() or "unknown"
    cores = os.cpu_count() or 1
    if rc == 0 and out:
        for line in out.splitlines():
            if "Model name:" in line:
                model_name = line.split(":", 1)[1].strip()
                break
    return {
        "architecture": platform.machine(),
        "model": model_name,
        "logical_cpus": cores,
    }


def main() -> int:
    gpus, cuda_ver, has_nvlink = probe_gpus()
    ram_total_mib, ram_free_mib = probe_ram_mib()
    target_dir = "/content" if os.path.exists("/content") else "/"
    disk = shutil.disk_usage(target_dir)

    # Regra da Fase C: nunca somar VRAM de múltiplas GPUs ingenuamente!
    max_single_gpu_free_mib = max((g["memory_free_mib"] for g in gpus), default=0)

    report = {
        "python_version": sys.version.split()[0],
        "platform": platform.platform(),
        "cpu": probe_cpu(),
        "gpu_count": len(gpus),
        "gpus": gpus,
        "cuda_version": cuda_ver,
        "multi_gpu_nvlink": has_nvlink,
        "effective_single_device_free_vram_mib": max_single_gpu_free_mib,
        "effective_single_device_free_vram_gib": round(max_single_gpu_free_mib / 1024.0, 2),
        "ram_total_mib": ram_total_mib,
        "ram_free_mib": ram_free_mib,
        "ram_total_gib": round(ram_total_mib / 1024.0, 2),
        "ram_free_gib": round(ram_free_mib / 1024.0, 2),
        "disk_path": target_dir,
        "disk_total_gib": round(disk.total / (1024**3), 2),
        "disk_free_gib": round(disk.free / (1024**3), 2),
    }
    print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    # O CLI executa em um kernel Jupyter compartilhado, sem encerrar o interpretador.
    main()
