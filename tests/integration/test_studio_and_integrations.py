"""Testes de integração do AI Hub Desktop Studio: Explorador, Chat Agêntico com Diff 1-clique, Hot-Swap e Integrações."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from aihub.api import create_dashboard_app
from tests.integration.test_api_gateway_and_lifecycle import (
    FakeColabBackend,
    _make_isolated_supervisor,
)


def test_workspace_excludes_studio_private_files(tmp_path):
    import pytest
    from aihub.studio import list_workspace_files, read_workspace_file, search_workspace_text

    (tmp_path / "config").mkdir()
    (tmp_path / "config/models.yaml").touch()
    private = ["config/google_oauth.json", "cache/pywebview-storage/Local State",
               "state/db/dados.sqlite3", "state/android/studio.jks", ".env.local"]
    for rel in private:
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("valor-ficticio")
        with pytest.raises(ValueError, match="privados"):
            read_workspace_file(tmp_path, rel)
    assert [f["path"] for f in list_workspace_files(tmp_path)] == ["config/models.yaml"]
    assert not search_workspace_text(tmp_path, "valor-ficticio")
    with pytest.raises(ValueError, match="privados"):
        list_workspace_files(tmp_path / "state")


class StudioMockColab(FakeColabBackend):
    def __init__(self, settings) -> None:
        super().__init__(settings)
        self._call_idx = 0

    def exec_inline_python(self, session_name, code, **kwargs):
        assert session_name in self.remote_sessions
        return True, "", ""

    def relay_http_via_colab_exec(
        self,
        session_name: str,
        method: str,
        remote_path: str,
        json_body: dict[str, Any] | None = None,
        timeout: float = 180.0,
    ) -> tuple[int, dict[str, Any] | str]:
        self._call_idx += 1
        if self._call_idx == 1:
            # Passo 1: modelo lê hello.py e propõe edição com Diff
            return (
                200,
                {
                    "id": "chat-step-1",
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "reasoning": "Vou ler hello.py e propor a nova função.",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_r1",
                                        "type": "function",
                                        "function": {
                                            "name": "read_project_file",
                                            "arguments": json.dumps({"path": "hello.py"}),
                                        },
                                    },
                                    {
                                        "id": "call_e1",
                                        "type": "function",
                                        "function": {
                                            "name": "propose_file_edit",
                                            "arguments": json.dumps(
                                                {
                                                    "path": "hello.py",
                                                    "explanation": "Adicionar saudação em português",
                                                    "new_content": 'def ola() -> str:\n    return "Olá Mundo"\n',
                                                }
                                            ),
                                        },
                                    },
                                ],
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 120, "completion_tokens": 65},
                },
            )
        # Passo 2: modelo resume o diff proposto
        return (
            200,
            {
                "id": "chat-step-2",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": "Propus a atualização em `hello.py`. Clique em Aplicar no cartão de Diff.",
                        },
                    }
                ],
                "usage": {"prompt_tokens": 210, "completion_tokens": 24},
            },
        )


def test_studio_workspace_explorer_and_path_traversal_guard(tmp_path: Path) -> None:
    settings, sup, _ = _make_isolated_supervisor(tmp_path)
    settings.storage.state_dir = tmp_path / "isolated_state"
    settings.storage.state_dir.mkdir(parents=True, exist_ok=True)

    ws = tmp_path / "meu_projeto"
    ws.mkdir()
    (ws / "hello.py").write_text("print('hi')\n", encoding="utf-8")

    app = create_dashboard_app(settings=settings, supervisor=sup, enable_background_monitor=False)
    client = TestClient(app)
    client.get("/")
    headers = {"X-CSRF-Token": app.state.csrf_token}

    # 1. Inspeciona arquivos do projeto
    r_insp = client.post("/api/studio/workspace/inspect", headers=headers, json={"workspace": str(ws)})
    assert r_insp.status_code == 200
    assert any(f["path"] == "hello.py" for f in r_insp.json()["files"])

    # 2. Bloqueia path traversal fora do workspace
    r_trav = client.post(
        "/api/studio/workspace/read-file",
        headers=headers,
        json={"workspace": str(ws), "path": "../../outside.txt"},
    )
    assert r_trav.status_code == 400


def test_studio_agentic_chat_diff_approval_and_model_hotswap(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("aihub.integrations._run_quick", lambda *args, **kwargs: (1, "", ""))
    settings, sup, _ = _make_isolated_supervisor(tmp_path)
    settings.storage.state_dir = tmp_path / "isolated_state"
    settings.storage.state_dir.mkdir(parents=True, exist_ok=True)

    studio_colab = StudioMockColab(settings)
    sup.colab = studio_colab

    ws = tmp_path / "app_studio_ws"
    ws.mkdir()
    target_file = ws / "hello.py"
    target_file.write_text('def ola() -> str:\n    return "oi"\n', encoding="utf-8")

    sup.start_session(
        profile_name="economico",
        gpu="T4",
        model_id="qwen3.5:9b",
        is_first_smoke=True,
        explicit_human_approval=True,
    )

    app = create_dashboard_app(settings=settings, supervisor=sup, enable_background_monitor=False)
    client = TestClient(app)
    client.get("/")
    headers = {"X-CSRF-Token": app.state.csrf_token}

    # 1. Cria thread e executa turno agêntico com leitura + proposta de Diff
    r_thr = client.post("/api/studio/threads", headers=headers, json={"workspace": str(ws), "title": "Refatorar"})
    assert r_thr.status_code == 200
    tid = r_thr.json()["id"]

    r_chat = client.post(
        "/api/studio/chat",
        headers=headers,
        json={"thread_id": tid, "message": "Atualize hello.py", "workspace": str(ws)},
    )
    assert r_chat.status_code == 200
    msgs = r_chat.json()["messages"]
    assert len(msgs) == 2
    assistant_msg = msgs[1]
    assert len(assistant_msg["tool_events"]) == 2
    assert len(assistant_msg["actions"]) == 1

    action = assistant_msg["actions"][0]
    assert action["status"] == "pending"
    assert "+    return \"Olá Mundo\"" in action["diff_preview"]
    # Antes da aprovação, arquivo em disco permanece intacto!
    assert "Olá Mundo" not in target_file.read_text(encoding="utf-8")

    # 2. Aprova o Diff com 1 clique -> arquivo atualizado!
    r_app = client.post(
        f"/api/studio/actions/{action['action_id']}/resolve",
        headers=headers,
        json={"approve": True},
    )
    assert r_app.status_code == 200
    assert r_app.json()["action"]["status"] == "applied"
    assert "Olá Mundo" in target_file.read_text(encoding="utf-8")

    # 3. Hot-swap de modelo bloqueia :cloud e aceita modelo aberto válido
    r_bad_swap = client.post(
        "/api/studio/remote/switch-model",
        headers=headers,
        json={"model_id": "gpt-oss:20b-cloud", "context_length": 16384},
    )
    assert r_bad_swap.status_code == 400

    r_ok_swap = client.post(
        "/api/studio/remote/switch-model",
        headers=headers,
        json={"model_id": "qwen2.5-coder:7b", "context_length": 16384},
    )
    assert r_ok_swap.status_code == 200
    assert r_ok_swap.json()["model_id"] == "qwen2.5-coder:7b"

    # 4. Status das integrações retorna chaves esperadas sanitizadas
    r_int = client.get("/api/integrations/status")
    assert r_int.status_code == 200
    assert set(r_int.json().keys()) >= {"colab", "github", "google_drive", "cloudflare", "firebase"}


def test_async_connection_progress_and_no_false_connected_on_failed_lease(tmp_path: Path) -> None:
    import os
    import time
    from aihub.settings import win_no_window_kwargs

    if os.name == "nt":
        assert "creationflags" in win_no_window_kwargs()

    settings, sup, fake_colab = _make_isolated_supervisor(tmp_path)
    app = create_dashboard_app(settings=settings, supervisor=sup, enable_background_monitor=False)
    client = TestClient(app)
    client.get("/")
    headers = {"X-CSRF-Token": app.state.csrf_token}

    # 1. Mesmo que exista uma linha transitória 'leased' no banco, overview NÃO pode reportar active_session conectado!
    sup.storage.upsert_session(
        {
            "session_name": "slt-aihub-stale",
            "profile": "economico",
            "backend": "colab",
            "requested_gpu": "A100",
            "status": "leased",
            "session_cap_ccu": "12.0",
        }
    )
    ov_before = client.get("/api/overview").json()
    assert ov_before["active_session"] is None

    # 2. Inicia conexão assíncrona com barra de progresso real e verifica chegada a 100% 'connected'
    r_start = client.post(
        "/api/session/start-async",
        headers=headers,
        json={"profile": "economico", "gpu": "T4", "model_id": "qwen3.5:9b", "confirmed": True},
    )
    assert r_start.status_code == 202

    # No Windows a criação dos arquivos de lease e as ACLs podem aguardar o disco.
    deadline = time.monotonic() + 45.0
    final_prog = {}
    while time.monotonic() < deadline:
        final_prog = client.get("/api/session/progress").json()
        if final_prog.get("state") in ("connected", "failed"):
            break
        time.sleep(0.05)

    assert final_prog.get("state") == "connected"
    assert final_prog.get("percent") == 100.0
    assert all(st["status"] == "done" for st in final_prog.get("steps", []))


def test_large_payload_colab_exec_avoids_winerror_206_and_resolves_console_python(
    tmp_path: Path, monkeypatch
) -> None:
    import subprocess
    import sys
    from aihub.backends.colab import ColabBackend
    from aihub.studio import StudioEngine, list_workspace_files

    settings, _sup, _ = _make_isolated_supervisor(tmp_path)
    backend = ColabBackend(settings)

    # 1. Mesmo simulando execução sob pythonw.exe (SmellsLikeTech-AIHub.exe), o túnel SSH resolve python.exe.
    # Pasta falsa com os dois executáveis, para o teste valer fora do Windows também.
    fake_bin = tmp_path / "fake-python"
    fake_bin.mkdir()
    (fake_bin / "python.exe").write_bytes(b"")
    fake_pythonw = fake_bin / "pythonw.exe"
    fake_pythonw.write_bytes(b"")
    # Não dependa do ambiente instalado no checkout de quem executa a CI.
    monkeypatch.setattr(settings, "root_dir", tmp_path)
    monkeypatch.setattr(sys, "executable", str(fake_pythonw))
    venv_python = tmp_path / ".venv" / "Scripts" / "python.exe"
    venv_python.parent.mkdir(parents=True)
    venv_python.touch()
    assert backend._resolve_console_python() == venv_python.resolve()
    venv_python.unlink()
    resolved_py = backend._resolve_console_python()
    assert resolved_py.name.lower() == "python.exe"
    assert resolved_py.parent == fake_bin.resolve()
    # Sem python.exe ao lado, devolve o executável atual em vez de inventar um caminho.
    (fake_bin / "python.exe").unlink()
    assert backend._resolve_console_python() == fake_pythonw

    # 2. Payload grande (>70 KB JSON / >93 KB base64, muito acima do limite Win32 de 32.767 chars em CreateProcessW)
    captured_cmd: list[str] = []
    captured_stdin: list[str] = []

    def _fake_run_cli(args: list[str], *, timeout: float = 45.0, stdin_text: str | None = None, env_overrides=None):
        assert Path(env_overrides["USERPROFILE"]).is_relative_to(settings.storage.state_dir)
        captured_cmd.extend(args)
        captured_stdin.append(stdin_text or "")
        # Executa localmente o trecho de decodificação para provar integridade do payload via stdin
        ns: dict[str, Any] = {}
        lines = (stdin_text or "").splitlines()
        exec("\n".join(lines[:3]), ns)
        assert len(ns["req_data"]["body"]["messages"][1]["content"]) == 72000
        stdout = 'AIHUB_BRIDGE_JSON:{"status": 200, "body": "{\\"ok\\": true}"}\n'
        return subprocess.CompletedProcess(args=args, returncode=0, stdout=stdout, stderr="")

    monkeypatch.setattr(backend, "run_cli", _fake_run_cli)
    huge_text = "A" * 72000
    code, resp = backend.relay_http_via_colab_exec(
        "slt-aihub-l4test",
        "POST",
        "/v1/chat/completions",
        json_body={"model": "qwen3.8:27b", "messages": [{"role": "system", "content": "ok"}, {"role": "user", "content": huge_text}]},
    )
    assert code == 200
    assert resp == {"ok": True}
    # Garante que NENHUM `--env AIHUB_REQ_B64=...` foi passado na linha de comando do Windows!
    assert "--env" not in captured_cmd
    assert sum(len(a) for a in captured_cmd) < 120
    assert len(captured_stdin[0]) > 90000

    # 3. Projeto Godot ignora pasta `.godot` e sidecars `.import`/`.uid`, e compactação preserva janela de contexto
    godot_ws = tmp_path / "NirwanaDarkForest"
    (godot_ws / ".godot" / "editor").mkdir(parents=True)
    (godot_ws / ".godot" / "editor" / "cache.cfg").write_text("noise", encoding="utf-8")
    (godot_ws / "scripts").mkdir()
    (godot_ws / "scripts" / "player.gd").write_text("extends CharacterBody3D\n", encoding="utf-8")
    (godot_ws / "scripts" / "player.gd.uid").write_text("uid://123", encoding="utf-8")
    (godot_ws / "icon.svg.import").write_text("[remap]", encoding="utf-8")

    listed = list_workspace_files(godot_ws)
    paths = [f["path"] for f in listed]
    assert "scripts/player.gd" in paths
    assert not any(".godot" in p or p.endswith((".uid", ".import")) for p in paths)

    conv = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "fix bugs"},
        *[{"role": "tool", "tool_call_id": f"c{i}", "content": "X" * 9500} for i in range(8)],
    ]
    StudioEngine._compact_conversation_for_context(conv, 16384)
    total_chars = sum(len(json.dumps(m, ensure_ascii=False)) for m in conv)
    assert (total_chars // 3) < 16384


def test_propose_file_patch_and_partial_progress_saved_on_midturn_timeout(tmp_path: Path) -> None:
    import time

    class MidTurnTimeoutColab(FakeColabBackend):
        def __init__(self, settings) -> None:
            super().__init__(settings)
            self._calls = 0

        def relay_http_via_colab_exec(
            self,
            session_name: str,
            method: str,
            remote_path: str,
            json_body: dict[str, Any] | None = None,
            timeout: float = 480.0,
        ) -> tuple[int, dict[str, Any] | str]:
            self._calls += 1
            if self._calls == 1:
                return (
                    200,
                    {
                        "id": "step-patch-1",
                        "choices": [
                            {
                                "index": 0,
                                "message": {
                                    "role": "assistant",
                                    "content": "Identifiquei o bug de rotação ao agachar em player.gd.",
                                    "tool_calls": [
                                        {
                                            "id": "call_p1",
                                            "type": "function",
                                            "function": {
                                                "name": "propose_file_patch",
                                                "arguments": json.dumps(
                                                    {
                                                        "path": "player.gd",
                                                        "explanation": "Corrigir loop de rotação ao agachar",
                                                        "patches": [
                                                            {
                                                                "target": "rotation.y += delta * 10.0",
                                                                "replacement": "rotation.y = clamp(rotation.y, -1.2, 1.2)",
                                                            }
                                                        ],
                                                    }
                                                ),
                                            },
                                        }
                                    ],
                                },
                            }
                        ],
                        "usage": {"prompt_tokens": 150, "completion_tokens": 45},
                    },
                )
            # Simula timeout na etapa 2 (como ocorria após ~7 min em tarefas gigantes)
            return 502, {"error": "timed out"}

    settings, sup, _ = _make_isolated_supervisor(tmp_path)
    sup.colab = MidTurnTimeoutColab(settings)

    ws = tmp_path / "game_ws"
    ws.mkdir()
    gd_file = ws / "player.gd"
    gd_file.write_text(
        "extends CharacterBody3D\n\nfunc _physics_process(delta):\n    rotation.y += delta * 10.0\n    move_and_slide()\n",
        encoding="utf-8",
    )

    sup.start_session(
        profile_name="economico",
        gpu="T4",
        model_id="qwen3.5:9b",
        is_first_smoke=True,
        explicit_human_approval=True,
    )

    app = create_dashboard_app(settings=settings, supervisor=sup, enable_background_monitor=False)
    client = TestClient(app)
    client.get("/")
    headers = {"X-CSRF-Token": app.state.csrf_token}

    tid = client.post("/api/studio/threads", headers=headers, json={"workspace": str(ws)}).json()["id"]

    # Executa via endpoint assíncrono /api/studio/chat-async
    r_async = client.post(
        "/api/studio/chat-async",
        headers=headers,
        json={"thread_id": tid, "message": "Corrija o bug de agachar", "workspace": str(ws)},
    )
    assert r_async.status_code == 202

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        cp = client.get("/api/studio/chat-progress").json()
        if not cp.get("active"):
            break
        time.sleep(0.05)

    # Verifica que o chat NÃO ficou vazio: salvou a nota intermediária, o evento de patch, o Diff de 1 clique e o aviso claro!
    detail = client.get(f"/api/studio/threads/{tid}").json()
    msgs = detail["messages"]
    assert len(msgs) == 2
    ans = msgs[1]
    assert "Identifiquei o bug de rotação" in ans["content"]
    assert "interrompida" in ans["content"]
    assert len(ans["tool_events"]) == 1
    assert len(ans["actions"]) == 1

    # E o usuário ainda pode aprovar com 1 clique o patch cirúrgico salvo antes do timeout!
    act_id = ans["actions"][0]["action_id"]
    r_res = client.post(f"/api/studio/actions/{act_id}/resolve", headers=headers, json={"approve": True})
    assert r_res.status_code == 200
    updated_gd = gd_file.read_text(encoding="utf-8")
    assert "clamp(rotation.y, -1.2, 1.2)" in updated_gd
    assert "move_and_slide()" in updated_gd
