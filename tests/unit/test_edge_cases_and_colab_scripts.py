"""Testes de casos extremos (Fase H): multi-GPU sem soma ingênua, OOM/falha de download, retenção SQLite e CLI dry-run."""

from __future__ import annotations

import importlib.util
import json
import socket
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from typer.testing import CliRunner

from aihub.backends.colab import RemoteSessionInfo
from aihub.cli import app
from aihub.settings import load_settings
from aihub.storage import HubStorage
from aihub.supervisor import HubSupervisor
from aihub.telemetry import is_port_in_use
from tests.integration.test_api_gateway_and_lifecycle import FakeColabBackend


def _load_probe_module():
    probe_path = Path(__file__).resolve().parents[2] / "colab" / "probe.py"
    spec = importlib.util.spec_from_file_location("colab_probe", probe_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_probe_does_not_sum_multi_gpu_vram_naively(monkeypatch, capsys) -> None:
    probe = _load_probe_module()
    fake_gpus = [
        {
            "index": 0,
            "name": "Tesla T4",
            "uuid_sanitized": "gpu-1111111111",
            "memory_total_mib": 15360,
            "memory_free_mib": 14800,
            "memory_total_gib": 15.0,
            "memory_free_gib": 14.45,
            "driver_version": "550.54",
            "compute_capability": "7.5",
        },
        {
            "index": 1,
            "name": "Tesla T4",
            "uuid_sanitized": "gpu-2222222222",
            "memory_total_mib": 15360,
            "memory_free_mib": 14900,
            "memory_total_gib": 15.0,
            "memory_free_gib": 14.55,
            "driver_version": "550.54",
            "compute_capability": "7.5",
        },
    ]
    monkeypatch.setattr(probe, "probe_gpus", lambda: (fake_gpus, "12.4", False))
    monkeypatch.setattr(probe, "probe_ram_mib", lambda: (16384, 12000))
    assert probe.main() == 0
    out = json.loads(capsys.readouterr().out.strip())
    assert out["gpu_count"] == 2
    assert out["multi_gpu_nvlink"] is False
    # Deve reportar a maior GPU individual (14900 MiB), NUNCA 29700 MiB!
    assert out["effective_single_device_free_vram_mib"] == 14900


def test_engine_download_or_oom_failure_immediately_stops_vm(tmp_path: Path) -> None:
    class FailingEngineColab(FakeColabBackend):
        def exec_script(self, session_name: str, script_path: Path, *, env_vars=None, timeout=300.0):
            if script_path.name == "install_engine.py":
                return False, "", "CUDA out of memory / failed to pull model digest"
            return super().exec_script(session_name, script_path, env_vars=env_vars, timeout=timeout)

    settings = load_settings()
    settings.storage.state_dir = tmp_path / "state"
    settings.storage.sqlite_path = tmp_path / "state" / "db" / "oom.sqlite3"
    settings.storage.logs_dir = tmp_path / "state" / "logs"
    settings.storage.leases_dir = tmp_path / "state" / "leases"
    storage = HubStorage(settings.storage.sqlite_path, settings.storage.logs_dir)
    backend = FailingEngineColab(settings)
    sup = HubSupervisor(settings=settings, storage=storage, colab_backend=backend)

    res = sup.start_session(
        profile_name="economico",
        gpu="T4",
        model_id="qwen3.5:9b",
        is_first_smoke=True,
        explicit_human_approval=True,
    )
    assert res["ok"] is False
    assert "encerrada preventivamente" in res["error"]
    # Garante que nenhuma VM ficou acesa queimando CCUs após erro de pull/OOM!
    assert len(backend.remote_sessions) == 0


def test_port_in_use_detection() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        bound_port = srv.getsockname()[1]
        assert is_port_in_use("127.0.0.1", bound_port) is True
    assert is_port_in_use("127.0.0.1", bound_port) is False


def test_sqlite_retention_and_local_purge(tmp_path: Path) -> None:
    storage = HubStorage(tmp_path / "db" / "ret.sqlite3", tmp_path / "logs")
    old_dt = datetime.now(timezone.utc) - timedelta(days=120)
    storage.record_usage_sample(
        source="manual",
        metric_kind="estimated",
        balance_ccu=Decimal("180.0"),
        rate_ccu_per_hour=Decimal("0.0"),
        active_assignments=0,
        sampled_at=old_dt,
    )
    storage.record_usage_sample(
        source="manual",
        metric_kind="estimated",
        balance_ccu=Decimal("175.0"),
        rate_ccu_per_hour=Decimal("0.0"),
        active_assignments=0,
    )
    deleted = storage.prune_old_records(retention_days=90)
    assert deleted >= 1
    assert len(storage.list_usage_samples()) == 1

    storage.purge_local_history()
    assert len(storage.list_usage_samples()) == 0


def test_cli_launch_dry_run_opencode_and_codex(tmp_path, monkeypatch) -> None:
    # CI não deve depender de agentes reais ou reescrever os perfis locais do operador.
    import shutil
    root = Path(__file__).resolve().parents[2]
    cfg = tmp_path / "config"
    cfg.mkdir()
    for name in ("agents.yaml", "models.yaml", "settings.example.toml", "budget.example.toml"):
        shutil.copyfile(root / "config" / name, cfg / name)
    monkeypatch.setenv("AIHUB_ROOT", str(tmp_path))
    monkeypatch.setenv("COLUMNS", "512")
    monkeypatch.setattr("aihub.agents.registry.AgentRegistry._resolve_binary", lambda self, entry: "fixture.exe")
    runner = CliRunner()
    fixture_ws = Path(__file__).resolve().parents[1] / "fixtures" / "sample_workspace"

    res_oc = runner.invoke(
        app,
        ["launch", "opencode", "--workspace", str(fixture_ws), "--dry-run"],
    )
    assert res_oc.exit_code == 0, res_oc.output
    doc_oc = json.loads(res_oc.output)
    assert doc_oc["ok"] is True
    assert "127.0.0.1" in doc_oc["gateway"]

    res_cx = runner.invoke(
        app,
        ["launch", "codex", "--workspace", str(fixture_ws), "--dry-run"],
    )
    assert res_cx.exit_code == 0, res_cx.output
    doc_cx = json.loads(res_cx.output)
    assert doc_cx["ok"] is True
