"""Motor do AI Hub Desktop Studio: Explorador de Projetos, Telemetria Remota, Hot-Swap de Modelos e Chat Agêntico."""

from __future__ import annotations

import asyncio
import difflib
import json
import os
import re
import subprocess
import time
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any

from aihub.agents.registry import validate_workspace_path
from aihub.providers.openai_compatible import (
    inspect_chat_completion_metrics,
    validate_and_normalize_chat_request,
)
from aihub.progress import StageTracker
from aihub.settings import AppSettings, sanitize_obj, sanitize_text, win_no_window_kwargs
from aihub import ai_memory, hf_access, media as multimedia
from aihub.conversations import Conversations
from aihub.storage import to_utc_iso
from aihub.supervisor import HubSupervisor

IGNORED_DIRS = {
    ".git",
    ".godot",
    ".import",
    ".mono",
    ".vs",
    ".idea",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    "target",
    "bin",
    "obj",
    "dist",
    "build",
    "Builds",
    "Library",
    "Temp",
    "Logs",
    "$RECYCLE.BIN",
    "System Volume Information",
}

FORBIDDEN_COMMAND_TOKENS = (
    "format ",
    "diskpart",
    "rm -rf /",
    "del /s /q c:",
    "rd /s /q c:",
    "reg delete",
    "bcdedit",
    "colab stop --all",
)


def _private_path(path: Path) -> bool:
    """Protege também quem abriu uma subpasta ou a pasta pai do Studio."""
    name = path.name.casefold()
    if name in {"google_oauth.json", ".env"} or name.startswith(".env.") or name.endswith(
        (".dpapi", ".jks", ".keystore", ".pem", ".key", ".pfx")
    ):
        return True
    for part in (path, *path.parents):
        folder = part.name.casefold()
        if folder == "pywebview-storage":
            return True
        if folder in {"state", "cache"} and (part.parent / "config" / "models.yaml").is_file():
            return True
    return False


def _resolve_inside_workspace(workspace_root: Path, rel_path: str) -> Path:
    cleaned = (rel_path or "").strip().lstrip("/\\")
    if "\x00" in cleaned:
        raise ValueError("Caminho inválido.")
    target = (workspace_root / cleaned).resolve()
    ws_res = workspace_root.resolve()
    if target != ws_res and ws_res not in target.parents:
        raise ValueError(f"Acesso fora do workspace bloqueado: {rel_path}")
    if _private_path(target):
        raise ValueError("Arquivo ou pasta de dados privados do aplicativo.")
    return target


def list_discovered_projects(settings: AppSettings) -> list[dict[str, Any]]:
    """Lista a fixture padrão e as pastas da pasta de projetos configurada, sem ler conteúdo privado."""
    items: list[dict[str, Any]] = []
    fixture = (settings.root_dir / "tests" / "fixtures" / "sample_workspace").resolve()
    if fixture.exists():
        items.append(
            {
                "name": "🧪 Fixture de Teste (Sandbox Seguro)",
                "path": str(fixture),
                "group": "Sandbox",
                "is_protected": False,
                "is_git": (fixture / ".git").exists(),
            }
        )

    items.append(
        {
            "name": "⚙️ SmellsLikeTech-AIHub (Este Projeto)",
            "path": str(settings.root_dir.resolve()),
            "group": "AI Hub",
            "is_protected": False,
            "is_git": (settings.root_dir / ".git").exists(),
        }
    )

    prot_low = {p.lower() for p in settings.protected_repositories}
    seen_paths: set[Path] = {item_p for item in items if (item_p := Path(item["path"]).resolve())}

    projects_root = settings.projects_root()
    roots = [(str(projects_root), "Projetos")]
    # Na instalação padrão em D:, também lista as pastas na raiz do disco, como antes.
    if not settings.storage.projects_dir and projects_root.as_posix().upper().startswith("D:/"):
        roots.append(("D:/", "D:\\"))
    for parent_str, group_label in roots:
        parent = Path(parent_str)
        if not parent.exists():
            continue
        try:
            for entry in sorted(parent.iterdir(), key=lambda x: x.name.lower()):
                if not entry.is_dir() or entry.name.startswith(".") or entry.name in IGNORED_DIRS:
                    continue
                res_entry = entry.resolve()
                if res_entry in seen_paths:
                    continue
                # Se a pasta contém uma subpasta direta com project.godot ou .git (ex.: Nirwana-DarkFlorest/NirwanaDarkForest), inclui ambas
                seen_paths.add(res_entry)
                is_prot = entry.name.lower() in prot_low
                items.append(
                    {
                        "name": entry.name,
                        "path": str(res_entry),
                        "group": group_label,
                        "is_protected": is_prot,
                        "is_git": (entry / ".git").exists(),
                    }
                )
                if group_label == "Projetos":
                    try:
                        for sub in sorted(entry.iterdir(), key=lambda x: x.name.lower()):
                            if not sub.is_dir() or sub.name.startswith(".") or sub.name in IGNORED_DIRS:
                                continue
                            if (sub / "project.godot").exists() or (sub / ".git").exists():
                                sub_res = sub.resolve()
                                if sub_res not in seen_paths:
                                    seen_paths.add(sub_res)
                                    items.append(
                                        {
                                            "name": f"{entry.name}/{sub.name}",
                                            "path": str(sub_res),
                                            "group": group_label,
                                            "is_protected": is_prot or (sub.name.lower() in prot_low),
                                            "is_git": (sub / ".git").exists() or (entry / ".git").exists(),
                                        }
                                    )
                    except Exception:
                        pass
        except Exception:
            continue
    return items


def open_native_folder_dialog(initial_dir: str = "") -> str:
    """Abre seletor nativo de pastas do Windows (WinForms STA)."""
    if os.name != "nt":
        return ""
    start_dir = initial_dir if initial_dir and Path(initial_dir).exists() else str(Path.home())
    ps_script = (
        "Add-Type -AssemblyName System.Windows.Forms; "
        "$dlg = New-Object System.Windows.Forms.FolderBrowserDialog; "
        "$dlg.Description = 'Selecione a pasta do projeto local para abrir no Smells Like Tech AI Hub'; "
        f"$dlg.SelectedPath = '{start_dir.replace(chr(39), chr(39)*2)}'; "
        "$dlg.ShowNewFolderButton = $true; "
        "if ($dlg.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $dlg.SelectedPath }"
    )
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-STA", "-Command", ps_script],
            capture_output=True,
            text=True, encoding="utf-8", errors="replace",
            timeout=120,
            check=False,
            **win_no_window_kwargs(),
        )
        return (proc.stdout or "").strip()
    except Exception:
        return ""


def list_workspace_files(workspace_root: Path, subdir: str = "", max_files: int = 450) -> list[dict[str, Any]]:
    base = _resolve_inside_workspace(workspace_root, subdir)
    if not base.exists() or not base.is_dir():
        return []
    out: list[dict[str, Any]] = []
    ws_res = workspace_root.resolve()

    skip_exts = (
        ".pyc",
        ".pyo",
        ".exe",
        ".dll",
        ".pdb",
        ".import",
        ".uid",
        ".ctex",
        ".stex",
        ".pck",
        ".apk",
        ".aab",
    )

    for root, dirs, files in os.walk(base):
        def visible_directory(name: str) -> bool:
            if name in IGNORED_DIRS or name.startswith(".aider"):
                return False
            folder = Path(root) / name
            try:
                return folder.resolve() == folder and not _private_path(folder)
            except (OSError, RuntimeError):
                return False

        dirs[:] = sorted(filter(visible_directory, dirs))
        for fname in sorted(files):
            if fname.lower().endswith(skip_exts):
                continue
            fpath = Path(root) / fname
            try:
                resolved = fpath.resolve()
                if not resolved.is_relative_to(ws_res) or _private_path(resolved) or fpath.is_symlink():
                    continue
                rel = resolved.relative_to(ws_res).as_posix()
                sz = fpath.stat().st_size
            except (OSError, RuntimeError):
                continue
            out.append({"path": rel, "size_bytes": sz})
            if len(out) >= max_files:
                return out
    return out


def read_workspace_file(
    workspace_root: Path, rel_path: str, start_line: int = 1, end_line: int = 400
) -> dict[str, Any]:
    target = _resolve_inside_workspace(workspace_root, rel_path)
    if not target.exists() or not target.is_file():
        raise FileNotFoundError(f"Arquivo não encontrado: {rel_path}")
    if target.stat().st_size > 2 * 1024 * 1024:
        raise ValueError("Arquivo maior que 2 MiB (binário ou grande demais para leitura direta).")
    raw = target.read_text(encoding="utf-8", errors="replace")
    lines = raw.splitlines()
    s = max(1, start_line)
    e = min(len(lines), max(s, end_line))
    sliced = lines[s - 1 : e]
    return {
        "path": target.relative_to(workspace_root.resolve()).as_posix(),
        "total_lines": len(lines),
        "start_line": s,
        "end_line": e,
        "content": "\n".join(sliced),
        "full_content": raw if len(lines) <= 1200 else None,
    }


def search_workspace_text(workspace_root: Path, query: str, max_hits: int = 40) -> list[dict[str, Any]]:
    q = query.strip()
    if not q:
        return []
    hits: list[dict[str, Any]] = []
    for item in list_workspace_files(workspace_root, max_files=300):
        if item["size_bytes"] > 512 * 1024:
            continue
        fpath = workspace_root / item["path"]
        try:
            text = fpath.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        for idx, line in enumerate(text.splitlines(), start=1):
            if q.lower() in line.lower():
                hits.append({"path": item["path"], "line": idx, "snippet": line.strip()[:180]})
                if len(hits) >= max_hits:
                    return hits
    return hits


def _find_git_root(workspace_root: Path) -> Path | None:
    cur = workspace_root.resolve()
    for candidate in (cur, *cur.parents):
        if (candidate / ".git").exists():
            return candidate
        if candidate.parent == candidate:
            break
    return None


def get_workspace_git_info(workspace_root: Path) -> dict[str, Any]:
    git_root = _find_git_root(workspace_root)
    if not git_root:
        return {"is_git": False, "branch": "", "status": "", "diff": ""}
    try:
        nw = win_no_window_kwargs()
        br = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=str(git_root),
            capture_output=True,
            text=True, encoding="utf-8", errors="replace",
            timeout=5,
            check=False,
            **nw,
        ).stdout.strip()
        st = subprocess.run(
            ["git", "status", "--short"],
            cwd=str(git_root),
            capture_output=True,
            text=True, encoding="utf-8", errors="replace",
            timeout=5,
            check=False,
            **nw,
        ).stdout.strip()
        df = subprocess.run(
            ["git", "diff"],
            cwd=str(git_root),
            capture_output=True,
            text=True, encoding="utf-8", errors="replace",
            timeout=8,
            check=False,
            **nw,
        ).stdout
        return {
            "is_git": True,
            "git_root": str(git_root),
            "branch": br,
            "status": st,
            "diff": df[:48000],
        }
    except Exception as exc:
        return {"is_git": True, "branch": "", "status": f"Erro git: {sanitize_text(str(exc))}", "diff": ""}


def get_workspace_git_recent_commits(workspace_root: Path, limit: int = 12) -> dict[str, Any]:
    git_root = _find_git_root(workspace_root)
    if not git_root:
        return {"is_git": False, "commits": ""}
    safe_limit = max(1, min(30, int(limit or 12)))
    try:
        nw = win_no_window_kwargs()
        out = subprocess.run(
            ["git", "log", f"-n{safe_limit}", "--stat", "--date=short", "--pretty=format:%h [%ad] %an: %s"],
            cwd=str(git_root),
            capture_output=True,
            text=True, encoding="utf-8", errors="replace",
            timeout=8,
            check=False,
            **nw,
        ).stdout.strip()
        return {"is_git": True, "git_root": str(git_root), "commits": out[:16000]}
    except Exception as exc:
        return {"is_git": True, "commits": f"Erro git log: {sanitize_text(str(exc))}"}


TOOL_LABELS = {
    "list_project_files": "Listando os arquivos do projeto",
    "read_project_file": "Lendo um arquivo do projeto",
    "search_in_project": "Buscando no projeto",
    "git_recent_commits": "Lendo os commits recentes",
    "git_workspace_diff": "Lendo as alterações do Git",
    "propose_file_patch": "Preparando uma proposta de edição",
    "propose_file_edit": "Preparando uma proposta de arquivo",
    "propose_terminal_command": "Preparando uma proposta de comando",
    "search_project_memory": "Consultando a memória do projeto",
}

STUDIO_AGENT_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_project_files",
            "description": "Lista os arquivos do projeto/workspace selecionado pelo usuário.",
            "parameters": {
                "type": "object",
                "properties": {
                    "subdir": {"type": "string", "description": "Subpasta opcional (vazio para raiz do projeto)."}
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_project_file",
            "description": "Lê o conteúdo de um arquivo do projeto.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Caminho relativo ao workspace (ex.: src/main.py)."},
                    "start_line": {"type": "integer", "description": "Linha inicial (1-based)."},
                    "end_line": {"type": "integer", "description": "Linha final inclusiva."},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_in_project",
            "description": "Busca um termo ou símbolo em todos os arquivos de texto do projeto.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Texto ou identificador a buscar."}
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "git_workspace_diff",
            "description": "Mostra a branch atual, `git status` e `git diff` do workspace.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "git_recent_commits",
            "description": "Lê o histórico dos últimos commits do repositório Git do projeto (`git log --stat`).",
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "description": "Quantidade de commits recentes (padrão 12, máx 30)."}
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_project_memory",
            "description": "Busca na memória de longo prazo do projeto (ai-memory): decisões, tentativas que falharam e pendências deixadas por outros agentes. Só funciona com a integração ai-memory ligada no Studio.",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string", "description": "Palavras-chave da busca."}},
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "propose_file_patch",
            "description": "Edita trechos específicos de um arquivo existente (substituição cirúrgica rápida sem reescrever o arquivo inteiro), gerando um cartão visual de Diff para o usuário aprovar com 1 clique. PREFIRA SEMPRE esta ferramenta para editar arquivos existentes!",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Caminho relativo do arquivo no projeto."},
                    "explanation": {"type": "string", "description": "Resumo curto da correção proposta."},
                    "patches": {
                        "type": "array",
                        "description": "Lista de substituições {target, replacement} no arquivo.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "target": {"type": "string", "description": "Trecho exato atual do arquivo a substituir."},
                                "replacement": {"type": "string", "description": "Novo trecho de código substituto."},
                            },
                            "required": ["target", "replacement"],
                        },
                    },
                },
                "required": ["path", "explanation", "patches"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "propose_file_edit",
            "description": "Cria um arquivo novo ou substitui um arquivo pequeno inteiro, gerando um cartão visual de Diff para aprovação de 1 clique. Para arquivos existentes grandes (>80 linhas), prefira `propose_file_patch`.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Caminho relativo do arquivo no projeto."},
                    "explanation": {"type": "string", "description": "Resumo curto da alteração proposta."},
                    "new_content": {"type": "string", "description": "Conteúdo completo atualizado do arquivo."},
                },
                "required": ["path", "explanation", "new_content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "propose_terminal_command",
            "description": "Propõe executar um comando de teste/build no workspace (ex.: ['pytest', '-q'] ou ['npm', 'test']), aguardando aprovação de 1 clique do usuário.",
            "parameters": {
                "type": "object",
                "properties": {
                    "argv": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Lista de argumentos do comando (sem shell encadeado).",
                    },
                    "explanation": {"type": "string", "description": "Por que executar este comando."},
                },
                "required": ["argv", "explanation"],
            },
        },
    },
]


class StudioEngine(Conversations):
    """Gerencia sessões de chat agêntico, ações pendentes (diffs/comandos), hot-swap de modelos e telemetria."""

    @staticmethod
    def _compact_conversation_for_context(conversation: list[dict[str, Any]], max_context_length: int) -> None:
        """Compacta saídas antigas de ferramentas para caber na janela de contexto configurada sem erro `context_exceeded`."""
        # validate_and_normalize_chat_request usa approx_chars // 3 <= max_context_length
        char_budget = max(12000, int(max_context_length * 2.55))

        def _total_chars() -> int:
            return sum(len(json.dumps(m, ensure_ascii=False)) for m in conversation)

        if _total_chars() <= char_budget:
            return

        tool_indices = [idx for idx, m in enumerate(conversation) if m.get("role") == "tool"]
        # Fase 1: reduz saídas antigas de ferramentas preservando as 2 mais recentes maiores
        for idx in tool_indices[:-2]:
            if _total_chars() <= char_budget:
                return
            content = str(conversation[idx].get("content") or "")
            if len(content) > 650:
                conversation[idx]["content"] = (
                    content[:550] + "\n...[saída de ferramenta anterior compactada para preservar contexto]..."
                )

        # Fase 2: se ainda exceder, limita também as 2 últimas saídas de ferramentas
        for idx in tool_indices[-2:]:
            if _total_chars() <= char_budget:
                return
            content = str(conversation[idx].get("content") or "")
            if len(content) > 2500:
                conversation[idx]["content"] = (
                    content[:2300] + "\n...[trecho truncado para caber na janela de contexto]..."
                )

        # Fase 3: se o histórico de mensagens antigas for imenso, remove pares antigos após system prompt
        while _total_chars() > char_budget and len(conversation) > 4:
            if conversation[1].get("role") in ("user", "assistant") and not conversation[1].get("tool_calls"):
                conversation.pop(1)
            else:
                break

    # --- Hot-Swap de Modelo e Telemetria na Máquina Colab ---

    def switch_remote_model(self, new_model_id: str, context_length: int = 16384) -> dict[str, Any]:
        """Troca o modelo carregado na VM Colab ativa sem precisar recriar a VM (evita 2 modelos em VRAM)."""
        if ":cloud" in new_model_id.lower() or new_model_id.lower().endswith("-cloud"):
            raise ValueError("Modelos ':cloud' são estritamente proibidos.")

        sup = self.supervisor
        sup.require_model_allowed(new_model_id)
        if not sup._inference_lock.acquire(blocking=False):
            raise ValueError("Aguarde o término da geração em andamento.")
        sup._active_inferences += 1
        try:
            return self._swap(new_model_id, context_length)
        finally:
            sup._active_inferences -= 1
            sup._last_activity_monotonic = time.monotonic()
            sup._inference_lock.release()

    def _swap(self, new_model_id, context_length):
        item = self.supervisor.media.get(new_model_id)
        if not item and not self.settings.get_model(new_model_id):
            raise ValueError("Modelo fora do catálogo.")
        hf_access.require_access(self.settings, item)
        self.supervisor.preflight_inference_guard()
        with self._lock:
            if any(turn["active"] for turn in self._turns.values()):
                raise ValueError("Aguarde os chats em execução antes de trocar o modelo.")
        active = self.supervisor.storage.get_active_managed_sessions()
        if not active:
            raise RuntimeError("Nenhuma máquina do Google Colab está conectada no momento.")

        sess = active[0]
        sname = sess["session_name"]
        old_model = sess.get("model_id") or ""

        # Descarrega modelo anterior da VRAM antes de puxar/carregar o novo
        if item and (sess.get("vram_total_mib") or 0) < item["min_free_vram_gib"] * 1024:
            raise ValueError("VRAM insuficiente para o modelo selecionado.")
        ram = (sess.get("ram_total_mib") or 0) / 1024
        if item and ram and ram < (item.get("min_ram_gib") or 0):
            raise ValueError(f"{item['name']} precisa de {item['min_ram_gib']} GiB de RAM, e esta máquina tem "
                             f"{ram:.0f} GiB. Conecte outra GPU ou use High-RAM.")
        if old_model and old_model not in self.supervisor.media and old_model != new_model_id:
            self.supervisor.colab.exec_inline_python(
                sname,
                f"import subprocess; subprocess.run(['ollama', 'stop', {old_model!r}], check=False)",
                timeout=25.0,
            )

        install_script = self.settings.root_dir / "colab" / "install_engine.py"

        def _on_swap_prog(pdoc: dict[str, Any]) -> None:
            self.supervisor.note_vm_signal()
            self.supervisor._update_progress(
                state="switching_model",
                stage=str(pdoc.get("stage") or "pulling_model"),
                percent=float(pdoc.get("percent", 50.0)),
                detail=str(pdoc.get("detail") or f"Baixando {new_model_id}..."),
                eta_seconds=pdoc.get("eta_seconds"),
                bytes_done=int(pdoc.get("bytes_done") or 0),
                bytes_total=int(pdoc.get("bytes_total") or 0),
                speed_mbps=float(pdoc.get("speed_mbps") or 0.0),
            )

        if item:
            multimedia.prepare(self.supervisor, sname, item, sess["lease_expires_at_utc"])
        else:
            exec_fn = getattr(self.supervisor.colab, "exec_script_streaming", None)
            if callable(exec_fn) and type(self.supervisor.colab).__name__ == "ColabBackend":
                ok, out, err = self.supervisor.colab.exec_script_streaming(
                    sname,
                    install_script,
                    env_vars={
                        "AIHUB_ENGINE": "ollama",
                        "AIHUB_MODEL": new_model_id,
                        "AIHUB_CONTEXT_LENGTH": str(context_length),
                    },
                    timeout=900.0,
                    on_progress=_on_swap_prog,
                )
            else:
                ok, out, err = self.supervisor.colab.exec_script(
                    sname,
                    install_script,
                    env_vars={
                        "AIHUB_ENGINE": "ollama",
                        "AIHUB_MODEL": new_model_id,
                        "AIHUB_CONTEXT_LENGTH": str(context_length),
                    },
                    timeout=900.0,
                )
            if not ok:
                self.supervisor._update_progress(state="connected", percent=100.0, detail=f"Mantido modelo anterior ({old_model}).")
                raise RuntimeError(f"Falha ao carregar modelo '{new_model_id}' na VM: {err or sanitize_text(out)[:300]}")

        hw_doc = json.loads(sess.get("hardware_json") or "{}")
        hw_doc["configured_context_length"] = context_length
        self.supervisor.storage.upsert_session(
            {
                "session_name": sname,
                "model_id": new_model_id,
                "engine": "diffusers" if item else "ollama",
                "transport": "colab_exec" if item else sess["transport"],
                "hardware_json": json.dumps(hw_doc, ensure_ascii=False),
            }
        )
        lease = self.supervisor.colab.read_lease(sname) or {}
        self.supervisor.colab.write_lease(
            sname, {**lease, "transport": "colab_exec" if item else sess["transport"], "model_id": new_model_id, "context_length": context_length}
        )
        self.supervisor.storage.log_event(
            "INFO", "model", f"Hot-swap de modelo na sessão '{sname}': {old_model} -> {new_model_id} (ctx={context_length})", sname
        )
        return {"ok": True, "session_name": sname, "model_id": new_model_id, "context_length": context_length}

    def inspect_live_remote_telemetry(self) -> dict[str, Any]:
        """Consulta uso real de VRAM/GPU/RAM/Disco/Ollama na VM sob demanda do usuário (não roda em loop ocioso)."""
        active = self.supervisor.storage.get_active_managed_sessions()
        if not active:
            return {"connected": False}
        sess = active[0]
        sname = sess["session_name"]
        script = (
            "import json, shutil, subprocess\n"
            "def run(c):\n"
            "    p = subprocess.run(c, capture_output=True, text=True, check=False)\n"
            "    return p.stdout.strip()\n"
            "gpu_line = run(['nvidia-smi', '--query-gpu=name,memory.used,memory.total,utilization.gpu,temperature.gpu', '--format=csv,noheader,nounits'])\n"
            "ollama_ps = run(['ollama', 'ps'])\n"
            "mem_used, mem_tot = 0, 0\n"
            "with open('/proc/meminfo') as f:\n"
            "    lines = f.read().splitlines()\n"
            "mt = next((int(x.split()[1])//1024 for x in lines if x.startswith('MemTotal:')), 0)\n"
            "ma = next((int(x.split()[1])//1024 for x in lines if x.startswith('MemAvailable:')), 0)\n"
            "d = shutil.disk_usage('/content')\n"
            "print('AIHUB_TELEM:' + json.dumps({'gpu_csv': gpu_line, 'ollama_ps': ollama_ps, 'ram_used_mib': mt - ma, 'ram_total_mib': mt, 'disk_used_gib': round(d.used/(1024**3),2), 'disk_total_gib': round(d.total/(1024**3),2)}))\n"
        )
        ok, out, err = self.supervisor.colab.exec_inline_python(sname, script, timeout=25.0)
        if not ok:
            return {"connected": True, "session_name": sname, "error": err}
        for line in reversed(out.splitlines()):
            if line.startswith("AIHUB_TELEM:"):
                raw = json.loads(line[len("AIHUB_TELEM:") :])
                parts = [p.strip() for p in (raw.get("gpu_csv") or "").split(",")]
                gpu_info = {}
                if len(parts) >= 5:
                    gpu_info = {
                        "name": parts[0],
                        "vram_used_mib": int(float(parts[1])),
                        "vram_total_mib": int(float(parts[2])),
                        "gpu_util_pct": int(float(parts[3])),
                        "temp_c": int(float(parts[4])),
                    }
                return {
                    "connected": True,
                    "session_name": sname,
                    "gpu": gpu_info,
                    "ram_used_mib": raw.get("ram_used_mib"),
                    "ram_total_mib": raw.get("ram_total_mib"),
                    "disk_used_gib": raw.get("disk_used_gib"),
                    "disk_total_gib": raw.get("disk_total_gib"),
                    "ollama_ps": raw.get("ollama_ps", ""),
                }
        return {"connected": True, "session_name": sname}

    # --- Loop Agêntico de Engenharia de Software no Chat do Studio ---

    async def _generate(self, *, thread_id, safe_ws, sess, snap, progress, generation, reference=None):
        model_id = snap.allowed_model or "qwen3.5:9b"
        if model_id in self.supervisor.media:
            with self._db(thread_id) as db:
                prompt = db.execute("SELECT content FROM studio_messages WHERE thread_id=? AND id=? AND role='user'",
                                    (thread_id, progress["request_id"])).fetchone()[0]
            item = self.supervisor.media[model_id]
            try:
                data = await asyncio.to_thread(multimedia.generate, self.supervisor, snap, prompt,
                                               generation, progress, reference)
                if not data and not progress["cancelled"]:
                    raise RuntimeError("O modelo não retornou nenhum arquivo.")
            except Exception as exc:
                data = None
                progress["last_error"] = sanitize_text(str(exc)) if isinstance(exc, RuntimeError) else (
                    "A geração foi interrompida. Verifique a sessão e tente novamente.")
            with self._lock, self._db(thread_id) as db:
                if not db.execute("SELECT 1 FROM studio_threads WHERE id=?", (thread_id,)).fetchone():
                    return
                metrics = {"params": generation}
                if progress["cancelled"]:
                    data = None
                    content = "Geração cancelada."
                    progress["last_error"] = ""
                    metrics["media_error"] = True
                elif data:
                    content = item["name"] + (" · Com referência" if reference else "")
                    if progress.get("degraded"):
                        # Faltou VRAM e o Colab gerou com menos quadros ou resolução menor.
                        content += " · Gerado com " + ", ".join(progress["degraded"]) + " por falta de memória"
                    if progress.get("prompt_en"):
                        # A pessoa vê exatamente o que o modelo leu.
                        content += "\n\nEste modelo só entende inglês. Pedido traduzido: " + progress["prompt_en"]
                    metrics["media"] = "mp4" if item["category"] == "Vídeo" else "png"
                    if progress.get("benchmark"):
                        metrics["benchmark"] = progress["benchmark"]
                else:
                    content = "Não foi possível gerar a mídia. " + progress["last_error"]
                    metrics["media_error"] = True
                now = to_utc_iso()
                db.execute("""INSERT INTO studio_messages(thread_id,role,content,model_id,metrics_json,created_at_utc,artifact)
                              VALUES (?, 'assistant', ?, ?, ?, ?, ?)""",
                           (thread_id, content, model_id, json.dumps(metrics), now, data))
                db.execute("UPDATE studio_threads SET updated_at_utc=? WHERE id=?", (now, thread_id))
                if data:
                    self._complete(db, progress)
            if progress["last_error"]:
                raise RuntimeError(progress["last_error"])
            return
        private = thread_id.startswith("tmp_")
        inference_ms = 0.0
        with self._db(thread_id) as conn:
            history_rows = conn.execute(
                "SELECT role, content FROM studio_messages WHERE thread_id = ? AND id<=? ORDER BY id DESC LIMIT 12",
                (thread_id, progress["request_id"]),
            ).fetchall()

        history_msgs = [
            {"role": r["role"], "content": r["content"]}
            for r in reversed(history_rows)
            if r["role"] in ("user", "assistant")
        ]

        sys_prompt = (
            "Você é o assistente de engenharia de software do Smells Like Tech AI Hub Studio (estilo Antigravity / Claude Code / Codex).\n"
            f"Workspace local ativo: {safe_ws}\n"
            "Responda sempre em português claro e direto. Regras de eficiência e ferramentas:\n"
            "- Use `list_project_files`, `read_project_file`, `search_in_project`, `git_recent_commits` e `git_workspace_diff` para inspecionar o código e histórico real.\n"
            "- Ao editar arquivos existentes, PREFIRA SEMPRE `propose_file_patch` (substituindo apenas os trechos modificados) em vez de reescrever o arquivo inteiro; use `propose_file_edit` apenas para arquivos novos ou muito curtos.\n"
            "- Para rodar testes, builds ou comandos Git/GH/Wrangler, use `propose_terminal_command` com lista argv.\n"
            "- Se o pedido do usuário tiver muitas frentes independentes (ex.: vários bugs + deploy + backup), resolva e proponha os patches prioritários primeiro com qualidade e explique o próximo passo."
        )

        conversation: list[dict[str, Any]] = [{"role": "system", "content": sys_prompt}, *history_msgs]
        previous = progress["partial_note"]
        if previous:
            conversation.extend([{"role": "assistant", "content": previous},
                                 {"role": "user", "content": "Continue de onde parou. Não repita o trecho nem ações anteriores."}])
        tool_events: list[dict[str, Any]] = []
        created_action_ids: list[str] = []
        reasoning_blocks: list[str] = []
        intermediate_notes: list[str] = []
        total_prompt_tokens = 0
        total_completion_tokens = 0
        asked = history_msgs[-1] if history_msgs else {}
        t0 = time.monotonic()
        final_answer = ""
        job_status = "succeeded"
        job_stop_reason = ""
        max_steps = 18

        current_step_num = 1
        track = StageTracker(progress)
        try:
            for _step in range(max_steps):
                current_step_num = _step + 1
                if progress["cancelled"]:
                    job_status = "cancelled"
                    job_stop_reason = "user_cancelled_chat"
                    notes_prefix = ("\n\n".join(intermediate_notes).strip() + "\n\n---\n\n") if intermediate_notes else ""
                    final_answer = (
                        f"{notes_prefix}⏹️ **Resposta interrompida a pedido do usuário na etapa {current_step_num}.**\n\n"
                        f"Foram preservadas **{len(tool_events)}** leituras/ações e **{len(created_action_ids)}** propostas de Diff/comando acima."
                    )
                    break

                self._compact_conversation_for_context(conversation, snap.max_context_length)
                # O tamanho da resposta é decisão do modelo: não há porcentagem nem previsão honesta.
                place = f"Etapa {current_step_num} · " if current_step_num > 1 else ""
                track.stage(f"read{current_step_num}", "Modelo lendo o pedido" if current_step_num == 1 else
                            "Modelo lendo os resultados", f"{place}{model_id} lendo o pedido na GPU · nenhum token ainda",
                            step=current_step_num, tokens=0, tokens_per_second=None)
                prefix = "\n\n".join(filter(None, [previous, *intermediate_notes]))
                last_flush = 0.0

                def partial(text, *, force=False):
                    nonlocal last_flush
                    current = time.monotonic()
                    if text and (force or current - last_flush >= 0.5):
                        progress.update(partial_note="\n\n".join(filter(None, [prefix, text])))
                        last_flush = current

                count, first, shown = 0, 0.0, 0.0

                def tick(kind):
                    """Cada evento do Ollama traz um token: contagem e ritmo medidos, não estimados."""
                    nonlocal count, first, shown
                    now = time.monotonic()
                    count += 1
                    first = first or now
                    if count > 1 and now - shown < 0.5:
                        return
                    shown = now
                    speed = round((count - 1) / (now - first), 1) if now - first >= 1 else None
                    names = {"reasoning": ("think", "Modelo raciocinando"), "tool": ("call", "Modelo escolhendo uma ferramenta")}
                    name, label = names.get(kind, ("write", "Modelo escrevendo"))
                    pace = f" · {speed} tokens/s".replace(".", ",") if speed else ""
                    track.signal()
                    track.stage(f"{name}{current_step_num}", label, f"{place}{label} · {count} tokens{pace}",
                                tokens=count, tokens_per_second=speed)

                partial.tick = tick
                req_payload = validate_and_normalize_chat_request(
                    {
                        "model": model_id,
                        "messages": conversation,
                        "tools": STUDIO_AGENT_TOOLS,
                        "stream": False,
                        "temperature": 0.1,
                        **(generation or {}),
                    },
                    allowed_model=snap.allowed_model,
                    max_context_length=snap.max_context_length,
                    max_output_tokens=snap.max_output_tokens,
                )
                if reference:
                    # A imagem entra só no pedido enviado: não conta como texto nem fica na conversa.
                    url = f"data:{multimedia.image_type(reference)};base64,{reference}"
                    req_payload["messages"] = [
                        {**m, "content": [{"type": "text", "text": m["content"]},
                                          {"type": "image_url", "image_url": {"url": url}}]} if m is asked else m
                        for m in req_payload["messages"]]

                status_code, body, _lat = await self.supervisor.forward_inference_request(
                    method="POST",
                    remote_path="/v1/chat/completions",
                    json_body=req_payload,
                    agent_name="aihub-desktop-studio",
                    cancelled=lambda: progress["cancelled"],
                    expected_session=snap,
                    on_partial=partial,
                )
                inference_ms += _lat
                if progress["cancelled"]:
                    continue
                if status_code != 200 or not isinstance(body, dict):
                    raise RuntimeError(f"Erro na inferência ({status_code}): {sanitize_text(str(body))[:300]}")

                m_stats = inspect_chat_completion_metrics(body)
                total_prompt_tokens += m_stats.get("prompt_tokens") or 0
                total_completion_tokens += m_stats.get("completion_tokens") or 0

                msg = ((body.get("choices") or [{}])[0]).get("message") or {}
                reas = msg.get("reasoning") or msg.get("reasoning_content") or ""
                if isinstance(reas, str) and reas.strip():
                    reasoning_blocks.append(reas.strip())

                tool_calls = msg.get("tool_calls") or []
                content_txt = (msg.get("content") or "").strip()

                if not tool_calls:
                    final_answer = content_txt or ("\n\n".join(intermediate_notes).strip() or "Operação concluída.")
                    break

                if content_txt:
                    intermediate_notes.append(content_txt)
                    partial(content_txt, force=True)

                conversation.append(
                    {
                        "role": "assistant",
                        "content": content_txt,
                        "tool_calls": tool_calls,
                    }
                )

                for tc in tool_calls:
                    if progress["cancelled"]:
                        break
                    tc_id = tc.get("id") or f"call_{uuid.uuid4().hex[:8]}"
                    fn = tc.get("function") or {}
                    fn_name = fn.get("name", "")
                    raw_args = fn.get("arguments", "{}")
                    try:
                        args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
                    except Exception:
                        args = {}

                    label = TOOL_LABELS.get(fn_name, "Executando uma ferramenta neste PC")
                    track.stage(f"tool{len(tool_events)}", label, f"{place}{label}…")

                    tool_result, ev_summary, new_act_id = await asyncio.to_thread(
                        self._execute_studio_tool,
                        fn_name,
                        args,
                        safe_ws,
                        thread_id,
                    )
                    tool_events.append(ev_summary)
                    progress["tools_done"] = [e.get("label", "") for e in tool_events[-10:]]
                    if new_act_id:
                        created_action_ids.append(new_act_id)

                    conversation.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc_id,
                            "content": json.dumps(tool_result, ensure_ascii=False)[:10000],
                        }
                    )
            else:
                notes_prefix = ("\n\n".join(intermediate_notes).strip() + "\n\n---\n\n") if intermediate_notes else ""
                final_answer = (
                    f"{notes_prefix}✅ **Concluí {max_steps} etapas de inspeção e propostas neste turno.**\n\n"
                    "Revise os cartões de aprovação (Diff / Comandos) gerados acima e envie **\"Continue\"** para prosseguir com as próximas etapas."
                )
        except Exception as turn_exc:
            err_clean = sanitize_text(str(turn_exc))
            job_status = "interrupted"
            job_stop_reason = err_clean[:240]
            progress["last_error"] = err_clean
            if not private:
                self.supervisor.storage.log_event(
                    "WARNING",
                    "studio",
                    f"Turno do Studio interrompido na etapa {current_step_num} ({model_id}): {err_clean[:260]}",
                    sess.get("session_name"),
                )
            notes_prefix = progress["partial_note"] + "\n\n" if progress["partial_note"] else ""
            final_answer = (
                f"{notes_prefix}⚠️ **A etapa {current_step_num} foi interrompida antes do fim:** `{err_clean}`\n\n"
                f"- **Trabalho salvo neste turno:** **{len(tool_events)}** ação(ões)/leitura(s) concluída(s) e **{len(created_action_ids)}** proposta(s) de alteração preservada(s) acima.\n"
                + ("Envie outra mensagem para continuar." if private else "Reconecte o mesmo modelo e selecione **Continuar** em Trabalhos.")
            )

        track.finish()
        wall_sec = round(time.monotonic() - t0, 2)
        tps = round(total_completion_tokens / wall_sec, 1) if wall_sec > 0 and total_completion_tokens > 0 else None

        latest = self.supervisor.storage.get_latest_usage_sample(valid_only=True, account_ref=self.supervisor.account_ref)
        rate = Decimal(latest["rate_ccu_per_hour"]) if (latest and latest.get("rate_ccu_per_hour")) else None
        est_ccu = (rate * Decimal(str(inference_ms)) / 3600000).quantize(Decimal("0.0001")) if rate is not None else None

        metrics_doc = {
            "wall_seconds": wall_sec,
            "prompt_tokens": total_prompt_tokens,
            "completion_tokens": total_completion_tokens,
            "tokens_per_second": tps,
            "estimated_ccu": str(est_ccu) if est_ccu is not None else None,
        }

        if not private:
            self.supervisor.storage.record_job(
                {
                    "session_name": sess.get("session_name"),
                    "agent_name": "aihub-desktop-studio",
                    "model_id": model_id,
                    "status": job_status,
                    "latency_ms": round(wall_sec * 1000.0, 1),
                    "prompt_tokens": total_prompt_tokens,
                    "completion_tokens": total_completion_tokens,
                    "tool_calls_count": len(tool_events),
                    "tool_calls_valid": True,
                    "estimated_ccu": est_ccu,
                    "stop_reason": job_stop_reason,
                }
            )

        with self._db(thread_id) as conn:
            if job_status == "succeeded":
                self._complete(conn, progress)
            conn.execute(
                """
                INSERT INTO studio_messages(
                    thread_id, role, content, reasoning, model_id,
                    tool_events_json, pending_actions_json, metrics_json, created_at_utc
                ) VALUES (?, 'assistant', ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    thread_id,
                    final_answer,
                    "\n\n".join(reasoning_blocks),
                    model_id,
                    json.dumps(tool_events, ensure_ascii=False),
                    json.dumps(created_action_ids, ensure_ascii=False),
                    json.dumps(metrics_doc, ensure_ascii=False),
                    to_utc_iso(),
                ),
            )
            conn.execute(
                "UPDATE studio_threads SET updated_at_utc = ? WHERE id = ?",
                (to_utc_iso(), thread_id),
            )

    def _execute_studio_tool(
        self,
        fn_name: str,
        args: dict[str, Any],
        workspace_root: Path,
        thread_id: str,
    ) -> tuple[dict[str, Any], dict[str, Any], str | None]:
        try:
            if fn_name == "list_project_files":
                subdir = str(args.get("subdir") or "")
                files = list_workspace_files(workspace_root, subdir=subdir, max_files=200)
                return (
                    {"files": files, "count": len(files)},
                    {"tool": fn_name, "label": f"📂 Listou arquivos ({len(files)} encontrados)", "ok": True},
                    None,
                )

            if fn_name == "read_project_file":
                rel = str(args.get("path") or "")
                s_line = int(args.get("start_line") or 1)
                e_line = int(args.get("end_line") or 300)
                doc = read_workspace_file(workspace_root, rel, start_line=s_line, end_line=e_line)
                doc.pop("full_content", None)
                return (
                    doc,
                    {"tool": fn_name, "label": f"📄 Leu `{rel}` (linhas {doc['start_line']}..{doc['end_line']})", "ok": True},
                    None,
                )

            if fn_name == "search_in_project":
                q = str(args.get("query") or "")
                hits = search_workspace_text(workspace_root, q)
                return (
                    {"query": q, "hits": hits},
                    {"tool": fn_name, "label": f"🔎 Buscou `{q}` ({len(hits)} ocorrências)", "ok": True},
                    None,
                )

            if fn_name == "git_workspace_diff":
                info = get_workspace_git_info(workspace_root)
                return (
                    info,
                    {"tool": fn_name, "label": f"🌿 Consultou Git (`{info.get('branch') or 'sem git'}`)", "ok": True},
                    None,
                )

            if fn_name == "git_recent_commits":
                lim = int(args.get("limit") or 12)
                log_doc = get_workspace_git_recent_commits(workspace_root, limit=lim)
                return (
                    log_doc,
                    {"tool": fn_name, "label": f"📜 Leu últimos {lim} commits Git", "ok": True},
                    None,
                )

            if fn_name == "search_project_memory":
                try:
                    hits = ai_memory.search(self.settings, str(args.get("query") or ""), str(workspace_root))
                    doc = {"results": hits}
                    ok = True
                except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired) as exc:
                    doc, ok = {"error": str(exc)}, False
                return (doc, {"tool": fn_name, "label": "🧠 Consultou a memória do projeto", "ok": ok}, None)

            if fn_name == "propose_file_patch":
                rel = str(args.get("path") or "").strip()
                explanation = str(args.get("explanation") or "Patch cirúrgico proposto pelo assistente")
                patches = args.get("patches") or []
                if not isinstance(patches, list) or not patches:
                    raise ValueError("Campo 'patches' deve ser uma lista não vazia de objetos {target, replacement}.")
                target = _resolve_inside_workspace(workspace_root, rel)
                if not target.exists():
                    raise FileNotFoundError(f"Arquivo '{rel}' não existe; use `propose_file_edit` para criar arquivo novo.")
                disk_content = target.read_text(encoding="utf-8", errors="replace")
                rel_clean = target.relative_to(workspace_root.resolve()).as_posix()

                # Se já houver edição pendente para o mesmo arquivo nesta conversa, aplica sobre ela
                base_content = disk_content
                with self._db(thread_id) as conn:
                    prev_pending = conn.execute(
                        "SELECT new_content FROM studio_pending_actions WHERE thread_id = ? AND target_path = ? AND status = 'pending' AND action_type = 'file_edit' ORDER BY created_at_utc DESC LIMIT 1",
                        (thread_id, rel_clean),
                    ).fetchone()
                    if prev_pending and prev_pending["new_content"] is not None:
                        base_content = str(prev_pending["new_content"])

                use_crlf = "\r\n" in base_content
                working_norm = base_content.replace("\r\n", "\n")
                for idx_p, p_item in enumerate(patches, start=1):
                    if not isinstance(p_item, dict):
                        raise ValueError(f"Patch #{idx_p} inválido.")
                    t_str = str(p_item.get("target") or "").replace("\r\n", "\n")
                    r_str = str(p_item.get("replacement") or "").replace("\r\n", "\n")
                    if not t_str:
                        raise ValueError(f"Patch #{idx_p}: 'target' não pode ser vazio.")
                    if t_str not in working_norm:
                        return (
                            {
                                "ok": False,
                                "error": f"Patch #{idx_p}: trecho 'target' não encontrado exatamente em `{rel_clean}`. Leia o trecho exato com `read_project_file` e tente novamente.",
                            },
                            {"tool": fn_name, "label": f"⚠️ Patch em `{rel_clean}` exigiu releitura de linhas", "ok": False},
                            None,
                        )
                    working_norm = working_norm.replace(t_str, r_str, 1)

                new_content = working_norm.replace("\n", "\r\n") if use_crlf else working_norm
                diff_lines = list(
                    difflib.unified_diff(
                        disk_content.splitlines(),
                        new_content.splitlines(),
                        fromfile=f"a/{rel_clean}",
                        tofile=f"b/{rel_clean}",
                        lineterm="",
                    )
                )
                diff_text = "\n".join(diff_lines) if diff_lines else "(Sem diferenças textuais)"
                act_id = f"act_{uuid.uuid4().hex[:12]}"
                with self._db(thread_id) as conn:
                    conn.execute(
                        """
                        INSERT INTO studio_pending_actions(
                            action_id, thread_id, workspace_path, action_type, status,
                            target_path, explanation, diff_preview, new_content, created_at_utc
                        ) VALUES (?, ?, ?, 'file_edit', 'pending', ?, ?, ?, ?, ?)
                        """,
                        (
                            act_id,
                            thread_id,
                            str(workspace_root),
                            rel_clean,
                            explanation,
                            diff_text[:48000],
                            new_content,
                            to_utc_iso(),
                        ),
                    )
                return (
                    {"ok": True, "status": "pending_user_approval", "action_id": act_id, "path": rel_clean, "patches_applied": len(patches)},
                    {"tool": fn_name, "label": f"🩹 Propôs patch cirúrgico em `{rel_clean}` ({len(patches)} bloco(s))", "ok": True},
                    act_id,
                )

            if fn_name == "propose_file_edit":
                rel = str(args.get("path") or "").strip()
                explanation = str(args.get("explanation") or "Edição proposta pelo assistente")
                new_content = str(args.get("new_content") or "")
                target = _resolve_inside_workspace(workspace_root, rel)
                old_content = target.read_text(encoding="utf-8", errors="replace") if target.exists() else ""
                rel_clean = target.relative_to(workspace_root.resolve()).as_posix()

                diff_lines = list(
                    difflib.unified_diff(
                        old_content.splitlines(),
                        new_content.splitlines(),
                        fromfile=f"a/{rel_clean}",
                        tofile=f"b/{rel_clean}",
                        lineterm="",
                    )
                )
                diff_text = "\n".join(diff_lines) if diff_lines else "(Sem diferenças textuais)"
                act_id = f"act_{uuid.uuid4().hex[:12]}"
                with self._db(thread_id) as conn:
                    conn.execute(
                        """
                        INSERT INTO studio_pending_actions(
                            action_id, thread_id, workspace_path, action_type, status,
                            target_path, explanation, diff_preview, new_content, created_at_utc
                        ) VALUES (?, ?, ?, 'file_edit', 'pending', ?, ?, ?, ?, ?)
                        """,
                        (
                            act_id,
                            thread_id,
                            str(workspace_root),
                            rel_clean,
                            explanation,
                            diff_text[:48000],
                            new_content,
                            to_utc_iso(),
                        ),
                    )
                return (
                    {"status": "pending_user_approval", "action_id": act_id, "path": rel_clean},
                    {"tool": fn_name, "label": f"✏️ Propôs edição em `{rel_clean}` (aguardando 1 clique)", "ok": True},
                    act_id,
                )

            if fn_name == "propose_terminal_command":
                argv_raw = args.get("argv") or []
                if not isinstance(argv_raw, list) or not argv_raw:
                    raise ValueError("argv deve ser uma lista não vazia.")
                argv = [str(x) for x in argv_raw if str(x).strip()]
                joined_low = " ".join(argv).lower()
                for bad in FORBIDDEN_COMMAND_TOKENS:
                    if bad in joined_low:
                        raise ValueError(f"Comando bloqueado pela política de segurança: {bad}")

                explanation = str(args.get("explanation") or "Executar comando no workspace")
                act_id = f"act_{uuid.uuid4().hex[:12]}"
                with self._db(thread_id) as conn:
                    conn.execute(
                        """
                        INSERT INTO studio_pending_actions(
                            action_id, thread_id, workspace_path, action_type, status,
                            explanation, command_argv_json, created_at_utc
                        ) VALUES (?, ?, ?, 'command', 'pending', ?, ?, ?)
                        """,
                        (
                            act_id,
                            thread_id,
                            str(workspace_root),
                            explanation,
                            json.dumps(argv, ensure_ascii=False),
                            to_utc_iso(),
                        ),
                    )
                return (
                    {"status": "pending_user_approval", "action_id": act_id, "argv": argv},
                    {"tool": fn_name, "label": f"⚡ Propôs comando `{' '.join(argv)}` (aguardando aprovação)", "ok": True},
                    act_id,
                )

            return (
                {"error": f"Ferramenta desconhecida: {fn_name}"},
                {"tool": fn_name, "label": f"⚠️ Ferramenta desconhecida `{fn_name}`", "ok": False},
                None,
            )
        except Exception as exc:
            err_s = sanitize_text(str(exc))
            return (
                {"error": err_s},
                {"tool": fn_name, "label": f"⚠️ Erro em `{fn_name}`: {err_s}", "ok": False},
                None,
            )

    def resolve_pending_action(self, action_id: str, approve: bool) -> dict[str, Any]:
        """Aplica ou rejeita um Diff ou Comando proposto após clique explícito do humano na interface."""
        with self.supervisor.storage.connect() as conn:
            row = conn.execute(
                "SELECT * FROM studio_pending_actions WHERE action_id = ?", (action_id,)
            ).fetchone()
            if not row:
                raise KeyError(f"Ação '{action_id}' não encontrada.")
            act = dict(row)

        if act["status"] != "pending":
            return act

        if not approve:
            with self.supervisor.storage.connect() as conn:
                conn.execute(
                    "UPDATE studio_pending_actions SET status = 'rejected', resolved_at_utc = ? WHERE action_id = ?",
                    (to_utc_iso(), action_id),
                )
            act["status"] = "rejected"
            return act

        ws_root = Path(act["workspace_path"]).resolve()
        if act["action_type"] == "file_edit":
            target = _resolve_inside_workspace(ws_root, act["target_path"])
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(act["new_content"], encoding="utf-8")
            out_msg = f"Arquivo {act['target_path']} atualizado com sucesso."
            new_status = "applied"
        elif act["action_type"] == "command":
            argv = json.loads(act["command_argv_json"] or "[]")
            env = self.settings.build_d_drive_env()
            try:
                proc = subprocess.run(
                    argv,
                    cwd=str(ws_root),
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=90,
                    env=env,
                    check=False,
                    **win_no_window_kwargs(),
                )
                combined = f"$ {' '.join(argv)} (exit={proc.returncode})\n{proc.stdout}\n{proc.stderr}".strip()
                out_msg = sanitize_text(combined)[:16000]
                new_status = "applied" if proc.returncode == 0 else "failed"
            except Exception as exc:
                out_msg = f"Erro ao executar comando: {sanitize_text(str(exc))}"
                new_status = "failed"
        else:
            raise ValueError(f"Tipo de ação inválido: {act['action_type']}")

        with self.supervisor.storage.connect() as conn:
            conn.execute(
                """
                UPDATE studio_pending_actions
                SET status = ?, execution_output = ?, resolved_at_utc = ?
                WHERE action_id = ?
                """,
                (new_status, out_msg, to_utc_iso(), action_id),
            )
        act["status"] = new_status
        act["execution_output"] = out_msg
        return act
