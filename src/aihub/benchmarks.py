"""Benchmark local de imagem e vídeo: tempo medido e nota da pessoa.

Guarda apenas data, GPU, RAM, modelo, resolução, duração do vídeo, tempo de geração e nota.
Pedido, conversa e arquivo gerado não entram, e o registro não aponta para a conversa.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime
from typing import Any

FILE_NAME = "benchmark-midia.json"
KEEP = 2000


def record(storage, model_id: str, gpu: str, ram_mib: float | None, params: dict[str, Any], seconds: dict[str, float]) -> int:
    """Registra uma geração concluída. A espera na fila não conta como tempo do modelo."""
    total = round(sum(v for k, v in seconds.items() if k != "queue"), 1)
    clip = round(params["frames"] / params["fps"], 1) if params.get("frames") and params.get("fps") else None
    with storage.connect() as db:
        cur = db.execute(
            """INSERT INTO media_benchmarks(day,gpu,ram_gib,model_id,width,height,clip_seconds,seconds)
               VALUES (?,?,?,?,?,?,?,?)""",
            (datetime.now().date().isoformat(), re.sub(r"^(NVIDIA|Tesla)\s+", "", gpu or "") or "desconhecida", round(ram_mib / 1024, 1) if ram_mib else None,
             model_id, params["width"], params["height"], clip, total))
        db.execute("DELETE FROM media_benchmarks WHERE id NOT IN (SELECT id FROM media_benchmarks ORDER BY id DESC LIMIT ?)",
                   (KEEP,))
    export(storage)
    return int(cur.lastrowid)


def rate(storage, benchmark_id: int, score: int) -> None:
    if type(score) is not int or not 1 <= score <= 10:
        raise ValueError("A nota vai de 1 a 10.")
    with storage.connect() as db:
        if not db.execute("UPDATE media_benchmarks SET score=? WHERE id=?", (score, benchmark_id)).rowcount:
            raise KeyError("Este resultado não tem registro de tempo.")
    export(storage)


def lookup(storage, benchmark_id: int) -> dict[str, Any] | None:
    with storage.connect() as db:
        row = db.execute("SELECT gpu, seconds, score FROM media_benchmarks WHERE id=?", (benchmark_id,)).fetchone()
    return dict(row) if row else None


def summary(storage) -> dict[str, list[dict[str, Any]]]:
    """Média por modelo, GPU, resolução e duração."""
    with storage.connect() as db:
        rows = db.execute(
            """SELECT model_id, gpu, width, height, clip_seconds, COUNT(*) AS runs,
                      AVG(seconds) AS seconds, AVG(score) AS score, COUNT(score) AS ratings
               FROM media_benchmarks GROUP BY model_id, gpu, width, height, clip_seconds
               ORDER BY runs DESC, MAX(id) DESC""").fetchall()
    result: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        item = dict(row)
        result.setdefault(item.pop("model_id"), []).append(item)
    return result


def export(storage) -> None:
    """Cópia legível na pasta de logs, para a próxima atualização usar sem abrir o banco das conversas."""
    try:
        with storage.connect() as db:
            rows = db.execute("""SELECT day AS data, gpu, ram_gib, model_id AS modelo, width || 'x' || height AS resolucao,
                                        clip_seconds AS duracao_video_s, seconds AS tempo_geracao_s, score AS nota
                                 FROM media_benchmarks ORDER BY id""").fetchall()
        path = storage.logs_dir / FILE_NAME
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps([dict(r) for r in rows], ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(temp, path)
    except OSError:
        pass  # O banco é a fonte. O arquivo é refeito na próxima geração ou nota.
