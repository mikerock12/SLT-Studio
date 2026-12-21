"""Central de Integrações do AI Hub Studio: Google Colab, GitHub, Google Drive, Cloudflare, Firebase e Agentes."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from aihub import ai_memory
from aihub.agents.registry import AgentRegistry, validate_workspace_path
from aihub.settings import AppSettings, sanitize_obj, sanitize_text, win_no_window_kwargs
from aihub.supervisor import HubSupervisor

_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def _run_quick(cmd: list[str], env: dict[str, str] | None = None, timeout: float = 10.0) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            check=False,
            **win_no_window_kwargs(),
        )
        return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()
    except Exception as exc:
        return 1, "", str(exc)


class IntegrationsManager:
    """Inspeciona e aciona fluxos oficiais OAuth/CLI sem armazenar credenciais do usuário."""

    def __init__(self, settings: AppSettings, supervisor: HubSupervisor) -> None:
        self.settings = settings
        self.supervisor = supervisor
        self.registry = AgentRegistry(settings)

    def get_status_all(self) -> dict[str, Any]:
        env = self.settings.build_d_drive_env()
        return sanitize_obj(
            {
                "colab": self._status_colab(),
                "github": self._status_github(env),
                "google_drive": self._status_gdrive(),
                "cloudflare": self._status_cloudflare(env),
                "firebase": self._status_firebase(env),
            }
        )

    def _status_colab(self) -> dict[str, Any]:
        budget = self.supervisor.get_budget_status()
        active = self.supervisor.storage.get_active_managed_sessions()
        connected = budget.get("observed_balance_ccu") is not None
        return {
            "name": "Google Colab (Google AI Pro)",
            "installed": self.settings.colab.cli_binary.exists(),
            "version": "0.8.1",
            "connected": connected,
            "balance_ccu": budget.get("observed_balance_ccu"),
            "rate_ccu_per_hour": budget.get("observed_rate_ccu_per_hour"),
            "active_session": active[0]["session_name"] if active else None,
            "auth_storage": "Windows Credential Manager (keyring oficial)",
        }

    def _status_github(self, env: dict[str, str]) -> dict[str, Any]:
        gh_bin = shutil.which("gh", path=env.get("PATH"))
        if not gh_bin:
            return {"name": "GitHub CLI", "installed": False, "connected": False, "account": ""}

        rc, out, err = _run_quick([gh_bin, "auth", "status"], env=env, timeout=8.0)
        combined = f"{out}\n{err}"
        connected = rc == 0 or "Logged in to github.com" in combined
        account = ""
        m = re.search(r"account\s+([A-Za-z0-9_\-]+)", combined)
        if m:
            account = m.group(1)
        return {
            "name": "GitHub",
            "installed": True,
            "connected": connected,
            "account": account,
            "auth_storage": "GitHub CLI Keyring Oficial",
        }

    def list_github_repos(self, limit: int = 20) -> list[dict[str, Any]]:
        env = self.settings.build_d_drive_env()
        gh_bin = shutil.which("gh", path=env.get("PATH"))
        if not gh_bin:
            return []
        rc, out, _ = _run_quick(
            [
                gh_bin,
                "repo",
                "list",
                "--limit",
                str(min(200, max(1, limit))),
                "--json",
                "nameWithOwner,description,isPrivate,updatedAt,url",
            ],
            env=env,
            timeout=15.0,
        )
        if rc != 0 or not out:
            return []
        try:
            return sanitize_obj(json.loads(out))
        except Exception:
            return []

    def clone_github_repo(self, repo_slug: str, target_parent: str = "") -> dict[str, Any]:
        slug = repo_slug.strip()
        if not _REPO_SLUG_RE.fullmatch(slug) or any(p.startswith("-") or p.endswith(".") for p in slug.split("/")):
            raise ValueError("Formato inválido. Use 'usuario/repositorio'.")

        # Clones só vão para a pasta de projetos configurada (nunca para um caminho vindo da tela).
        parent = self.settings.projects_root().resolve()
        if target_parent and Path(target_parent).resolve() != parent:
            raise ValueError("Os clones vão para a pasta de projetos configurada no Studio.")
        parent.mkdir(parents=True, exist_ok=True)

        repo_folder = slug.split("/", 1)[1]
        dest = parent / repo_folder
        if dest.resolve().parent != parent or dest.is_symlink():
            raise ValueError("Destino do clone inválido.")
        if dest.exists():
            rc, remote, _ = _run_quick(["git", "-C", str(dest), "remote", "get-url", "origin"])
            canonical = remote.strip().lower().removesuffix(".git")
            if rc or not (dest / ".git").exists() or canonical not in {
                f"https://github.com/{slug.lower()}", f"git@github.com:{slug.lower()}",
                f"ssh://git@github.com/{slug.lower()}",
            }:
                raise ValueError("Pasta já existente com outra origem. Selecione manualmente a pasta correta.")
            return {"ok": True, "already_exists": True, "workspace_path": str(dest)}

        env = self.settings.build_d_drive_env()
        gh_bin = shutil.which("gh", path=env.get("PATH"))
        if not gh_bin:
            raise RuntimeError("GitHub CLI (gh) não encontrado.")

        rc, out, err = _run_quick([gh_bin, "repo", "clone", slug, str(dest)], env=env, timeout=120.0)
        if rc != 0:
            raise RuntimeError(f"Falha ao clonar {slug}: {sanitize_text(err or out)}")
        return {"ok": True, "already_exists": False, "workspace_path": str(dest)}

    def _status_gdrive(self) -> dict[str, Any]:
        local_drive = self.settings.google_drive_root()
        exists = local_drive is not None
        top_folders: list[str] = []
        if exists:
            try:
                top_folders = [p.name for p in sorted(local_drive.iterdir()) if p.is_dir()][:12]
            except Exception:
                pass
        active = self.supervisor.storage.get_active_managed_sessions()
        return {
            "name": "Google Drive",
            "local_sync_available": exists,
            "local_path": str(local_drive) if exists else "",
            "sample_folders": top_folders,
            "can_mount_on_active_colab": bool(active),
            "active_session": active[0]["session_name"] if active else None,
            "policy_note": "Montagem remota em /content/drive só ocorre mediante clique explícito e consentimento OAuth.",
        }

    def _status_cloudflare(self, env: dict[str, str]) -> dict[str, Any]:
        wrangler_candidates = [
            self.settings.storage.npm_prefix_dir / "wrangler.cmd",
            Path(shutil.which("wrangler", path=env.get("PATH")) or ""),
        ]
        wrangler_bin = next((str(p) for p in wrangler_candidates if str(p) and p.exists()), "")
        if not wrangler_bin:
            return {"name": "Cloudflare (Wrangler)", "installed": False, "connected": False}

        # Verifica arquivo local de OAuth do Wrangler sem bloquear na rede
        appdata = Path(os.environ.get("APPDATA", ""))
        userprof = Path(os.environ.get("USERPROFILE", ""))
        cf_cfg_candidates = [
            appdata / "xdg.config" / ".wrangler" / "config" / "default.toml",
            userprof / ".wrangler" / "config" / "default.toml",
            userprof / ".config" / ".wrangler" / "config" / "default.toml",
        ]
        connected = any(p.exists() for p in cf_cfg_candidates)
        return {
            "name": "Cloudflare Pages & Workers",
            "installed": True,
            "version": "wrangler",
            "connected": connected,
            "summary": "Autenticado via Wrangler OAuth" if connected else "Pronto para vincular (clique em Vincular Cloudflare)",
            "policy_note": "Uso exclusivo para deploy de projetos web/Workers locais; proibido criar túneis públicos na VM do Colab.",
        }

    def _status_firebase(self, env: dict[str, str]) -> dict[str, Any]:
        fb_bin = shutil.which("firebase.cmd", path=env.get("PATH")) or shutil.which("firebase", path=env.get("PATH"))
        if not fb_bin:
            appdata = os.environ.get("APPDATA", "")
            cand = Path(appdata) / "npm" / "firebase.cmd"
            if cand.exists():
                fb_bin = str(cand)
        return {
            "name": "Firebase CLI",
            "installed": bool(fb_bin),
            "version": "instalado" if fb_bin else "",
        }

    def trigger_interactive_auth(self, provider: str) -> dict[str, Any]:
        """Abre janela visível do PowerShell 7 com o fluxo OAuth oficial do provedor selecionado."""
        if os.name != "nt":
            raise RuntimeError("Fluxo interativo de janela suportado apenas no host Windows.")

        p = provider.strip().lower()
        root = self.settings.root_dir
        env = self.settings.build_d_drive_env()

        if p == "colab":
            script = root / "scripts" / "verify-colab.ps1"
            subprocess.Popen(
                ["pwsh.exe", "-NoExit", "-ExecutionPolicy", "Bypass", "-File", str(script), "-OpenBrowser", "-InteractiveLogin"],
                env=env,
            )
            return {"ok": True, "message": "Janela de autenticação OAuth2 do Google Colab aberta."}

        if p == "github":
            subprocess.Popen(
                ["pwsh.exe", "-NoExit", "-Command", "Write-Host 'Autenticação Oficial GitHub CLI' -ForegroundColor Cyan; gh auth login --web"],
                env=env,
            )
            return {"ok": True, "message": "Janela de login OAuth do GitHub aberta."}

        if p == "cloudflare":
            wrangler_cmd = self.settings.storage.npm_prefix_dir / "wrangler.cmd"
            bin_str = f'"{wrangler_cmd}"' if wrangler_cmd.exists() else "wrangler"
            subprocess.Popen(
                ["pwsh.exe", "-NoExit", "-Command", f"Write-Host 'Autenticação Oficial Cloudflare Wrangler' -ForegroundColor Cyan; & {bin_str} login"],
                env=env,
            )
            return {"ok": True, "message": "Janela OAuth do Cloudflare Wrangler aberta no navegador."}

        if p == "gdrive_colab_mount":
            active = self.supervisor.storage.get_active_managed_sessions()
            if not active:
                raise RuntimeError("Conecte primeiro uma máquina do Google Colab antes de montar o Google Drive na VM.")
            sname = active[0]["session_name"]
            colab_bin = self.settings.colab.cli_binary
            sessions_cfg = self.settings.colab.sessions_config_path
            subprocess.Popen(
                [
                    "pwsh.exe",
                    "-NoExit",
                    "-Command",
                    f'Write-Host "Montando Google Drive em /content/drive na sessão {sname}..." -ForegroundColor Cyan; & "{colab_bin}" --config "{sessions_cfg}" drivemount -s {sname}',
                ],
                env=env,
            )
            return {"ok": True, "message": f"Fluxo oficial `colab drivemount` iniciado para '{sname}'."}

        if p == "gdrive_open_local":
            drive_dir = self.settings.google_drive_root()
            if not drive_dir:
                raise RuntimeError("Pasta local do Google Drive não encontrada. Configure google_drive_dir no settings.toml.")
            subprocess.Popen(["explorer.exe", str(drive_dir)])
            return {"ok": True, "message": "Pasta do Google Drive aberta no Windows Explorer."}

        raise ValueError(f"Provedor desconhecido: {provider}")

    def launch_external_agent_window(
        self,
        agent_key: str,
        workspace: str,
        allow_protected: bool = False,
    ) -> dict[str, Any]:
        """Abre o agente externo escolhido (OpenCode, Codex, Aider, Goose ou VS Code + Cline) em janela dedicada."""
        active = self.supervisor.storage.get_active_managed_sessions()
        model_id = active[0]["model_id"] if (active and active[0].get("model_id")) else "qwen3.5:9b"
        prof_name = active[0]["profile"] if active else self.settings.colab.default_profile
        prof = self.settings.profiles.get(prof_name)
        ctx_len = prof.context_length if prof else 16384
        max_out = prof.max_output_tokens if prof else 2048

        argv, env, safe_ws = self.registry.build_launch_command(
            agent_key.strip().lower(),
            workspace=Path(workspace),
            model_id=model_id,
            context_length=ctx_len,
            max_output_tokens=max_out,
            gateway_token=self.supervisor.gateway_token,
            allow_protected=allow_protected,
            memory_wrap=ai_memory.run_wrapper(self.settings, agent_key.strip().lower()),
        )

        if agent_key.strip().lower() == "cline":
            subprocess.Popen(argv, cwd=str(safe_ws), env=env)
            return {"ok": True, "message": f"VS Code + Cline aberto em {safe_ws}"}

        quoted_args = " ".join(f'"{a}"' for a in argv)
        subprocess.Popen(
            [
                "pwsh.exe",
                "-NoExit",
                "-WorkingDirectory",
                str(safe_ws),
                "-Command",
                f"Write-Host 'Smells Like Tech AI Hub -> {agent_key} ({model_id})' -ForegroundColor Cyan; & {quoted_args}",
            ],
            cwd=str(safe_ws),
            env=env,
        )
        return {"ok": True, "message": f"Janela dedicada do {agent_key} aberta em {safe_ws}."}
