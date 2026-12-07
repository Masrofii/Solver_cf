"""High-Performance, interactive Rich CLI UI for GoLogin Farm."""
from __future__ import annotations

import asyncio
import time
from typing import Any

from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.layout import Layout
from rich.progress import Progress, SpinnerColumn, BarColumn, TextColumn, TimeElapsedColumn
from rich.text import Text
from rich import box

from gologin_farm.runner import Runner
from gologin_farm.storage import count_ok, count_failed, count_extracted_proxies

console = Console()


def render_banner() -> None:
    banner_text = Text()
    banner_text.append("🔥 GOLOGIN FARM PRO ENTERPRISE 🔥\n", style="bold magenta")
    banner_text.append("Autonomous High-Speed Multi-Threaded Mined Proxy Fabric\n", style="cyan")
    banner_text.append("Developer: @real_sitama | VIP Methods: t.me/VIP_Free_Methods", style="dim green")
    console.print(Panel(banner_text, border_style="bright_blue", box=box.ROUNDED))


def render_stats_table(health_data: dict[str, Any]) -> Table:
    table = Table(title="⚡ Live System Status & Telemetry", box=box.HORIZONTALS, header_style="bold cyan")
    table.add_column("Component", style="bold white", width=22)
    table.add_column("Status", width=18)
    table.add_column("Metric / Detail", style="bold yellow")

    # Solver
    s_ok = health_data.get("solver", {}).get("ok", False)
    s_pool = health_data.get("solver", {}).get("pool", 0)
    s_status = "[bold green]ONLINE[/bold green]" if s_ok else "[bold red]OFFLINE[/bold red]"
    table.add_row("Turnstile Engine", s_status, f"Active Context Pool: {s_pool}")

    # Proxies
    p_pool = health_data.get("proxy_pool", {})
    resi_c = p_pool.get("resi", 0)
    dc_c = p_pool.get("dc", 0)
    tot_c = p_pool.get("total", 0)
    p_status = "[bold green]READY[/bold green]" if tot_c > 0 else "[bold yellow]PROXYLESS FALLBACK[/bold yellow]"
    table.add_row("Proxy Rotation", p_status, f"Resi: {resi_c} | Datacenter: {dc_c} | Total: {tot_c}")

    # Accounts
    acc_ok = health_data.get("accounts_ok", 0)
    acc_fail = health_data.get("accounts_failed", 0)
    extracted = health_data.get("extracted_proxies", 0)
    table.add_row("Accounts Database", "[bold green]SYNCED[/bold green]", f"Harvested: {acc_ok} | Errors: {acc_fail}")
    table.add_row("Mined Proxies", "[bold magenta]STANDBY[/bold magenta]", f"{extracted} Residential Endpoints Mined")

    return table


async def run_cli(cfg: dict[str, Any], count: int | None = None) -> None:
    render_banner()

    solver_cfg = cfg.get("solver", {})
    if count is None:
        count = solver_cfg.get("per_run_limit", 4)
    threads = solver_cfg.get("threads", 4)

    runner = Runner(cfg)

    # Pre-flight health
    with console.status("[bold cyan]Probing system nodes & solver engine...", spinner="dots"):
        h_data = await runner.health_check()
    
    console.print(render_stats_table(h_data))
    console.print()

    console.print(
        Panel(
            f"[bold green]Starting Batch Pipeline[/bold green]\n"
            f"Target Signups: [bold white]{count}[/bold white] | Concurrent Threads: [bold white]{threads}[/bold white]",
            border_style="green",
            box=box.SIMPLE,
        )
    )

    results_table = Table(
        title=f"🚀 Real-Time Execution Log ({count} tasks)",
        box=box.ROUNDED,
        header_style="bold magenta",
        expand=True,
    )
    results_table.add_column("#", justify="center", width=4)
    results_table.add_column("Burner Email", style="cyan", width=32)
    results_table.add_column("Proxy Gateway", style="yellow", width=28)
    results_table.add_column("Status", justify="center", width=12)
    results_table.add_column("Mined", justify="center", width=8)
    results_table.add_column("Traffic", justify="right", width=10)

    progress = Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(bar_width=30, complete_style="green", finished_style="bold green"),
        TextColumn("[progress.percentage]{task.percentage:>3.0f}%"),
        TimeElapsedColumn(),
        console=console,
    )

    completed_count = 0
    task_id = progress.add_task("[bold cyan]Farming accounts...", total=count)

    async def live_notify(item: dict[str, Any]) -> None:
        nonlocal completed_count
        completed_count += 1
        progress.update(task_id, advance=1)
        
        idx = item.get("idx", completed_count)
        email = item.get("email") or "Generating..."
        proxy_str = item.get("proxy") or "direct"
        if len(proxy_str) > 26:
            proxy_str = proxy_str[:23] + "..."
        st = item.get("status", "failed")
        mined = str(item.get("extracted_count", 0))
        traffic = f"{item.get('mb_transferred', 0.0)} MB"

        if st == "ok":
            status_text = "[bold green]SUCCESS[/bold green]"
        else:
            status_text = "[bold red]FAILED[/bold red]"

        results_table.add_row(str(idx + 1), email, proxy_str, status_text, mined, traffic)

    with progress:
        t0 = time.time()
        summary = await runner.run_batch(count=count, notifier=live_notify, threads=threads)
        elapsed = round(time.time() - t0, 1)

    console.print()
    console.print(results_table)

    ok_c = summary.get("ok", 0)
    fail_c = summary.get("failed", 0)
    rate = round((ok_c / count * 100) if count > 0 else 0, 1)

    summary_panel = Panel(
        f"[bold white]Batch Execution Summary ({elapsed}s)[/bold white]\n\n"
        f"• Total Tasks: [bold]{count}[/bold]\n"
        f"• Succeeded: [bold green]{ok_c}[/bold green]\n"
        f"• Failed: [bold red]{fail_c}[/bold red]\n"
        f"• Yield Rate: [bold cyan]{rate}%[/bold cyan]\n"
        f"• Cumulative Mined Proxies: [bold yellow]{count_extracted_proxies(cfg)}[/bold yellow]",
        border_style="magenta",
        box=box.DOUBLE,
    )
    console.print(summary_panel)
