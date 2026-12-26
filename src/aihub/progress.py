"""Etapas reais de um pedido do chat: o que roda agora, há quanto tempo e quanto falta.

Regras: porcentagem só quando existe uma medida (bytes ou passos). Tempo restante só
quando há passos medidos ou execuções anteriores do mesmo modelo na mesma GPU.
"""
from __future__ import annotations

import json
import statistics
import time
from typing import Any

MAX_STAGES = 14
# Campos internos em relógio monotônico. Nunca saem pela API: viram segundos decorridos.
CLOCKS = ("started_at", "phase_at", "signal_at", "eta_at", "ccu_since")


def public(progress: dict[str, Any], now: float | None = None) -> dict[str, Any]:
    """Cópia para a tela, com os tempos calculados no momento da leitura."""
    now = time.monotonic() if now is None else now
    out = dict(progress)
    started, phase, signal, eta_at, since = (out.pop(key, None) for key in CLOCKS)
    rate, balance = out.pop("ccu_rate", None), out.pop("ccu_balance", None)
    live = bool(out.get("active"))
    out["elapsed_seconds"] = round(now - started, 1) if live and started else 0
    out["phase_seconds"] = round(now - phase, 1) if live and phase else 0
    out["signal_age_seconds"] = round(now - signal, 1) if live and signal else None
    eta = out.get("eta_seconds")
    out["eta_seconds"] = max(0, round(eta - (now - eta_at))) if live and eta is not None and eta_at else None
    # Gasto da geração: taxa da máquina vezes o tempo. Sem taxa ou sem previsão, fica sem número.
    left = rate * out["eta_seconds"] / 3600 if rate and out["eta_seconds"] is not None else None
    out["ccu_spent"] = round(rate * (now - since) / 3600, 3) if live and rate and since is not None else None
    out["ccu_total"] = round(out["ccu_spent"] + left, 3) if out["ccu_spent"] is not None and left is not None else None
    out["ccu_short"] = out["ccu_total"] is not None and balance is not None and left > balance
    return out


class StageTracker:
    def __init__(self, progress, *, expected=None, clock=time.monotonic):
        self.progress = progress
        self.expected = expected or {}
        self.clock = clock
        self.seconds: dict[str, float] = {}
        self.current: str | None = None
        self.started = clock()
        self.marks: list[tuple[int, float]] = []

    def _close(self) -> list[dict[str, Any]]:
        stages = [dict(s) for s in self.progress.get("stages") or []]
        if self.current:
            spent = self.clock() - self.started
            self.seconds[self.current] = self.seconds.get(self.current, 0) + spent
            if stages:
                stages[-1].update(status="done", seconds=round(spent, 1))
        return stages

    def stage(self, name: str, label: str, detail: str = "", **extra) -> None:
        """Começa uma etapa. A mesma etapa repetida só atualiza o texto."""
        if name == self.current:
            self.progress.update(detail=detail or label, **extra)
            return
        stages = self._close()
        self.current, self.started, self.marks = name, self.clock(), []
        stages.append({"id": name, "label": label, "status": "active"})
        eta, scope = self._eta()
        self.progress.update(phase=name, phase_label=label, detail=detail or label, phase_at=self.started,
                             stages=stages[-MAX_STAGES:],
                             **{"percent": None, "eta_seconds": eta, "eta_scope": scope,
                                "eta_at": self.started, **extra})

    def measured(self, done: float, total: float, detail: str, *, steps: bool = False, **extra) -> None:
        """Progresso medido. Com `steps`, o ritmo dos últimos passos dá o tempo restante."""
        percent = max(0, min(100, int(100 * done / total))) if total > 0 else None
        now = self.clock()
        left = None
        if steps:
            # Ao voltar de uma queda de conexão, o último passo chega de novo e não conta como ritmo.
            if not self.marks or self.marks[-1][0] != int(done):
                self.marks = [*self.marks, (int(done), now)][-12:]
            # O primeiro passo inclui a ida dos pesos para a GPU e não representa o ritmo.
            real = [m for m in self.marks if m[0] >= 1]
            if len(real) >= 2 and real[-1][0] > real[0][0]:
                left = (real[-1][1] - real[0][1]) / (real[-1][0] - real[0][0]) * (total - done)
                extra["seconds_per_step"] = round((real[-1][1] - real[0][1]) / (real[-1][0] - real[0][0]), 2)
        eta, scope = self._eta(left)
        self.progress.update(percent=percent, detail=detail, eta_seconds=eta, eta_scope=scope, eta_at=now, **extra)

    def _eta(self, left: float | None = None) -> tuple[float | None, str]:
        """Tempo restante e o que ele cobre: o pedido inteiro ou só a etapa medida."""
        if self.current in self.expected:
            names = list(self.expected)
            later = sum(self.expected[n] for n in names[names.index(self.current) + 1:])
            if left is None:
                left = max(0.0, self.expected[self.current] - (self.clock() - self.started))
            return left + later, "total"
        return left, "etapa"

    def signal(self, machine: dict[str, Any] | None = None) -> None:
        """A VM respondeu agora. Guarda também o uso real de GPU e RAM, quando informado."""
        self.progress["signal_at"] = self.clock()
        if machine:
            self.progress["machine"] = machine

    def finish(self) -> dict[str, float]:
        stages = self._close()
        self.current = None
        self.progress["stages"] = stages
        return self.seconds


# --- histórico local de tempos por modelo e GPU (sem prompt, arquivo ou conversa) ---

SCALED = {"generate": ("steps", "pixels"), "decode": ("pixels",), "encode": ("pixels",), "save": ("pixels",)}
UNPREDICTABLE = {"queue", "retry"}  # espera e nova tentativa não se repetem de forma previsível


def _scale(phase: str, row: dict[str, Any], want: dict[str, Any]) -> float:
    factor = 1.0
    for key in SCALED.get(phase, ()):
        factor *= want[key] / max(1, row[key])
    return factor


def expected_seconds(storage, model: str, gpu: str, want: dict[str, Any]) -> dict[str, float]:
    """Mediana das últimas execuções iguais, ajustada a passos e tamanho. Vazio sem histórico."""
    with storage.connect() as db:
        rows = [dict(r) for r in db.execute(
            """SELECT steps, pixels, phases_json FROM generation_timings
               WHERE model_id=? AND gpu=? AND reference=? ORDER BY id DESC LIMIT 5""",
            (model, gpu, int(want["reference"])))]
    if not rows:
        return {}
    for row in rows:
        row["phases"] = json.loads(row["phases_json"])
    return {phase: statistics.median(r["phases"][phase] * _scale(phase, r, want) for r in rows if phase in r["phases"])
            for phase in rows[0]["phases"]}


def remember_seconds(storage, model: str, gpu: str, want: dict[str, Any], seconds: dict[str, float], now: str) -> None:
    phases = {k: round(v, 2) for k, v in seconds.items() if k not in UNPREDICTABLE}
    with storage.connect() as db:
        db.execute("""INSERT INTO generation_timings(model_id,gpu,reference,steps,pixels,phases_json,created_at_utc)
                      VALUES (?,?,?,?,?,?,?)""",
                   (model, gpu, int(want["reference"]), want["steps"], want["pixels"], json.dumps(phases), now))
        db.execute("DELETE FROM generation_timings WHERE id NOT IN (SELECT id FROM generation_timings ORDER BY id DESC LIMIT 300)")
