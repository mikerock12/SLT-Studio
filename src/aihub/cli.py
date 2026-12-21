"""CLI principal `aihub` em português (Typer + Rich)."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from decimal import Decimal
from pathlib import Path
from typing import Optional

import typer
import uvicorn
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from aihub.agents.registry import AgentRegistry
from aihub.api import create_dashboard_app, create_gateway_app
from aihub.settings import AppSettings, load_settings, sanitize_obj, sanitize_text
from aihub.supervisor import HubSupervisor
from aihub.telemetry import collect_host_inventory

app = typer.Typer(
    name="aihub",
    help="Smells Like Tech AI Hub — Supervisão de CCUs do Google Colab e Central Local de Agentes (Disco D:).",
    no_args_is_help=True,
)
models_app = typer.Typer(help="Catálogo e compatibilidade de modelos de pesos abertos.")
agents_app = typer.Typer(help="Inspeção e perfis isolados dos agentes de desenvolvimento.")
session_app = typer.Typer(help="Planejamento, início, status e encerramento de sessões Colab.")
history_app = typer.Typer(help="Retenção e limpeza do histórico local SQLite.")

app.add_typer(models_app, name="models")
app.add_typer(agents_app, name="agents")
app.add_typer(session_app, name="session")
app.add_typer(history_app, name="history")

console = Console()

PROFILE_ALIASES = {
    "economico": "economico",
    "econômico": "economico",
    "economic": "economico",
    "economy": "economico",
    "equilibrado": "equilibrado",
    "balanced": "equilibrado",
    "potencia": "potencia",
    "potência": "potencia",
    "power": "potencia",
}


def _normalize_profile(name: str | None, settings: AppSettings) -> str:
    if not name:
        return settings.colab.default_profile
    key = PROFILE_ALIASES.get(name.strip().lower(), name.strip().lower())
    if key not in settings.profiles:
        valid = ", ".join(sorted(settings.profiles.keys()))
        raise typer.BadParameter(f"Perfil '{name}' inválido. Perfis suportados: {valid} (ou aliases balanced/economy/power).")
    return key


@app.command("doctor")
def cmd_doctor(
    json_out: bool = typer.Option(False, "--json", help="Emite diagnóstico sanitizado em JSON."),
) -> None:
    """Verifica dependências, portas loopback, discos C:/D: e Colab CLI sem criar VM."""
    settings = load_settings(init_local_configs=True)
    sup = HubSupervisor(settings)
    inv = collect_host_inventory(settings)

    # Verifica sessões ativas somente leitura se autenticado (nunca aloca VM)
    ok_sess, rem_sessions, sess_err = sup.colab.list_sessions()
    inv["colab_connection"] = {
        "cli_exists": settings.colab.cli_binary.exists(),
        "cli_version": sup.colab.get_cli_version(),
        "sessions_query_ok": ok_sess,
        "active_remote_sessions": len(rem_sessions) if ok_sess else None,
        "note": "Autenticado e operacional" if ok_sess else (sess_err[:200] if sess_err else "Login OAuth pendente"),
    }

    if json_out:
        typer.echo(json.dumps(sanitize_obj(inv), indent=2, ensure_ascii=False))
        return

    console.print(Panel.fit("[bold cyan]Smells Like Tech AI Hub — Diagnóstico do Host (Sem Alocar GPU)[/bold cyan]"))
    disks = inv["disks"]
    console.print(
        f"[bold]Sistema:[/bold] {inv['os']} | [bold]Disco D:[/bold] {disks['D:'].get('free_gb', '?')} GB livres "
        f"| [bold]Disco C:[/bold] {disks['C:'].get('free_gb', '?')} GB livres"
    )

    tbl = Table(title="Ferramentas e Dependências")
    tbl.add_column("Componente", style="cyan")
    tbl.add_column("Status")
    tbl.add_column("Versão")
    tbl.add_column("Caminho (Sanitizado)")
    for name, info in inv["tools"].items():
        st = "[green]OK[/green]" if info["installed"] else "[yellow]Ausente[/yellow]"
        tbl.add_row(name, st, info["version"] or "-", info["path"] or "-")
    console.print(tbl)

    cc = inv["colab_connection"]
    auth_str = "[green]Conectado[/green]" if cc["sessions_query_ok"] else f"[yellow]Ação requerida:[/yellow] {cc['note']}"
    console.print(f"[bold]Colab CLI:[/bold] {cc['cli_version'] or 'N/D'} | [bold]Conexão OAuth:[/bold] {auth_str}")


@app.command("usage")
def cmd_usage(
    no_refresh: bool = typer.Option(False, "--no-refresh", help="Mostra apenas último estado salvo no SQLite."),
    manual_balance: Optional[float] = typer.Option(None, "--manual-balance", help="Registra saldo manual em modo conservador."),
    manual_rate: Optional[float] = typer.Option(None, "--manual-rate", help="Taxa CCU/h opcional para entrada manual."),
    json_out: bool = typer.Option(False, "--json", help="Saída em JSON."),
) -> None:
    """Consulta saldo oficial de CCUs, taxa horária, reserva e histórico sem alocar GPU."""
    settings = load_settings(init_local_configs=True)
    sup = HubSupervisor(settings)

    refresh_result = None
    if manual_balance is not None:
        if manual_balance < 0:
            raise typer.BadParameter("O saldo manual não pode ser negativo.")
        rate_dec = Decimal(str(manual_rate)) if manual_rate is not None else None
        refresh_result = sup.record_manual_usage(Decimal(str(manual_balance)), rate_dec)
    elif not no_refresh:
        refresh_result = sup.refresh_usage()

    status = sup.get_budget_status()
    if json_out:
        typer.echo(json.dumps(sanitize_obj({"refresh": refresh_result, "budget": status}), indent=2, ensure_ascii=False))
        return

    if refresh_result and not refresh_result.get("ok"):
        console.print(
            f"[yellow]Aviso ao consultar `colab usage`:[/yellow] {refresh_result.get('error_message')} "
            f"(código: {refresh_result.get('error_code')})"
        )

    tbl = Table(title="Orçamento e Consumo de Compute Units (CCUs)")
    tbl.add_column("Métrica", style="cyan")
    tbl.add_column("Valor", style="bold")
    tbl.add_row("Fonte / Estado", f"{status['source']} ({status['freshness']})")
    tbl.add_row("Última leitura (America/Sao_Paulo)", status["sampled_at_local"])
    tbl.add_row("Saldo oficial observado", f"{status['observed_balance_ccu'] or 'Indisponível'} CCU")
    tbl.add_row("Taxa agregada atual", f"{status['observed_rate_ccu_per_hour'] or 'Incerta / N/D'} CCU/h")
    tbl.add_row("Reserva protegida + Margem parada", f"{status['reserve_ccu']} + {status['shutdown_margin_ccu']} CCU")
    tbl.add_row("Saldo utilizável pelo Hub", f"{status['usable_balance_ccu']} CCU")
    tbl.add_row("Consumo acumulado no ciclo (30d)", f"{status['cycle_consumed_ccu']} / {status['monthly_cap_ccu']} CCU")
    tbl.add_row("Teto por sessão", f"{status['session_cap_ccu']} CCU ({status['max_session_minutes']} min máx)")
    console.print(tbl)

    for w in status.get("warnings") or []:
        console.print(f"[yellow]• {w}[/yellow]")


@models_app.command("list")
def cmd_models_list(
    vram_gib: Optional[float] = typer.Option(None, "--vram-gib", help="Filtra modelos compatíveis com a VRAM livre informada."),
    json_out: bool = typer.Option(False, "--json", help="Saída JSON."),
) -> None:
    """Lista o catálogo verificado de modelos de pesos abertos e requisitos de VRAM."""
    settings = load_settings()
    models = settings.models
    if vram_gib is not None:
        models = [m for m in models if m.min_free_vram_gib <= vram_gib]

    if json_out:
        typer.echo(json.dumps([m.model_dump() for m in models], indent=2, ensure_ascii=False))
        return

    tbl = Table(title="Catálogo de Modelos (Pesos Abertos — Proibido :cloud)")
    tbl.add_column("ID (Tag Ollama)", style="cyan")
    tbl.add_column("Download")
    tbl.add_column("Quant.")
    tbl.add_column("VRAM Livre Mín.")
    tbl.add_column("Ctx Seguro")
    tbl.add_column("GPUs")
    tbl.add_column("Licença")
    tbl.add_column("Estado")

    for m in models:
        tbl.add_row(
            m.id,
            f"{m.download_size_gb} GB",
            m.quantization,
            f"{m.min_free_vram_gib} GiB",
            str(m.initial_safe_context),
            ",".join(m.compatible_gpus),
            m.license,
            m.tested_state,
        )
    console.print(tbl)


@agents_app.command("list")
def cmd_agents_list(
    json_out: bool = typer.Option(False, "--json", help="Saída JSON."),
) -> None:
    """Lista agentes configurados, prioridade, versão instalada e perfil isolado em D:."""
    settings = load_settings()
    sup = HubSupervisor(settings)
    reg = AgentRegistry(settings)
    inspected = reg.inspect_all()

    for item in inspected:
        sup.storage.save_agent_version(
            {
                "agent_name": item.name,
                "priority": item.priority,
                "installed": item.installed,
                "version": item.version,
                "binary_path": item.binary_path,
                "license": item.license,
                "profile_status": item.status,
                "notes": item.notes,
            }
        )

    if json_out:
        typer.echo(json.dumps(sanitize_obj([i.__dict__ for i in inspected]), indent=2, ensure_ascii=False))
        return

    tbl = Table(title="Agentes Integrados ao AI Hub (Perfis Isolados no Disco D:)")
    tbl.add_column("Prio", style="bold")
    tbl.add_column("Agente", style="cyan")
    tbl.add_column("Status")
    tbl.add_column("Versão")
    tbl.add_column("Licença")
    tbl.add_column("Perfil em D:")
    for i in inspected:
        st = "[green]ready[/green]" if i.installed else f"[yellow]{i.status}[/yellow]"
        tbl.add_row(i.priority, f"{i.display_name} ({i.name})", st, i.version or "-", i.license, i.profile_dir)
    console.print(tbl)


@session_app.command("plan")
def cmd_session_plan(
    profile: Optional[str] = typer.Option(None, "--profile", "-p", help="Perfil: economico, equilibrado, potencia."),
    gpu: Optional[str] = typer.Option(None, "--gpu", help="Acelerador: T4, L4, G4, A100, H100."),
    model: Optional[str] = typer.Option(None, "--model", help="Tag do modelo no catálogo."),
    minutes: int = typer.Option(60, "--minutes", help="Duração pretendida em minutos."),
    smoke: bool = typer.Option(False, "--smoke", help="Usa limite reduzido de primeiro smoke test (2.0 CCU)."),
    json_out: bool = typer.Option(False, "--json", help="Saída JSON."),
) -> None:
    """Simula orçamento, viabilidade de VRAM e prazo máximo SEM alocar GPU."""
    settings = load_settings(init_local_configs=True)
    prof_norm = _normalize_profile(profile, settings)
    sup = HubSupervisor(settings)
    plan = sup.plan_session(
        profile_name=prof_norm,
        gpu=gpu,
        model_id=model,
        duration_minutes=minutes,
        is_first_smoke=smoke,
    )
    if json_out:
        typer.echo(json.dumps(sanitize_obj(plan), indent=2, ensure_ascii=False))
        return

    viable_str = "[bold green]VIÁVEL[/bold green]" if plan["viable"] else "[bold red]BLOQUEADO[/bold red]"
    console.print(Panel.fit(f"Simulação de Sessão (Sem Alocação): {viable_str}"))
    console.print(f"• Perfil: [cyan]{plan['profile']}[/cyan] | GPU: [bold]{plan['gpu']}[/bold] | Modelo: [cyan]{plan['model_id']}[/cyan] (ctx {plan['context_length']})")
    console.print(f"• Saldo observado: {plan['observed_balance_ccu'] or 'Indisponível'} CCU | Utilizável (após reserva {plan['reserve_ccu']} CCU): {plan['usable_balance_ccu']} CCU")
    console.print(f"• Projeção para {plan['requested_minutes']} min: ~{plan['projected_ccu']} CCU (taxa ref.: {plan['rate_used_ccu_per_hour']} CCU/h — {plan['rate_source']})")
    console.print(f"• Teto da sessão: {plan['session_cap_ccu']} CCU | Tempo máximo permitido: {plan['max_allowed_minutes']} min")
    for note in (plan.get("reasons") or []) + (plan.get("model_notes") or []) + (plan.get("warnings") or []):
        console.print(f"[yellow]  ! {note}[/yellow]")


@session_app.command("start")
def cmd_session_start(
    profile: str = typer.Option("equilibrado", "--profile", "-p", help="Perfil: economico, equilibrado (balanced), potencia."),
    gpu: Optional[str] = typer.Option(None, "--gpu", help="GPU: T4, L4, G4, A100, H100."),
    model: Optional[str] = typer.Option(None, "--model", help="Tag do modelo."),
    smoke: bool = typer.Option(False, "--smoke", help="Modo smoke test inicial (teto 2.0 CCU)."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Confirma autorização humana explícita sem prompt interativo."),
    skip_engine: bool = typer.Option(False, "--skip-engine", help="Apenas aloca e executa probe.py (para smoke curto de hardware)."),
) -> None:
    """Executa preflight de CCUs, solicita autorização e inicia sessão supervisionada no Google Colab."""
    settings = load_settings(init_local_configs=True)
    prof_norm = _normalize_profile(profile, settings)
    sup = HubSupervisor(settings)

    # Atualiza saldo antes do plano para exibir números reais ao usuário
    sup.refresh_usage()
    plan = sup.plan_session(
        profile_name=prof_norm,
        gpu=gpu,
        model_id=model,
        duration_minutes=30 if smoke else 60,
        is_first_smoke=smoke,
    )

    console.print(Panel.fit("[bold yellow]Preflight de Alocação de GPU no Google Colab[/bold yellow]"))
    console.print(f"• Saldo observado: [bold]{plan['observed_balance_ccu'] or 'Indisponível'} CCU[/bold] (Reserva intocável: {plan['reserve_ccu']} CCU)")
    console.print(f"• Hardware pretendido: [bold]{plan['gpu']}[/bold] | Modelo: [cyan]{plan['model_id']}[/cyan]")
    console.print(f"• Teto desta sessão: [bold]{plan['session_cap_ccu']} CCU[/bold] | Lease máximo: [bold]{plan['max_allowed_minutes']} min[/bold]")
    console.print(f"• Custo estimado ({plan['requested_minutes']} min): ~{plan['projected_ccu']} CCU ({plan['rate_source']})")

    if not yes:
        confirmed = typer.confirm("Autoriza alocar este runtime GPU no Google Colab dentro dos limites acima?", default=False)
        if not confirmed:
            console.print("[yellow]Operação cancelada pelo usuário. Nenhuma VM foi criada.[/yellow]")
            raise typer.Exit(code=0)

    res = sup.start_session(
        profile_name=prof_norm,
        gpu=gpu,
        model_id=model,
        is_first_smoke=smoke,
        explicit_human_approval=True,
        install_and_pull_model=(not skip_engine),
    )
    if not res.get("ok"):
        console.print(f"[bold red]Falha ou bloqueio ao iniciar sessão:[/bold red] {json.dumps(sanitize_obj(res), ensure_ascii=False)}")
        raise typer.Exit(code=1)

    console.print(
        Panel.fit(
            f"[bold green]Sessão Ativa:[/bold green] {res['session_name']}\n"
            f"GPU Detectada: {res['detected_gpu']} (VRAM Livre: {res.get('vram_free_mib') or '?'} MiB / Total: {res.get('vram_total_mib') or '?'} MiB)\n"
            f"Modelo: {res['model_id']} | Transporte Oficial: {res['transport']}\n"
            f"Gateway Loopback: {res['gateway_base_url']}\n"
            f"[yellow]Lembrete:[/yellow] Ao concluir, execute `aihub session stop` para liberar a VM."
        )
    )


@session_app.command("status")
def cmd_session_status(
    reconcile: bool = typer.Option(False, "--reconcile", help="Reconcilia leases órfãos com `colab sessions`."),
    json_out: bool = typer.Option(False, "--json", help="Saída JSON."),
) -> None:
    """Exibe estado da sessão gerenciada ativa e lista VMs remotas sem alocar recursos."""
    settings = load_settings()
    sup = HubSupervisor(settings)
    rec = sup.reconcile_orphan_sessions(auto_stop_expired=True) if reconcile else None
    active = sup.storage.get_active_managed_sessions()
    ok_rem, rem, err = sup.colab.list_sessions()

    payload = {
        "reconciliation": rec,
        "managed_active": active,
        "remote_query_ok": ok_rem,
        "remote_sessions": [r.__dict__ for r in rem] if ok_rem else [],
        "error": err,
    }
    if json_out:
        typer.echo(json.dumps(sanitize_obj(payload), indent=2, ensure_ascii=False))
        return

    if not active:
        console.print("[green]Nenhuma sessão gerenciada ativa no AI Hub.[/green]")
    else:
        for s in active:
            console.print(
                f"[bold cyan]{s['session_name']}[/bold cyan] | Status: [bold]{s['status']}[/bold] | "
                f"GPU: {s.get('detected_gpu') or s.get('requested_gpu')} | Modelo: {s.get('model_id')} | "
                f"Transporte: {s.get('transport')} | Lease até: {s.get('lease_expires_at_utc')}"
            )

    if ok_rem:
        console.print(f"Sessões totais reportadas pelo servidor Colab: {len(rem)}")
        for r in rem:
            tag = "EXTERNA/ÓRFÃ (somente leitura)" if r.is_orphan_or_external else "Rastreada"
            console.print(f"  - [{r.name}] {r.endpoint} | Hardware: {r.hardware} | Shape: {r.shape} ({tag})")


@session_app.command("stop")
def cmd_session_stop(
    session_name: Optional[str] = typer.Option(None, "--session", "-s", help="Nome específico da sessão gerenciada."),
    reconcile: bool = typer.Option(True, "--reconcile/--no-reconcile", help="Reconcilia leases órfãos em seguida."),
) -> None:
    """Encerra a VM gerenciada pelo AI Hub, confirma ausência em `colab sessions` e atualiza saldo."""
    settings = load_settings()
    sup = HubSupervisor(settings)
    res = sup.stop_active_sessions(session_name=session_name, reason="cli_user_stop")
    if reconcile:
        sup.reconcile_orphan_sessions(auto_stop_expired=True)

    if res.get("ok"):
        console.print(f"[bold green]Parada concluída:[/bold green] {res.get('message') or res.get('stopped')}")
    else:
        console.print(f"[bold red]ATENÇÃO:[/bold red] {json.dumps(sanitize_obj(res), ensure_ascii=False)}")
        raise typer.Exit(code=1)


@app.command("launch")
def cmd_launch(
    agent: str = typer.Argument(..., help="Agente a iniciar: opencode, codex, aider, goose, cline."),
    workspace: Path = typer.Option(..., "--workspace", "-w", help="Diretório do projeto/fixture onde o agente trabalhará."),
    model: Optional[str] = typer.Option(None, "--model", help="Sobrescreve modelo (padrão: modelo da sessão ativa)."),
    allow_protected: bool = typer.Option(False, "--allow-protected-workspace", help="Autoriza explicitamente acesso a repositório protegido."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Apenas grava o perfil isolado em D: e imprime o comando sem executar."),
) -> None:
    """Gera perfil isolado em D: e inicia o agente apontando exclusivamente para o gateway loopback do Hub."""
    settings = load_settings(init_local_configs=True)
    sup = HubSupervisor(settings)
    reg = AgentRegistry(settings)

    active = sup.storage.get_active_managed_sessions()
    chosen_model = model or (active[0]["model_id"] if (active and active[0].get("model_id")) else "qwen3.5:9b")
    prof_name = active[0]["profile"] if active else settings.colab.default_profile
    prof = settings.profiles.get(prof_name)
    ctx_len = prof.context_length if prof else 8192
    max_out = prof.max_output_tokens if prof else 2048

    try:
        argv, env, safe_ws = reg.build_launch_command(
            agent.lower().strip(),
            workspace=workspace,
            model_id=chosen_model,
            context_length=ctx_len,
            max_output_tokens=max_out,
            gateway_token=sup.gateway_token,
            allow_protected=allow_protected,
        )
    except Exception as exc:
        console.print(f"[bold red]Bloqueado:[/bold red] {sanitize_text(str(exc))}")
        raise typer.Exit(code=1)

    if dry_run:
        console.print(
            json.dumps(
                sanitize_obj(
                    {
                        "ok": True,
                        "agent": agent,
                        "workspace": str(safe_ws),
                        "model": chosen_model,
                        "gateway": f"http://127.0.0.1:{settings.hub.gateway_port}/v1",
                        "argv": argv,
                    }
                ),
                indent=2,
                ensure_ascii=False,
            )
        )
        return

    if not active and not settings.hub.enable_local_backend:
        console.print(
            "[yellow]Aviso:[/yellow] Nenhuma sessão Colab ativa no momento. O perfil foi preparado, mas chamadas de inferência serão barradas pelo gateway até `aihub session start`."
        )

    console.print(f"Iniciando [bold cyan]{agent}[/bold cyan] em [bold]{safe_ws}[/bold] via gateway loopback 127.0.0.1:{settings.hub.gateway_port}...")
    proc = subprocess.run(argv, cwd=str(safe_ws), env=env, check=False)
    raise typer.Exit(code=proc.returncode)


@app.command("report")
def cmd_report(
    fmt: str = typer.Option("json", "--format", "-f", help="Formato do relatório sanitizado: json ou csv."),
    output: Optional[Path] = typer.Option(None, "--output", "-o", help="Salva relatório em arquivo (ex.: reports/audit.json)."),
) -> None:
    """Exporta relatório de auditoria sanitizado (sem prompts, códigos, tokens ou e-mails)."""
    settings = load_settings()
    sup = HubSupervisor(settings)
    fmt_low = fmt.strip().lower()

    if fmt_low == "csv":
        content = sup.storage.export_csv()
    elif fmt_low == "json":
        report_doc = sanitize_obj(
            {
                "generated_at_utc": sup.get_budget_status().get("sampled_at_utc"),
                "budget": sup.get_budget_status(),
                "audit_records": sup.storage.export_audit_rows(),
            }
        )
        content = json.dumps(report_doc, indent=2, ensure_ascii=False)
    else:
        raise typer.BadParameter("Formato inválido. Use 'json' ou 'csv'.")

    if output:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(content, encoding="utf-8")
        console.print(f"[green]Relatório sanitizado salvo em:[/green] {output}")
    else:
        typer.echo(content)


@history_app.command("purge")
def cmd_history_purge(
    yes: bool = typer.Option(False, "--yes", help="Confirma limpeza do histórico SQLite local."),
) -> None:
    """Apaga histórico local SQLite e logs locais sem afetar conta ou recursos Google."""
    settings = load_settings()
    sup = HubSupervisor(settings)
    if not yes and not typer.confirm("Apagar todo o histórico local SQLite e logs em state/? (Não afeta recursos Google)"):
        raise typer.Exit(code=0)
    sup.storage.purge_local_history()
    console.print("[green]Histórico local apagado com sucesso.[/green]")


@app.command("desktop")
def cmd_desktop() -> None:
    """Abre o programa Desktop nativo Smells Like Tech AI Hub Studio (WebView2 em 127.0.0.1)."""
    from aihub.desktop import run_desktop_app

    raise typer.Exit(code=run_desktop_app())


@app.command("dashboard")
def cmd_dashboard(
    with_gateway: bool = typer.Option(True, "--with-gateway/--no-gateway", help="Inicia também o gateway loopback na porta 11435."),
) -> None:
    """Inicia o painel local em português (127.0.0.1:8765) e o gateway de inferência (127.0.0.1:11435)."""
    settings = load_settings(init_local_configs=True)
    if settings.hub.bind_host != "127.0.0.1":
        console.print("[bold red]Erro de segurança:[/bold red] bind_host deve ser 127.0.0.1.")
        raise typer.Exit(code=1)

    sup = HubSupervisor(settings)
    sup.storage.prune_old_records(settings.hub.log_retention_days)
    pid_file = settings.storage.state_dir / "hub.pid"
    pid_file.write_text(str(os.getpid()), encoding="utf-8")

    dash_app = create_dashboard_app(settings=settings, supervisor=sup, enable_background_monitor=True)

    async def _serve() -> None:
        dash_cfg = uvicorn.Config(
            dash_app,
            host="127.0.0.1",
            port=settings.hub.dashboard_port,
            log_level="warning",
        )
        servers = [uvicorn.Server(dash_cfg)]
        if with_gateway:
            gw_app = create_gateway_app(settings=settings, supervisor=sup)
            gw_cfg = uvicorn.Config(
                gw_app,
                host="127.0.0.1",
                port=settings.hub.gateway_port,
                log_level="warning",
            )
            servers.append(uvicorn.Server(gw_cfg))

        console.print(
            Panel.fit(
                f"[bold green]Smells Like Tech AI Hub Ativo (Loopback Exclusivo)[/bold green]\n"
                f"• Painel Web (PT-BR): http://127.0.0.1:{settings.hub.dashboard_port}\n"
                + (f"• Gateway Budget Guard: http://127.0.0.1:{settings.hub.gateway_port}/v1\n" if with_gateway else "")
                + "• Pressione Ctrl+C ou execute `./stop-hub.ps1` para encerrar."
            )
        )
        await asyncio.gather(*(s.serve() for s in servers))

    try:
        asyncio.run(_serve())
    finally:
        try:
            if pid_file.exists():
                pid_file.unlink()
        except Exception:
            pass


if __name__ == "__main__":
    app()
