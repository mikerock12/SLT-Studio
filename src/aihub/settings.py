"""Configuração central, diretrizes de armazenamento em D: e sanitização de segredos."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tomllib
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path, PureWindowsPath
from typing import Any

import tomli_w
import yaml
from pydantic import BaseModel, Field, field_validator

DEFAULT_PROJECT_ROOT = Path("D:/SLT-Studio")
LEGACY_TEMPLATE_ROOT = PureWindowsPath("D:/SmellsLikeTech-AIHub")
ALLOWED_COLAB_GPUS = ("T4", "L4", "G4", "A100", "H100")


def win_no_window_kwargs() -> dict[str, Any]:
    """Impede abertura de janelas pretas de console (conhost.exe) em subprocessos no Windows."""
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}

_SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"(?i)(authorization\s*:\s*bearer\s+)[A-Za-z0-9._\-~+/]+=*"), r"\1[REDACTED_TOKEN]"),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-~+/]{16,}=*"), r"\1[REDACTED_TOKEN]"),
    (re.compile(r"(?i)(colab-runtime-proxy-token=)[^&\s\"']+"), r"\1[REDACTED_PROXY_TOKEN]"),
    (re.compile(r"(?i)(access_token=)[^&\s\"']+"), r"\1[REDACTED_ACCESS_TOKEN]"),
    (re.compile(r"(?i)(api[_-]?key|token|secret|password)(\s*[=:]\s*)[\"']?[A-Za-z0-9._\-~+/]{12,}[\"']?"), r"\1\2[REDACTED]"),
    (re.compile(r"ya29\.[A-Za-z0-9._\-]+"), "[REDACTED_GOOGLE_OAUTH_TOKEN]"),
    (re.compile(r"1//[A-Za-z0-9._\-]+"), "[REDACTED_REFRESH_TOKEN]"),
    (re.compile(r"sk-[A-Za-z0-9_\-]{16,}"), "[REDACTED_API_KEY]"),
    (re.compile(r"hf_[A-Za-z0-9]{20,}"), "[REDACTED_HF_TOKEN]"),
    (re.compile(r"\b([A-Za-z0-9._%+-])[A-Za-z0-9._%+-]*@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b"), r"\1***@***"),
    (re.compile(r"(?i)[C-Z]:\\Users\\[^\\\s\"']+"), r"%USERPROFILE%"),
    (re.compile(r"(?i)[C-Z]:/Users/[^/\s\"']+"), r"%USERPROFILE%"),
]


def sanitize_text(text: str | None) -> str:
    """Remove tokens, e-mails completos e caminhos pessoais de logs/relatórios."""
    if not text:
        return ""
    cleaned = str(text)
    for pattern, repl in _SECRET_PATTERNS:
        cleaned = pattern.sub(repl, cleaned)
    return cleaned


def sanitize_obj(obj: Any) -> Any:
    """Sanitiza recursivamente estruturas dict/list para exportação JSON/relatórios."""
    if isinstance(obj, str):
        return sanitize_text(obj)
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            key_lower = str(k).lower()
            if any(s in key_lower for s in ("password", "secret", "oauth_token", "refresh_token", "proxy_token")):
                out[k] = "[REDACTED]"
            else:
                out[k] = sanitize_obj(v)
        return out
    if isinstance(obj, list):
        return [sanitize_obj(item) for item in obj]
    return obj


class BudgetPolicy(BaseModel):
    nominal_monthly_ccu: Decimal = Decimal("200.0")
    monthly_cap_ccu: Decimal = Decimal("180.0")
    reserve_ccu: Decimal = Decimal("20.0")
    session_cap_ccu: Decimal = Decimal("12.0")
    first_smoke_cap_ccu: Decimal = Decimal("2.0")
    session_max_minutes: int = 120
    idle_stop_minutes: int = 10
    poll_active_seconds: int = 60
    max_managed_sessions: int = 1
    warn_remaining_ccu: list[Decimal] = Field(
        default_factory=lambda: [Decimal("100.0"), Decimal("50.0"), Decimal("25.0")]
    )
    auto_stop: bool = True
    allow_paid_topup: bool = False
    allow_cloud_billing: bool = False
    allow_free_tier_fallback: bool = False
    unknown_rate_requires_approval: bool = True
    shutdown_margin_minutes: Decimal = Decimal("2.0")
    min_shutdown_margin_ccu: Decimal = Decimal("0.25")
    max_consecutive_monitor_failures: int = 2
    conservative_fallback_rate_ccu_per_hour: Decimal = Decimal("2.5")

    @field_validator("allow_paid_topup", "allow_cloud_billing")
    @classmethod
    def forbid_automatic_spending(cls, value: bool) -> bool:
        if value:
            raise ValueError(
                "Compra automática de créditos ou ativação de faturamento cloud é proibida pelo contrato AGENTS.md."
            )
        return value

    @field_validator("reserve_ccu")
    @classmethod
    def reserve_must_be_positive(cls, value: Decimal) -> Decimal:
        if value < Decimal("0"):
            raise ValueError("reserve_ccu não pode ser negativa.")
        return value


class HubSection(BaseModel):
    project_root: Path = DEFAULT_PROJECT_ROOT
    bind_host: str = "127.0.0.1"
    dashboard_port: int = 8765
    gateway_port: int = 11435
    timezone_display: str = "America/Sao_Paulo"
    prefer_remote_colab: bool = True
    enable_local_backend: bool = False
    store_prompts: bool = False
    log_retention_days: int = 90
    max_concurrency: int = 1
    request_timeout_seconds: int = 480

    @field_validator("bind_host")
    @classmethod
    def enforce_loopback_only(cls, value: str) -> str:
        if value != "127.0.0.1":
            raise ValueError(
                f"Exposição de rede proibida: bind_host deve ser estritamente '127.0.0.1' (recebido: {value!r})."
            )
        return value


class StorageSection(BaseModel):
    # Pastas pessoais configuráveis em config/settings.toml (vazias = padrão automático).
    projects_dir: str = ""
    google_drive_dir: str = ""
    state_dir: Path = Path("D:/SLT-Studio/state")
    sqlite_path: Path = Path("D:/SLT-Studio/state/db/aihub.sqlite3")
    logs_dir: Path = Path("D:/SLT-Studio/state/logs")
    leases_dir: Path = Path("D:/SLT-Studio/state/leases")
    tmp_dir: Path = Path("D:/SLT-Studio/state/tmp")
    tools_dir: Path = Path("D:/SLT-Studio/tools")
    cache_dir: Path = Path("D:/SLT-Studio/cache")
    models_dir: Path = Path("D:/SLT-Studio/models/ollama")
    huggingface_cache_dir: Path = Path("D:/SLT-Studio/cache/huggingface")
    uv_cache_dir: Path = Path("D:/SLT-Studio/cache/uv")
    uv_tool_dir: Path = Path("D:/SLT-Studio/tools/uv-tools")
    uv_bin_dir: Path = Path("D:/SLT-Studio/tools/bin")
    pip_cache_dir: Path = Path("D:/SLT-Studio/cache/pip")
    npm_cache_dir: Path = Path("D:/SLT-Studio/cache/npm")
    npm_prefix_dir: Path = Path("D:/SLT-Studio/tools/npm-global")
    agents_state_dir: Path = Path("D:/SLT-Studio/state/agents")


class ColabSection(BaseModel):
    cli_binary: Path = Path("D:/SLT-Studio/tools/bin/colab.exe")
    sessions_config_path: Path = Path("D:/SLT-Studio/state/colab/sessions.json")
    ssh_identity_path: Path = Path("D:/SLT-Studio/state/ssh/id_ed25519")
    auth_provider: str = "oauth2"
    session_prefix: str = "slt-aihub"
    allowed_gpus: list[str] = Field(default_factory=lambda: list(ALLOWED_COLAB_GPUS))
    default_profile: str = "equilibrado"
    # Minutos insistindo quando o Colab está sem vaga para a GPU. 0 = uma tentativa só.
    gpu_wait_minutes: int = Field(default=30, ge=0, le=240)
    preferred_transport: str = "auto"
    tunnel_local_port: int = 11436
    remote_ollama_port: int = 11434

    @field_validator("allowed_gpus")
    @classmethod
    def validate_allowed_gpus(cls, gpus: list[str]) -> list[str]:
        normalized = [g.upper().strip() for g in gpus]
        for g in normalized:
            if g not in ALLOWED_COLAB_GPUS:
                raise ValueError(
                    f"GPU {g!r} não reconhecida pelo google-colab-cli (permitidas: {ALLOWED_COLAB_GPUS}). "
                    "Valores desconhecidos causam fallback silencioso para A100 no CLI."
                )
        return normalized


class LocalSection(BaseModel):
    ollama_base_url: str = "http://127.0.0.1:11434"
    allow_large_downloads: bool = False
    max_local_download_gb: float = 2.0


class ProfileSpec(BaseModel):
    description: str = ""
    preferred_gpus: list[str] = Field(default_factory=lambda: ["T4"])
    preferred_models: list[str] = Field(default_factory=lambda: ["qwen3.5:9b"])
    context_length: int = 8192
    max_output_tokens: int = 2048


class ModelEntry(BaseModel):
    id: str
    family: str
    official_source: str
    tag: str
    revision_digest: str = "verify-on-pull"
    license: str
    download_size_gb: float
    quantization: str
    announced_max_context: int
    initial_safe_context: int
    min_free_vram_gib: float
    recommended_vram_gib: float
    supports_tools: bool = True
    # Lê imagens, conforme "Input: Text, Image" na página oficial da tag usada.
    vision: bool = False
    supports_responses_api_via_gateway: bool = True
    chat_template_parser: str = "default"
    compatible_engines: list[str] = Field(default_factory=lambda: ["ollama"])
    compatible_gpus: list[str] = Field(default_factory=lambda: ["T4"])
    tier_band: str = ""
    profiles: list[str] = Field(default_factory=list)
    tested_state: str = "untested"
    benchmarks: dict[str, Any] = Field(default_factory=dict)
    # uncensored: oculto e bloqueado até a pessoa confirmar a maioridade nos Ajustes.
    adult: bool = False
    display_name: str = ""
    note: str = ""

    @field_validator("id", "tag")
    @classmethod
    def forbid_cloud_tag(cls, value: str) -> str:
        if ":cloud" in value.lower() or value.lower().endswith("-cloud"):
            raise ValueError(f"Tags ':cloud' são proibidas pela política do AI Hub: {value!r}")
        return value


class AgentEntry(BaseModel):
    priority: str
    display_name: str
    license: str
    official_url: str
    install_method: str
    package_name: str
    binary_candidates: list[str]
    protocol: str
    profile_dir: Path
    preserve_global_config: bool = True
    forbid_dangerous_bypass: bool = True
    notes: str = ""


class AppSettings(BaseModel):
    root_dir: Path = DEFAULT_PROJECT_ROOT
    hub: HubSection = Field(default_factory=HubSection)
    storage: StorageSection = Field(default_factory=StorageSection)
    colab: ColabSection = Field(default_factory=ColabSection)
    local: LocalSection = Field(default_factory=LocalSection)
    profiles: dict[str, ProfileSpec] = Field(default_factory=dict)
    budget: BudgetPolicy = Field(default_factory=BudgetPolicy)
    models: list[ModelEntry] = Field(default_factory=list)
    agents: dict[str, AgentEntry] = Field(default_factory=dict)
    protected_repositories: list[str] = Field(default_factory=list)

    def ensure_directories(self) -> None:
        """Garante que toda a hierarquia de armazenamento exista no disco configurado."""
        dirs = [
            self.storage.state_dir,
            self.storage.sqlite_path.parent,
            self.storage.logs_dir,
            self.storage.leases_dir,
            self.storage.tmp_dir,
            self.storage.tools_dir,
            self.storage.cache_dir,
            self.storage.models_dir,
            self.storage.huggingface_cache_dir,
            self.storage.uv_cache_dir,
            self.storage.uv_tool_dir,
            self.storage.uv_bin_dir,
            self.storage.pip_cache_dir,
            self.storage.npm_cache_dir,
            self.storage.npm_prefix_dir,
            self.storage.agents_state_dir,
            self.colab.sessions_config_path.parent,
            self.colab.ssh_identity_path.parent,
        ]
        for d in dirs:
            d.mkdir(parents=True, exist_ok=True)
        for agent in self.agents.values():
            agent.profile_dir.mkdir(parents=True, exist_ok=True)

    def build_d_drive_env(self, base_env: dict[str, str] | None = None) -> dict[str, str]:
        """Retorna mapa de variáveis de ambiente direcionando caches, modelos e temporários para D:."""
        env = dict(base_env if base_env is not None else os.environ)
        env["AIHUB_ROOT"] = str(self.root_dir)
        env["TEMP"] = str(self.storage.tmp_dir)
        env["TMP"] = str(self.storage.tmp_dir)
        env["OLLAMA_MODELS"] = str(self.storage.models_dir)
        env["HF_HOME"] = str(self.storage.huggingface_cache_dir)
        env["HUGGINGFACE_HUB_CACHE"] = str(self.storage.huggingface_cache_dir / "hub")
        env["UV_CACHE_DIR"] = str(self.storage.uv_cache_dir)
        env["UV_TOOL_DIR"] = str(self.storage.uv_tool_dir)
        env["UV_TOOL_BIN_DIR"] = str(self.storage.uv_bin_dir)
        env["UV_PYTHON_INSTALL_DIR"] = str(self.storage.tools_dir / "python")
        env["PIP_CACHE_DIR"] = str(self.storage.pip_cache_dir)
        env["NPM_CONFIG_CACHE"] = str(self.storage.npm_cache_dir)
        env["NPM_CONFIG_PREFIX"] = str(self.storage.npm_prefix_dir)

        path_entries = [
            str(self.storage.uv_bin_dir),
            str(self.storage.npm_prefix_dir),
            str(self.root_dir / ".venv" / "Scripts"),
        ]
        existing_path = env.get("PATH", "")
        env["PATH"] = os.pathsep.join(path_entries + ([existing_path] if existing_path else []))
        return env

    def projects_root(self) -> Path:
        """Pasta configurada para projetos e clones, com padrão em ~/Projetos."""
        if self.storage.projects_dir:
            return Path(os.path.expandvars(self.storage.projects_dir))
        return Path.home() / "Projetos"

    def google_drive_root(self) -> Path | None:
        """Pasta local do Google Drive para computador, se existir."""
        candidates = [self.storage.google_drive_dir] if self.storage.google_drive_dir else [
            str(Path.home() / "Google Drive"), str(Path.home() / "Meu Drive")]
        for c in candidates:
            p = Path(os.path.expandvars(c))
            if p.is_dir():
                return p
        return None

    def get_model(self, model_id: str) -> ModelEntry | None:
        for m in self.models:
            if m.id == model_id:
                return m
        return None


def backup_file_if_exists(path: Path) -> Path | None:
    """Cria backup com timestamp antes de sobrescrever arquivo de configuração existente."""
    if not path.exists():
        return None
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = path.with_suffix(f"{path.suffix}.bak.{ts}")
    shutil.copy2(path, backup)
    return backup


def load_settings(root_dir: Path | None = None, init_local_configs: bool = False) -> AppSettings:
    """Carrega settings, budget, models e agents a partir de root_dir/config."""
    env_root = os.environ.get("AIHUB_ROOT")
    resolved_root = Path(root_dir) if root_dir else (Path(env_root) if env_root else DEFAULT_PROJECT_ROOT)
    if not resolved_root.exists():
        resolved_root = Path(__file__).resolve().parents[2]

    config_dir = resolved_root / "config"
    settings_path = config_dir / "settings.toml"
    settings_example = config_dir / "settings.example.toml"
    budget_path = config_dir / "budget.toml"
    budget_example = config_dir / "budget.example.toml"

    if init_local_configs:
        if not settings_path.exists() and settings_example.exists():
            shutil.copy2(settings_example, settings_path)
        if not budget_path.exists() and budget_example.exists():
            shutil.copy2(budget_example, budget_path)

    raw_settings: dict[str, Any] = {}
    active_settings_file = settings_path if settings_path.exists() else settings_example
    if active_settings_file.exists():
        with active_settings_file.open("rb") as f:
            raw_settings = tomllib.load(f)

    # O instalador preserva settings.toml. As versões 1.3 usavam outro nome
    # no modelo. Só adapte os valores padrão de cada campo, inclusive quando
    # o arquivo antigo omite um deles. Não reescreva as escolhas do usuário.
    for section, schema in (("hub", HubSection), ("storage", StorageSection), ("colab", ColabSection)):
        values = raw_settings.setdefault(section, {})
        for key, field in schema.model_fields.items():
            default = field.default
            if not isinstance(default, Path) or not default.is_relative_to(DEFAULT_PROJECT_ROOT):
                continue
            suffix = default.relative_to(DEFAULT_PROJECT_ROOT)
            configured = values.get(key, default)
            if isinstance(configured, (str, Path)) and PureWindowsPath(configured) in (
                PureWindowsPath(default), LEGACY_TEMPLATE_ROOT / suffix
            ):
                values[key] = resolved_root / suffix

    # Os perfis do catálogo de agentes são relativos ao modelo atual.
    def rebase(value):
        if isinstance(value, str) and (value == DEFAULT_PROJECT_ROOT.as_posix()
                                      or value.startswith(DEFAULT_PROJECT_ROOT.as_posix() + "/")):
            return resolved_root.as_posix() + value[len(DEFAULT_PROJECT_ROOT.as_posix()):]
        if isinstance(value, dict):
            return {k: rebase(v) for k, v in value.items()}
        if isinstance(value, list):
            return [rebase(v) for v in value]
        return value

    raw_budget: dict[str, Any] = {}
    active_budget_file = budget_path if budget_path.exists() else budget_example
    if active_budget_file.exists():
        with active_budget_file.open("rb") as f:
            raw_budget = tomllib.load(f)

    models_list: list[ModelEntry] = []
    models_file = config_dir / "models.yaml"
    if models_file.exists():
        with models_file.open("r", encoding="utf-8") as f:
            models_doc = yaml.safe_load(f) or {}
        models_list = [ModelEntry(**m) for m in models_doc.get("models", [])]

    agents_map: dict[str, AgentEntry] = {}
    protected_repos: list[str] = []
    agents_file = config_dir / "agents.yaml"
    if agents_file.exists():
        with agents_file.open("r", encoding="utf-8") as f:
            agents_doc = rebase(yaml.safe_load(f) or {})
        protected_repos = list(
            (agents_doc.get("security_defaults") or {}).get("protected_repositories") or []
        )
        for agent_key, agent_spec in (agents_doc.get("agents") or {}).items():
            agents_map[agent_key] = AgentEntry(**agent_spec)

    profiles_raw = raw_settings.get("profiles") or {}
    profiles = {k: ProfileSpec(**v) for k, v in profiles_raw.items()}

    budget_section = raw_budget.get("budget", raw_budget)
    budget = BudgetPolicy(**{k: (Decimal(str(v)) if isinstance(v, float) else (
        [Decimal(str(x)) for x in v] if k == "warn_remaining_ccu" and isinstance(v, list) else v
    )) for k, v in budget_section.items()})

    return AppSettings(
        root_dir=resolved_root,
        hub=HubSection(**(raw_settings.get("hub") or {})),
        storage=StorageSection(**(raw_settings.get("storage") or {})),
        colab=ColabSection(**(raw_settings.get("colab") or {})),
        local=LocalSection(**(raw_settings.get("local") or {})),
        profiles=profiles,
        budget=budget,
        models=models_list,
        agents=agents_map,
        protected_repositories=protected_repos,
    )


def save_budget_policy(root_dir: Path, policy: BudgetPolicy) -> Path:
    """Salva config/budget.toml com backup prévio caso já exista."""
    config_dir = root_dir / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    budget_path = config_dir / "budget.toml"
    backup_file_if_exists(budget_path)
    payload: dict[str, Any] = {"budget": {}}
    for k, v in policy.model_dump().items():
        if isinstance(v, Decimal):
            payload["budget"][k] = float(v)
        elif isinstance(v, list):
            payload["budget"][k] = [float(x) if isinstance(x, Decimal) else x for x in v]
        else:
            payload["budget"][k] = v
    with budget_path.open("wb") as f:
        tomli_w.dump(payload, f)
    return budget_path
