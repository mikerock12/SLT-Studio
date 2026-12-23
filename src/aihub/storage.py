"""Persistência SQLite com migrações, retenção, proteção ACL e exportação CSV/JSON sanitizada."""

from __future__ import annotations

import csv
import io
import json
import os
import sqlite3
import subprocess
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterator
from zoneinfo import ZoneInfo

from aihub.settings import sanitize_obj, sanitize_text, win_no_window_kwargs

SCHEMA_MIGRATIONS: list[tuple[int, str]] = [
    (
        1,
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            applied_at_utc TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS budget_cycles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            cycle_start_utc TEXT NOT NULL,
            cycle_end_utc TEXT,
            nominal_ccu TEXT NOT NULL,
            monthly_cap_ccu TEXT NOT NULL,
            reserve_ccu TEXT NOT NULL,
            consumed_estimated_ccu TEXT NOT NULL DEFAULT '0',
            consumed_observed_ccu TEXT NOT NULL DEFAULT '0',
            renewals_ccu TEXT NOT NULL DEFAULT '0',
            notes TEXT DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS usage_samples (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sampled_at_utc TEXT NOT NULL,
            source TEXT NOT NULL, -- 'colab_cli', 'manual', 'simulated', 'error'
            metric_kind TEXT NOT NULL, -- 'measured', 'estimated', 'missing', 'renewal'
            balance_ccu TEXT,
            rate_ccu_per_hour TEXT,
            active_assignments INTEGER,
            managed_sessions_count INTEGER DEFAULT 0,
            external_sessions_count INTEGER DEFAULT 0,
            delta_balance_ccu TEXT,
            estimated_interval_ccu TEXT,
            discrepancy_ccu TEXT,
            session_name TEXT,
            raw_excerpt_sanitized TEXT DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_name TEXT NOT NULL UNIQUE,
            profile TEXT NOT NULL,
            backend TEXT NOT NULL, -- 'colab' | 'local'
            requested_gpu TEXT,
            detected_gpu TEXT,
            vram_total_mib INTEGER,
            vram_free_mib INTEGER,
            ram_total_mib INTEGER,
            disk_free_gib REAL,
            engine TEXT,
            model_id TEXT,
            transport TEXT,
            status TEXT NOT NULL, -- 'planned','leased','active','stopping','stopped','unknown','failed'
            created_at_utc TEXT NOT NULL,
            started_at_utc TEXT,
            stopped_at_utc TEXT,
            lease_expires_at_utc TEXT NOT NULL,
            setup_seconds REAL DEFAULT 0,
            active_seconds REAL DEFAULT 0,
            idle_seconds REAL DEFAULT 0,
            initial_balance_ccu TEXT,
            final_balance_ccu TEXT,
            session_cap_ccu TEXT NOT NULL,
            estimated_ccu TEXT DEFAULT '0',
            observed_delta_ccu TEXT,
            attribution_kind TEXT DEFAULT 'measured', -- 'measured','estimated','estimated_with_external_vms','missing'
            stop_reason TEXT DEFAULT '',
            hardware_json TEXT DEFAULT '{}'
        );

        CREATE TABLE IF NOT EXISTS jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_name TEXT,
            agent_name TEXT NOT NULL,
            model_id TEXT NOT NULL,
            started_at_utc TEXT NOT NULL,
            finished_at_utc TEXT,
            status TEXT NOT NULL, -- 'running','succeeded','failed','cancelled','blocked_budget'
            latency_ms REAL,
            ttft_ms REAL,
            prompt_tokens INTEGER,
            completion_tokens INTEGER,
            tool_calls_count INTEGER DEFAULT 0,
            tool_calls_valid INTEGER DEFAULT 1,
            estimated_ccu TEXT DEFAULT '0',
            stop_reason TEXT DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS model_trials (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            recorded_at_utc TEXT NOT NULL,
            session_name TEXT,
            hardware TEXT NOT NULL,
            engine TEXT NOT NULL,
            model_id TEXT NOT NULL,
            context_length INTEGER NOT NULL,
            task_name TEXT NOT NULL,
            succeeded INTEGER NOT NULL,
            valid_tool_calls INTEGER NOT NULL,
            tokens_per_second REAL,
            ttft_ms REAL,
            wall_time_seconds REAL,
            peak_vram_mib INTEGER,
            cpu_offload INTEGER DEFAULT 0,
            setup_download_seconds REAL DEFAULT 0,
            estimated_ccu TEXT DEFAULT '0',
            success_per_ccu REAL,
            notes TEXT DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            occurred_at_utc TEXT NOT NULL,
            level TEXT NOT NULL,
            category TEXT NOT NULL,
            session_name TEXT,
            message TEXT NOT NULL,
            details_json TEXT DEFAULT '{}'
        );

        CREATE TABLE IF NOT EXISTS agent_versions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            checked_at_utc TEXT NOT NULL,
            agent_name TEXT NOT NULL,
            priority TEXT NOT NULL,
            installed INTEGER NOT NULL,
            version TEXT DEFAULT '',
            binary_path TEXT DEFAULT '',
            license TEXT DEFAULT '',
            profile_status TEXT DEFAULT '',
            last_test_status TEXT DEFAULT 'untested',
            notes TEXT DEFAULT ''
        );

        CREATE INDEX IF NOT EXISTS idx_usage_samples_ts ON usage_samples(sampled_at_utc);
        CREATE INDEX IF NOT EXISTS idx_sessions_status ON sessions(status);
        CREATE INDEX IF NOT EXISTS idx_jobs_session ON jobs(session_name);
        CREATE INDEX IF NOT EXISTS idx_events_ts ON events(occurred_at_utc);
        """,
    ),
    (
        2,
        """
        CREATE TABLE IF NOT EXISTS studio_threads (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            workspace_path TEXT NOT NULL,
            created_at_utc TEXT NOT NULL,
            updated_at_utc TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS studio_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            thread_id TEXT NOT NULL,
            role TEXT NOT NULL, -- 'user', 'assistant', 'tool_summary'
            content TEXT NOT NULL,
            reasoning TEXT DEFAULT '',
            model_id TEXT DEFAULT '',
            tool_events_json TEXT DEFAULT '[]',
            pending_actions_json TEXT DEFAULT '[]',
            metrics_json TEXT DEFAULT '{}',
            created_at_utc TEXT NOT NULL,
            FOREIGN KEY(thread_id) REFERENCES studio_threads(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS studio_pending_actions (
            action_id TEXT PRIMARY KEY,
            thread_id TEXT NOT NULL,
            workspace_path TEXT NOT NULL,
            action_type TEXT NOT NULL, -- 'file_edit' | 'command'
            status TEXT NOT NULL DEFAULT 'pending', -- 'pending' | 'applied' | 'rejected' | 'failed'
            target_path TEXT DEFAULT '',
            explanation TEXT DEFAULT '',
            diff_preview TEXT DEFAULT '',
            new_content TEXT DEFAULT '',
            command_argv_json TEXT DEFAULT '[]',
            execution_output TEXT DEFAULT '',
            created_at_utc TEXT NOT NULL,
            resolved_at_utc TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_studio_msg_thread ON studio_messages(thread_id, id);
        CREATE INDEX IF NOT EXISTS idx_studio_act_thread ON studio_pending_actions(thread_id);
        """,
    ),
    (3, "ALTER TABLE studio_threads ADD COLUMN parent_id TEXT;"),
    (4, "ALTER TABLE studio_messages ADD COLUMN artifact BLOB;"),
    # Separa o histórico de CCUs por conta do Colab (hash curto, nunca o e-mail).
    (5, "ALTER TABLE usage_samples ADD COLUMN account_ref TEXT;"),
    (6, """
        CREATE TABLE IF NOT EXISTS studio_queue (
            message_id INTEGER PRIMARY KEY REFERENCES studio_messages(id) ON DELETE CASCADE,
            thread_id TEXT NOT NULL REFERENCES studio_threads(id) ON DELETE CASCADE,
            model TEXT NOT NULL, backend TEXT NOT NULL, workspace TEXT NOT NULL,
            params TEXT NOT NULL, reference TEXT, media INTEGER NOT NULL,
            attempts INTEGER NOT NULL, step INTEGER DEFAULT 0, total INTEGER DEFAULT 18,
            percent INTEGER DEFAULT 0, detail TEXT DEFAULT '', partial TEXT DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS studio_queue_thread ON studio_queue(thread_id, message_id);
    """),
    # Duração real de cada etapa por modelo e GPU, para estimar as próximas. Sem prompt nem conversa.
    (7, """
        CREATE TABLE IF NOT EXISTS generation_timings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            model_id TEXT NOT NULL, gpu TEXT NOT NULL, reference INTEGER NOT NULL,
            steps INTEGER NOT NULL, pixels INTEGER NOT NULL,
            phases_json TEXT NOT NULL, created_at_utc TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS generation_timings_model ON generation_timings(model_id, gpu, id);
    """),
    # Benchmark de mídia feito nesta máquina: tempo e nota. Sem pedido, conversa ou arquivo.
    (8, """
        CREATE TABLE IF NOT EXISTS media_benchmarks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            day TEXT NOT NULL, gpu TEXT NOT NULL, ram_gib REAL, model_id TEXT NOT NULL,
            width INTEGER NOT NULL, height INTEGER NOT NULL, clip_seconds REAL,
            seconds REAL NOT NULL, score INTEGER
        );
    """),
]


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def to_utc_iso(dt: datetime | None = None) -> str:
    target = dt or utc_now()
    if target.tzinfo is None:
        target = target.replace(tzinfo=timezone.utc)
    return target.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def format_local_time(iso_utc: str | None, tz_name: str = "America/Sao_Paulo") -> str:
    if not iso_utc:
        return "-"
    try:
        normalized = iso_utc.replace("Z", "+00:00")
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(ZoneInfo(tz_name)).strftime("%Y-%m-%d %H:%M:%S %Z")
    except Exception:
        return iso_utc


def apply_local_user_acl(path: Path) -> bool:
    """Restringe ACL de diretório/arquivo no Windows ao usuário atual, SYSTEM e Administradores."""
    if os.name != "nt" or not path.exists():
        return False
    username = os.environ.get("USERNAME")
    if not username:
        return False
    try:
        perm_flag = "(OI)(CI)F" if path.is_dir() else "F"
        cmd = [
            "icacls",
            str(path),
            "/inheritance:r",
            "/grant:r",
            f"{username}:{perm_flag}",
            f"SYSTEM:{perm_flag}",
            f"*S-1-5-32-544:{perm_flag}",
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=10, check=False, **win_no_window_kwargs())
        return res.returncode == 0
    except Exception:
        return False


class HubStorage:
    """Gerenciador SQLite do AI Hub com suporte a migrações, retenção e exportação."""

    def __init__(self, db_path: Path, logs_dir: Path | None = None) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.logs_dir = Path(logs_dir) if logs_dir else self.db_path.parent
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self._init_db()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_db(self) -> None:
        is_new = not self.db_path.exists()
        with self.connect() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, applied_at_utc TEXT NOT NULL);"
            )
            applied = {
                int(row["version"])
                for row in conn.execute("SELECT version FROM schema_migrations").fetchall()
            }
            for version, sql in SCHEMA_MIGRATIONS:
                if version not in applied:
                    conn.executescript(sql)
                    conn.execute(
                        "INSERT INTO schema_migrations(version, applied_at_utc) VALUES (?, ?)",
                        (version, to_utc_iso()),
                    )
        if is_new:
            apply_local_user_acl(self.db_path.parent)
            apply_local_user_acl(self.logs_dir)

    def log_event(
        self,
        level: str,
        category: str,
        message: str,
        session_name: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> int:
        safe_msg = sanitize_text(message)
        safe_details = json.dumps(sanitize_obj(details or {}), ensure_ascii=False)
        ts = to_utc_iso()
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO events(occurred_at_utc, level, category, session_name, message, details_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (ts, level.upper(), category, session_name, safe_msg, safe_details),
            )
            event_id = int(cur.lastrowid)

        self._append_rotating_logfile(ts, level.upper(), category, session_name, safe_msg)
        return event_id

    def _append_rotating_logfile(
        self, ts: str, level: str, category: str, session_name: str | None, message: str
    ) -> None:
        log_file = self.logs_dir / "aihub.log"
        max_bytes = 5 * 1024 * 1024  # 5 MiB
        try:
            if log_file.exists() and log_file.stat().st_size >= max_bytes:
                rotated = self.logs_dir / "aihub.log.1"
                if rotated.exists():
                    rotated.unlink()
                log_file.rename(rotated)
            sess_tag = f" [{session_name}]" if session_name else ""
            with log_file.open("a", encoding="utf-8") as f:
                f.write(f"{ts} {level} [{category}]{sess_tag} {message}\n")
        except Exception:
            pass

    def record_usage_sample(
        self,
        *,
        source: str,
        metric_kind: str,
        balance_ccu: Decimal | None,
        rate_ccu_per_hour: Decimal | None,
        active_assignments: int | None,
        managed_sessions_count: int = 0,
        external_sessions_count: int = 0,
        delta_balance_ccu: Decimal | None = None,
        estimated_interval_ccu: Decimal | None = None,
        discrepancy_ccu: Decimal | None = None,
        session_name: str | None = None,
        raw_excerpt: str = "",
        sampled_at: datetime | None = None,
        account_ref: str | None = None,
    ) -> int:
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO usage_samples(
                    sampled_at_utc, source, metric_kind, balance_ccu, rate_ccu_per_hour,
                    active_assignments, managed_sessions_count, external_sessions_count,
                    delta_balance_ccu, estimated_interval_ccu, discrepancy_ccu,
                    session_name, raw_excerpt_sanitized, account_ref
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    to_utc_iso(sampled_at),
                    source,
                    metric_kind,
                    str(balance_ccu) if balance_ccu is not None else None,
                    str(rate_ccu_per_hour) if rate_ccu_per_hour is not None else None,
                    active_assignments,
                    managed_sessions_count,
                    external_sessions_count,
                    str(delta_balance_ccu) if delta_balance_ccu is not None else None,
                    str(estimated_interval_ccu) if estimated_interval_ccu is not None else None,
                    str(discrepancy_ccu) if discrepancy_ccu is not None else None,
                    session_name,
                    sanitize_text(raw_excerpt)[:500],
                    account_ref,
                ),
            )
            return int(cur.lastrowid)

    def claim_legacy_usage(self, account_ref: str) -> int:
        """Na primeira conta identificada, adota as leituras antigas sem conta.

        Só acontece enquanto nenhuma leitura tiver conta; depois disso, leituras
        sem conta ficam de fora para não misturar saldos de pessoas diferentes.
        """
        with self.connect() as conn:
            other = conn.execute(
                "SELECT 1 FROM usage_samples WHERE account_ref IS NOT NULL LIMIT 1"
            ).fetchone()
            if other:
                return 0
            cur = conn.execute(
                "UPDATE usage_samples SET account_ref = ? WHERE account_ref IS NULL", (account_ref,)
            )
            return int(cur.rowcount or 0)

    @staticmethod
    def _account_filter(account_ref: str | None) -> tuple[str, tuple[Any, ...]]:
        if account_ref:
            return "account_ref = ?", (account_ref,)
        return "1 = 1", ()

    def get_latest_usage_sample(
        self, valid_only: bool = False, account_ref: str | None = None
    ) -> dict[str, Any] | None:
        clause, params = self._account_filter(account_ref)
        query = f"SELECT * FROM usage_samples WHERE {clause}"
        if valid_only:
            query += " AND balance_ccu IS NOT NULL AND metric_kind != 'missing'"
        query += " ORDER BY sampled_at_utc DESC, id DESC LIMIT 1"
        with self.connect() as conn:
            row = conn.execute(query, params).fetchone()
            return dict(row) if row else None

    def list_usage_samples(self, limit: int = 100) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM usage_samples ORDER BY sampled_at_utc DESC, id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def upsert_session(self, data: dict[str, Any]) -> None:
        fields = [
            "session_name",
            "profile",
            "backend",
            "requested_gpu",
            "detected_gpu",
            "vram_total_mib",
            "vram_free_mib",
            "ram_total_mib",
            "disk_free_gib",
            "engine",
            "model_id",
            "transport",
            "status",
            "created_at_utc",
            "started_at_utc",
            "stopped_at_utc",
            "lease_expires_at_utc",
            "setup_seconds",
            "active_seconds",
            "idle_seconds",
            "initial_balance_ccu",
            "final_balance_ccu",
            "session_cap_ccu",
            "estimated_ccu",
            "observed_delta_ccu",
            "attribution_kind",
            "stop_reason",
            "hardware_json",
        ]
        session_name = data["session_name"]
        with self.connect() as conn:
            existing = conn.execute(
                "SELECT * FROM sessions WHERE session_name = ?", (session_name,)
            ).fetchone()
            merged: dict[str, Any] = dict(existing) if existing else {}
            for k, v in data.items():
                if k in fields and v is not None:
                    merged[k] = str(v) if isinstance(v, Decimal) else v
            merged.setdefault("created_at_utc", to_utc_iso())
            merged.setdefault("profile", "equilibrado")
            merged.setdefault("backend", "colab")
            merged.setdefault("status", "planned")
            merged.setdefault("lease_expires_at_utc", to_utc_iso())
            merged.setdefault("session_cap_ccu", "12.0")
            merged.setdefault("estimated_ccu", "0")
            merged.setdefault("attribution_kind", "estimated")
            merged.setdefault("stop_reason", "")
            merged.setdefault("hardware_json", "{}")
            merged.setdefault("setup_seconds", 0.0)
            merged.setdefault("active_seconds", 0.0)
            merged.setdefault("idle_seconds", 0.0)

            placeholders = ", ".join("?" for _ in fields)
            col_names = ", ".join(fields)
            updates = ", ".join(f"{col}=excluded.{col}" for col in fields if col != "session_name")
            conn.execute(
                f"""
                INSERT INTO sessions({col_names}) VALUES ({placeholders})
                ON CONFLICT(session_name) DO UPDATE SET {updates}
                """,
                [merged.get(f) for f in fields],
            )

    def get_session(self, session_name: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM sessions WHERE session_name = ?", (session_name,)
            ).fetchone()
            return dict(row) if row else None

    def get_active_managed_sessions(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM sessions WHERE status IN ('leased', 'active', 'stopping', 'unknown') ORDER BY id DESC"
            ).fetchall()
            return [dict(r) for r in rows]

    def list_sessions(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM sessions ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    def record_job(self, job: dict[str, Any]) -> int:
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO jobs(
                    session_name, agent_name, model_id, started_at_utc, finished_at_utc,
                    status, latency_ms, ttft_ms, prompt_tokens, completion_tokens,
                    tool_calls_count, tool_calls_valid, estimated_ccu, stop_reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job.get("session_name"),
                    job["agent_name"],
                    job["model_id"],
                    job.get("started_at_utc") or to_utc_iso(),
                    job.get("finished_at_utc"),
                    job.get("status", "succeeded"),
                    job.get("latency_ms"),
                    job.get("ttft_ms"),
                    job.get("prompt_tokens"),
                    job.get("completion_tokens"),
                    int(job.get("tool_calls_count", 0)),
                    int(bool(job.get("tool_calls_valid", True))),
                    str(job["estimated_ccu"]) if job.get("estimated_ccu") is not None else None,
                    sanitize_text(job.get("stop_reason", "")),
                ),
            )
            return int(cur.lastrowid)

    def record_model_trial(self, trial: dict[str, Any]) -> int:
        est_ccu = Decimal(str(trial.get("estimated_ccu", "0")))
        succeeded = bool(trial.get("succeeded", False))
        success_per_ccu: float | None = None
        if est_ccu > Decimal("0"):
            success_per_ccu = float((Decimal("1") if succeeded else Decimal("0")) / est_ccu)
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO model_trials(
                    recorded_at_utc, session_name, hardware, engine, model_id,
                    context_length, task_name, succeeded, valid_tool_calls,
                    tokens_per_second, ttft_ms, wall_time_seconds, peak_vram_mib,
                    cpu_offload, setup_download_seconds, estimated_ccu, success_per_ccu, notes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    to_utc_iso(),
                    trial.get("session_name"),
                    trial["hardware"],
                    trial.get("engine", "ollama"),
                    trial["model_id"],
                    int(trial.get("context_length", 8192)),
                    trial["task_name"],
                    int(succeeded),
                    int(bool(trial.get("valid_tool_calls", True))),
                    trial.get("tokens_per_second"),
                    trial.get("ttft_ms"),
                    trial.get("wall_time_seconds"),
                    trial.get("peak_vram_mib"),
                    int(bool(trial.get("cpu_offload", False))),
                    float(trial.get("setup_download_seconds", 0.0)),
                    str(est_ccu),
                    success_per_ccu,
                    sanitize_text(trial.get("notes", "")),
                ),
            )
            return int(cur.lastrowid)

    def save_agent_version(self, record: dict[str, Any]) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO agent_versions(
                    checked_at_utc, agent_name, priority, installed, version,
                    binary_path, license, profile_status, last_test_status, notes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    to_utc_iso(),
                    record["agent_name"],
                    record.get("priority", "P1"),
                    int(bool(record.get("installed", False))),
                    sanitize_text(record.get("version", "")),
                    sanitize_text(record.get("binary_path", "")),
                    record.get("license", ""),
                    record.get("profile_status", ""),
                    record.get("last_test_status", "untested"),
                    sanitize_text(record.get("notes", "")),
                ),
            )

    def list_events(self, limit: int = 100) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    def has_colab_activity_since(self, previous: dict[str, Any]) -> bool:
        """Procura sessões novas e lacunas na telemetria antes de excluir uma diferença."""
        since = previous["sampled_at_utc"]
        with self.connect() as conn:
            return bool(conn.execute(
                """SELECT 1 FROM sessions WHERE backend = 'colab'
                   AND (created_at_utc >= ? OR started_at_utc >= ?
                        OR (stopped_at_utc >= ? AND (final_balance_ccu IS NULL OR final_balance_ccu != ?)))
                   UNION ALL
                   SELECT 1 FROM usage_samples WHERE id > ? AND account_ref = ?
                   LIMIT 1""",
                (since, since, since, previous["balance_ccu"], previous["id"], previous["account_ref"]),
            ).fetchone())

    def get_cycle_consumed_ccu(self, days_window: int = 30, account_ref: str | None = None) -> Decimal:
        cutoff = to_utc_iso(utc_now() - timedelta(days=days_window))
        clause, params = self._account_filter(account_ref)
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT estimated_interval_ccu, delta_balance_ccu, metric_kind FROM usage_samples "
                f"WHERE sampled_at_utc >= ? AND {clause}",
                (cutoff, *params),
            ).fetchall()
        total = Decimal("0")
        for r in rows:
            if r["metric_kind"] == "renewal":
                continue
            delta = Decimal(r["delta_balance_ccu"]) if r["delta_balance_ccu"] else Decimal("0")
            est = Decimal(r["estimated_interval_ccu"]) if r["estimated_interval_ccu"] else Decimal("0")
            if delta > Decimal("0"):
                total += delta
            elif est > Decimal("0"):
                total += est
        return total

    def get_daily_consumption_series(self, days: int = 14) -> list[dict[str, Any]]:
        cutoff = to_utc_iso(utc_now() - timedelta(days=days))
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT substr(sampled_at_utc, 1, 10) AS day_utc,
                       metric_kind, delta_balance_ccu, estimated_interval_ccu
                FROM usage_samples
                WHERE sampled_at_utc >= ?
                ORDER BY sampled_at_utc ASC
                """,
                (cutoff,),
            ).fetchall()
        by_day: dict[str, dict[str, Decimal]] = {}
        for r in rows:
            day = r["day_utc"]
            bucket = by_day.setdefault(
                day, {"estimated_ccu": Decimal("0"), "observed_ccu": Decimal("0"), "renewals_ccu": Decimal("0")}
            )
            delta = Decimal(r["delta_balance_ccu"]) if r["delta_balance_ccu"] else Decimal("0")
            est = Decimal(r["estimated_interval_ccu"]) if r["estimated_interval_ccu"] else Decimal("0")
            if r["metric_kind"] == "renewal" and delta < Decimal("0"):
                bucket["renewals_ccu"] += abs(delta)
            else:
                if delta > Decimal("0"):
                    bucket["observed_ccu"] += delta
                if est > Decimal("0"):
                    bucket["estimated_ccu"] += est
        return [
            {
                "date": day,
                "estimated_ccu": str(vals["estimated_ccu"].quantize(Decimal("0.0001"))),
                "observed_ccu": str(vals["observed_ccu"].quantize(Decimal("0.0001"))),
                "renewals_ccu": str(vals["renewals_ccu"].quantize(Decimal("0.0001"))),
            }
            for day, vals in sorted(by_day.items())
        ]

    def get_hourly_usage_series(self, hours: int = 48, account_ref: str | None = None) -> list[dict[str, Any]]:
        """Consumo por hora visto pelo Studio (UTC): CCUs estimados/observados e maior taxa CCU/h.

        Uma diferença sem atribuição fica separada do consumo do projeto.
        """
        cutoff = to_utc_iso(utc_now() - timedelta(hours=hours))
        clause, params = self._account_filter(account_ref)
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT substr(sampled_at_utc, 1, 13) AS hour_utc, metric_kind, delta_balance_ccu, "
                "estimated_interval_ccu, rate_ccu_per_hour, balance_ccu, discrepancy_ccu FROM usage_samples "
                f"WHERE sampled_at_utc >= ? AND {clause} ORDER BY sampled_at_utc ASC",
                (cutoff, *params),
            ).fetchall()
        buckets: dict[str, dict[str, Any]] = {}
        for r in rows:
            b = buckets.setdefault(r["hour_utc"], {"estimated_ccu": Decimal("0"), "observed_ccu": Decimal("0"),
                                                   "max_rate_ccu_per_hour": Decimal("0"), "last_balance_ccu": None})
            delta = Decimal(r["delta_balance_ccu"]) if r["delta_balance_ccu"] else Decimal("0")
            est = Decimal(r["estimated_interval_ccu"]) if r["estimated_interval_ccu"] else Decimal("0")
            if r["metric_kind"] == "unattributed":
                b["unattributed_ccu"] = b.get("unattributed_ccu", Decimal(0)) + Decimal(r["discrepancy_ccu"] or "0")
            elif r["metric_kind"] != "renewal" and delta > 0:
                b["observed_ccu"] += delta
            if est > 0:
                b["estimated_ccu"] += est
            if r["rate_ccu_per_hour"]:
                b["max_rate_ccu_per_hour"] = max(b["max_rate_ccu_per_hour"], Decimal(r["rate_ccu_per_hour"]))
            if r["balance_ccu"] is not None:
                b["last_balance_ccu"] = r["balance_ccu"]
        return [
            {"hour_utc": h + ":00Z", "estimated_ccu": str(v["estimated_ccu"].quantize(Decimal("0.0001"))),
             "observed_ccu": str(v["observed_ccu"].quantize(Decimal("0.0001"))),
             "unattributed_ccu": str(v.get("unattributed_ccu", Decimal(0))),
             "max_rate_ccu_per_hour": str(v["max_rate_ccu_per_hour"]), "last_balance_ccu": v["last_balance_ccu"]}
            for h, v in sorted(buckets.items())
        ]

    def export_audit_rows(self) -> list[dict[str, Any]]:
        """Gera linhas de auditoria sanitizadas (sem prompts, códigos, tokens ou e-mails)."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    s.created_at_utc AS timestamp,
                    s.session_name AS session,
                    COALESCE(s.detected_gpu, s.requested_gpu, 'cpu/local') AS hardware,
                    COALESCE(s.model_id, '-') AS model,
                    COALESCE(j.agent_name, '-') AS agent,
                    COALESCE(s.started_at_utc, s.created_at_utc) AS started_at_utc,
                    COALESCE(s.stopped_at_utc, '') AS stopped_at_utc,
                    s.active_seconds AS active_seconds,
                    s.idle_seconds AS idle_seconds,
                    s.setup_seconds AS setup_seconds,
                    (
                        SELECT rate_ccu_per_hour FROM usage_samples u
                        WHERE u.session_name = s.session_name AND u.rate_ccu_per_hour IS NOT NULL
                        ORDER BY u.id DESC LIMIT 1
                    ) AS observed_rate_ccu_h,
                    COALESCE(s.observed_delta_ccu, '') AS delta_balance_ccu,
                    COALESCE(s.estimated_ccu, '0') AS estimated_ccu,
                    s.attribution_kind AS metric_kind,
                    CASE WHEN j.id IS NOT NULL THEN j.status ELSE s.status END AS success_or_status,
                    j.latency_ms AS latency_ms,
                    j.prompt_tokens AS prompt_tokens,
                    j.completion_tokens AS completion_tokens,
                    COALESCE(NULLIF(j.stop_reason, ''), s.stop_reason, '') AS stop_reason
                FROM sessions s
                LEFT JOIN jobs j ON j.session_name = s.session_name
                ORDER BY s.id DESC, j.id DESC
                """
            ).fetchall()
        return [sanitize_obj(dict(r)) for r in rows]

    def export_csv(self) -> str:
        rows = self.export_audit_rows()
        fieldnames = [
            "timestamp",
            "session",
            "hardware",
            "model",
            "agent",
            "started_at_utc",
            "stopped_at_utc",
            "active_seconds",
            "idle_seconds",
            "setup_seconds",
            "observed_rate_ccu_h",
            "delta_balance_ccu",
            "estimated_ccu",
            "metric_kind",
            "success_or_status",
            "latency_ms",
            "prompt_tokens",
            "completion_tokens",
            "stop_reason",
        ]
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=fieldnames)
        writer.writeheader()
        for r in rows:
            writer.writerow({k: r.get(k, "") for k in fieldnames})
        return buf.getvalue()

    def prune_old_records(self, retention_days: int = 90) -> int:
        cutoff = to_utc_iso(utc_now() - timedelta(days=retention_days))
        deleted = 0
        with self.connect() as conn:
            for table, col in [
                ("events", "occurred_at_utc"),
                ("usage_samples", "sampled_at_utc"),
                ("jobs", "started_at_utc"),
            ]:
                cur = conn.execute(f"DELETE FROM {table} WHERE {col} < ?", (cutoff,))
                deleted += cur.rowcount
        return deleted

    def purge_local_history(self) -> None:
        """Apaga somente o histórico local do SQLite e logs locais, sem tocar em recursos Google."""
        with self.connect() as conn:
            for table in (
                "usage_samples",
                "sessions",
                "jobs",
                "model_trials",
                "media_benchmarks",
                "events",
                "budget_cycles",
                "agent_versions",
            ):
                conn.execute(f"DELETE FROM {table}")
        for lf in (*self.logs_dir.glob("aihub.log*"), *self.logs_dir.glob("benchmark-midia.*")):
            try:
                lf.unlink()
            except Exception:
                pass
