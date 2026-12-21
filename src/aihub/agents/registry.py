"""Registro, detecção, geração de perfis isolados em D: e validação de workspace dos agentes."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import tomli_w

from aihub.settings import AgentEntry, AppSettings, backup_file_if_exists, sanitize_text, win_no_window_kwargs

FORBIDDEN_SYSTEM_ROOTS = (
    "c:\\windows",
    "c:\\program files",
    "c:\\program files (x86)",
    "c:\\programdata",
)


@dataclass
class AgentInspection:
    name: str
    display_name: str
    priority: str
    installed: bool
    binary_path: str
    version: str
    license: str
    profile_dir: str
    status: str  # 'ready' | 'missing' | 'blocked_prerequisite'
    notes: str


def validate_workspace_path(
    workspace: Path,
    *,
    settings: AppSettings,
    allow_protected: bool = False,
) -> Path:
    """Valida path traversal, diretórios críticos do sistema e repositórios protegidos."""
    raw_str = str(workspace).strip()
    if not raw_str or "\x00" in raw_str:
        raise ValueError("Caminho de workspace inválido.")

    resolved = workspace.expanduser().resolve()
    if not resolved.exists() or not resolved.is_dir():
        raise ValueError(f"Workspace inexistente ou não é um diretório: {resolved}")

    # Bloqueia raiz inteira de unidade (ex.: C:\ ou D:\)
    if resolved.parent == resolved:
        raise ValueError(f"Proibido executar agente diretamente na raiz do disco ({resolved}).")

    low = str(resolved).lower()
    for sys_root in FORBIDDEN_SYSTEM_ROOTS:
        if low == sys_root or low.startswith(sys_root + "\\"):
            raise ValueError(f"Proibido executar agente em diretório de sistema: {resolved}")

    # Protege credenciais internas e state do próprio Hub
    state_resolved = settings.storage.state_dir.resolve()
    if resolved == state_resolved or state_resolved in resolved.parents:
        raise ValueError("Proibido usar o diretório interno `state/` do AI Hub como workspace de agente.")

    if not allow_protected:
        parts_lower = {p.lower() for p in resolved.parts}
        for protected in settings.protected_repositories:
            prot_low = protected.lower()
            if prot_low in parts_lower or resolved.name.lower() == prot_low:
                raise ValueError(
                    f"Workspace '{resolved.name}' está na lista de repositórios protegidos. "
                    "Valide primeiro na fixture de testes e passe confirmação explícita (--allow-protected-workspace)."
                )

    return resolved


class AgentRegistry:
    """Descobre binários, gera perfis isolados em D:\\SLT-Studio\\state\\agents e monta comandos seguros."""

    def __init__(self, settings: AppSettings) -> None:
        self.settings = settings

    def _resolve_binary(self, entry: AgentEntry) -> str:
        env = self.settings.build_d_drive_env()
        for candidate in entry.binary_candidates:
            candidate = os.path.expandvars(candidate)
            if "%" in candidate:
                continue  # variável de ambiente ausente neste sistema
            cand_path = Path(candidate)
            if cand_path.is_absolute() and cand_path.exists():
                return str(cand_path)
            found = shutil.which(candidate, path=env.get("PATH"))
            if found:
                return found
        return ""

    def _get_version(self, agent_key: str, binary_path: str) -> str:
        if not binary_path:
            return ""
        env = self.settings.build_d_drive_env()
        try:
            if agent_key == "cline":
                ext_dir = self.settings.storage.tools_dir / "vscode-extensions"
                args = [binary_path, "--list-extensions", "--show-versions"]
                if ext_dir.exists():
                    args.extend(["--extensions-dir", str(ext_dir)])
                proc = subprocess.run(
                    args, capture_output=True, text=True, timeout=10, env=env, check=False, **win_no_window_kwargs()
                )
                for line in (proc.stdout or "").splitlines():
                    if "claude-dev" in line.lower() or "cline" in line.lower():
                        return line.strip()
                return ""
            proc = subprocess.run(
                [binary_path, "--version"],
                capture_output=True,
                text=True,
                timeout=8,
                env=env,
                check=False,
                **win_no_window_kwargs(),
            )
            lines = (proc.stdout or proc.stderr or "").strip().splitlines()
            return sanitize_text(lines[0]) if lines else ""
        except Exception as exc:
            return f"erro: {sanitize_text(str(exc))}"

    def inspect_all(self) -> list[AgentInspection]:
        results: list[AgentInspection] = []
        for key, entry in self.settings.agents.items():
            binary = self._resolve_binary(entry)
            if key == "openhands":
                docker_bin = shutil.which("docker")
                if not binary and not docker_bin:
                    results.append(
                        AgentInspection(
                            name=key,
                            display_name=entry.display_name,
                            priority=entry.priority,
                            installed=False,
                            binary_path="",
                            version="",
                            license=entry.license,
                            profile_dir=str(entry.profile_dir),
                            status="blocked_prerequisite",
                            notes="Bloqueado: exige WSL2/Docker ativos (ausentes no host Windows 10 atual).",
                        )
                    )
                    continue

            ver = self._get_version(key, binary) if binary else ""
            if key == "cline":
                is_inst = bool(binary and ver)
                status = "ready" if is_inst else "missing"
                note = entry.notes if is_inst else "VS Code presente; extensão Cline (saoudrizwan.claude-dev) ainda não instalada em D:."
            else:
                is_inst = bool(binary)
                status = "ready" if is_inst else "missing"
                note = entry.notes

            results.append(
                AgentInspection(
                    name=key,
                    display_name=entry.display_name,
                    priority=entry.priority,
                    installed=is_inst,
                    binary_path=sanitize_text(binary),
                    version=ver,
                    license=entry.license,
                    profile_dir=str(entry.profile_dir),
                    status=status,
                    notes=note,
                )
            )
        return results

    def write_isolated_profile(
        self,
        agent_key: str,
        *,
        model_id: str,
        context_length: int,
        max_output_tokens: int,
        gateway_token: str,
    ) -> Path:
        """Gera configuração isolada do agente em D:\\SLT-Studio\\state\\agents\\<agent>."""
        if agent_key not in self.settings.agents:
            raise KeyError(f"Agente desconhecido: {agent_key}")
        if ":cloud" in model_id.lower():
            raise ValueError("Proibido configurar agente com tag ':cloud'.")

        entry = self.settings.agents[agent_key]
        prof_dir = entry.profile_dir
        prof_dir.mkdir(parents=True, exist_ok=True)
        gw_url = f"http://127.0.0.1:{self.settings.hub.gateway_port}/v1"

        if agent_key == "opencode":
            cfg_dir = prof_dir / "opencode"
            cfg_dir.mkdir(parents=True, exist_ok=True)
            cfg_file = cfg_dir / "opencode.json"
            backup_file_if_exists(cfg_file)
            doc = {
                "$schema": "https://opencode.ai/config.json",
                "model": f"slt_aihub/{model_id}",
                "provider": {
                    "slt_aihub": {
                        "npm": "@ai-sdk/openai-compatible",
                        "name": "Smells Like Tech AI Hub (Loopback Guard)",
                        "options": {
                            "baseURL": gw_url,
                            "apiKey": "{env:AIHUB_GATEWAY_TOKEN}",
                        },
                        "models": {
                            model_id: {
                                "name": model_id,
                                "limit": {
                                    "context": context_length,
                                    "output": max_output_tokens,
                                },
                            }
                        },
                    }
                },
                "permission": {
                    "bash": "ask",
                    "edit": "ask",
                },
            }
            cfg_file.write_text(json.dumps(doc, indent=2, ensure_ascii=False), encoding="utf-8")
            return cfg_file

        if agent_key == "codex":
            cfg_file = prof_dir / "config.toml"
            backup_file_if_exists(cfg_file)
            doc_toml: dict[str, Any] = {
                "model": model_id,
                "model_provider": "slt_aihub",
                "approval_policy": "on-request",
                "sandbox_mode": "workspace-write",
                "model_providers": {
                    "slt_aihub": {
                        "name": "Smells Like Tech AI Hub Loopback",
                        "base_url": gw_url,
                        "env_key": "AIHUB_GATEWAY_TOKEN",
                        "wire_api": "responses",
                    }
                },
            }
            with cfg_file.open("wb") as f:
                tomli_w.dump(doc_toml, f)
            return cfg_file

        if agent_key == "aider":
            cfg_file = prof_dir / ".aider.conf.yml"
            backup_file_if_exists(cfg_file)
            lines = [
                f"openai-api-base: {gw_url}",
                f"model: openai/{model_id}",
                "auto-commits: false",
                "dirty-commits: false",
                "git: true",
                "stream: false",
                "check-update: false",
                "analytics: false",
            ]
            cfg_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
            return cfg_file

        if agent_key == "goose":
            cfg_dir = prof_dir / "goose"
            cfg_dir.mkdir(parents=True, exist_ok=True)
            cfg_file = cfg_dir / "config.yaml"
            backup_file_if_exists(cfg_file)
            lines = [
                "GOOSE_PROVIDER: openai",
                f"GOOSE_MODEL: {model_id}",
                f"OPENAI_HOST: http://127.0.0.1:{self.settings.hub.gateway_port}",
                "OPENAI_BASE_PATH: v1/chat/completions",
                "GOOSE_MODE: approve",
            ]
            cfg_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
            return cfg_file

        if agent_key == "cline":
            cfg_file = prof_dir / "cline-settings.instructions.json"
            doc = {
                "apiProvider": "openai",
                "openAiBaseUrl": gw_url,
                "openAiModelId": model_id,
                "contextWindow": context_length,
                "maxTokens": max_output_tokens,
                "autoApprove": False,
                "note": "Use AIHUB_GATEWAY_TOKEN local como OpenAI API Key nas configurações de workspace do Cline.",
            }
            cfg_file.write_text(json.dumps(doc, indent=2, ensure_ascii=False), encoding="utf-8")
            return cfg_file

        cfg_file = prof_dir / "profile.json"
        cfg_file.write_text(
            json.dumps({"base_url": gw_url, "model": model_id, "restricted": True}, indent=2),
            encoding="utf-8",
        )
        return cfg_file

    def build_launch_command(
        self,
        agent_key: str,
        *,
        workspace: Path,
        model_id: str,
        context_length: int,
        max_output_tokens: int,
        gateway_token: str,
        allow_protected: bool = False,
        extra_args: list[str] | None = None,
        memory_wrap: list[str] | None = None,
    ) -> tuple[list[str], dict[str, str], Path]:
        """Prepara argv + env sanitizado para iniciar agente restrito ao workspace escolhido."""
        for forbidden_flag in ("--dangerously-bypass-approvals-and-sandbox", "--yes-always", "--yolo"):
            if extra_args and forbidden_flag in extra_args:
                raise ValueError(f"Flag insegura proibida pelo contrato AGENTS.md: {forbidden_flag}")

        safe_ws = validate_workspace_path(
            workspace, settings=self.settings, allow_protected=allow_protected
        )
        entry = self.settings.agents[agent_key]
        binary = self._resolve_binary(entry)
        if not binary:
            raise FileNotFoundError(
                f"Binário do agente '{agent_key}' não encontrado. Execute `scripts/install-agents.ps1` ou `aihub agents list`."
            )

        if entry.protocol == "own_login":
            # Programa oficial do fornecedor, sem modificação e sem o token do gateway:
            # a pessoa entra com a própria conta ou chave dentro dele.
            env = self.settings.build_d_drive_env()
            for var in ("AIHUB_GATEWAY_TOKEN", "OPENAI_API_KEY", "OPENAI_API_BASE", "OPENAI_HOST",
                        "GOOGLE_APPLICATION_CREDENTIALS", "COLAB_RUNTIME_PROXY_TOKEN"):
                env.pop(var, None)
            # Com o ai-memory ligado, `ai-memory run <agente>` abre o mesmo programa oficial
            # e leva a memória compartilhada entre agentes e projetos.
            if memory_wrap:
                env["AI_MEMORY_RUN_AUTOWIRE"] = "false"
            argv = [*(memory_wrap or [binary]), *(extra_args or [])]
            return argv, env, safe_ws

        cfg_path = self.write_isolated_profile(
            agent_key,
            model_id=model_id,
            context_length=context_length,
            max_output_tokens=max_output_tokens,
            gateway_token=gateway_token,
        )

        # Ambiente isolado em D: SEM credenciais do Google/Colab, apenas token loopback do gateway
        env = self.settings.build_d_drive_env()
        for sensitive_var in ("GOOGLE_APPLICATION_CREDENTIALS", "COLAB_RUNTIME_PROXY_TOKEN"):
            env.pop(sensitive_var, None)
        env["AIHUB_GATEWAY_TOKEN"] = gateway_token

        gw_url = f"http://127.0.0.1:{self.settings.hub.gateway_port}/v1"

        if agent_key == "opencode":
            env["XDG_CONFIG_HOME"] = str(entry.profile_dir)
            env["XDG_DATA_HOME"] = str(entry.profile_dir / "data")
            env["OPENCODE_CONFIG"] = str(cfg_path)
            argv = [binary, *(extra_args or [])]
        elif agent_key == "codex":
            env["CODEX_HOME"] = str(entry.profile_dir)
            argv = [binary, "-C", str(safe_ws), *(extra_args or [])]
        elif agent_key == "aider":
            env["OPENAI_API_KEY"] = gateway_token
            env["OPENAI_API_BASE"] = gw_url
            env["AIDER_CACHE_DIR"] = str(entry.profile_dir / "cache")
            argv = [
                binary,
                "-c",
                str(cfg_path),
                "--input-history-file",
                str(entry.profile_dir / ".aider.input.history"),
                "--chat-history-file",
                str(entry.profile_dir / ".aider.chat.history.md"),
                *(extra_args or []),
            ]
        elif agent_key == "goose":
            env["XDG_CONFIG_HOME"] = str(entry.profile_dir)
            env["OPENAI_API_KEY"] = gateway_token
            env["OPENAI_HOST"] = f"http://127.0.0.1:{self.settings.hub.gateway_port}"
            env["GOOSE_PROVIDER"] = "openai"
            env["GOOSE_MODEL"] = model_id
            argv = [binary, "session", *(extra_args or [])]
        elif agent_key == "cline":
            ext_dir = self.settings.storage.tools_dir / "vscode-extensions"
            argv = [binary, "--extensions-dir", str(ext_dir), str(safe_ws), *(extra_args or [])]
        else:
            raise RuntimeError(f"Launch direto não habilitado para '{agent_key}' neste host.")

        if memory_wrap and agent_key in ("codex", "opencode"):
            # Preserve o perfil isolado e o executável resolvido pelo Studio.
            env["AI_MEMORY_RUN_AUTOWIRE"] = "false"
            argv = [*memory_wrap[:-1], "--executable", binary, memory_wrap[-1], *argv[1:]]
        return argv, env, safe_ws
