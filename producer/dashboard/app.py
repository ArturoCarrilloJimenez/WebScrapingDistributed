"""Dashboard interactivo de monitorización en tiempo real con NiceGUI montado sobre FastAPI."""

from datetime import datetime, timezone
import json
from typing import Any, Dict, List, Optional

from fastapi import FastAPI

from dependencies.dependencies import (
    get_domain_policy_service,
    get_monitor_service,
)
from shared.logging import Logger
from shared.models.domain_policy import DomainPolicyCreate

logger = Logger("NiceGUIDashboard")


def _fmt_age(seconds: Optional[int]) -> str:
    if seconds is None:
        return "-"
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h {(seconds % 3600) // 60}m"
    return f"{seconds // 86400}d {(seconds % 86400) // 3600}h"


def _fmt_duration(seconds: Optional[float]) -> str:
    if seconds is None:
        return "-"
    if seconds < 60:
        return f"{seconds:.1f}s"
    return f"{int(seconds // 60)}m {int(seconds % 60)}s"


def _fmt_limit(val: Optional[float], limit: Optional[float], unit: str) -> str:
    val_str = f"{val:.1f}{unit}" if val is not None else "-"
    if limit is not None:
        return f"{val_str} / {limit:.0f}{unit}"
    return val_str


def mount_dashboard(app: FastAPI, mount_path: str = "/dashboard") -> None:
    """Registra las páginas de NiceGUI y monta el dashboard sobre la aplicación FastAPI."""
    from nicegui import ui

    @ui.page("/")
    async def dashboard_home() -> None:
        monitor = get_monitor_service()
        domain_service = get_domain_policy_service()

        dark = ui.dark_mode(value=True)
        state: Dict[str, Any] = {
            "auto_refresh": True,
            "runs_cache": {},
            "filter_job": "",
            "filter_status": "ALL",
            "filter_mode": "ALL",
        }

        # Header superior
        with ui.header(elevated=True).classes("items-center justify-between bg-slate-900 px-4 py-2"):
            with ui.row().classes("items-center gap-3"):
                ui.icon("hub", size="md").classes("text-sky-400")
                ui.label("WebScrapingDistributed — Monitor").classes("text-lg font-bold tracking-wide")
                last_update_lbl = ui.label("Actualizando...").classes("text-xs text-slate-400 ml-2")

            with ui.row().classes("items-center gap-2"):
                auto_switch = ui.switch("Auto 5s", value=True).props("dense color=sky")

                def _toggle_auto(e: Any) -> None:
                    state["auto_refresh"] = bool(e.value)

                auto_switch.on_value_change(_toggle_auto)

                refresh_btn = ui.button("Refrescar", icon="refresh").props("dense outline color=sky")
                ui.button(
                    icon="dark_mode",
                    on_click=lambda: dark.toggle(),
                ).props("dense flat round color=white")

        # Diálogo de detalle de un Run
        with ui.dialog() as run_dialog, ui.card().classes("w-full max-w-4xl"):
            with ui.row().classes("w-full items-center justify-between"):
                dialog_title = ui.label("Detalle del Run").classes("text-lg font-bold")
                ui.button(icon="close", on_click=run_dialog.close).props("flat round dense")
            dialog_meta = ui.label("").classes("text-xs text-slate-400")
            ui.separator()
            with ui.row().classes("w-full gap-4"):
                with ui.column().classes("flex-1"):
                    ui.label("Resumen de errores").classes("font-semibold text-sm")
                    dialog_errors_summary = ui.code("{}", language="json").classes("w-full max-h-40 overflow-auto")
                with ui.column().classes("flex-1"):
                    ui.label("Archivos Parquet generados").classes("font-semibold text-sm")
                    dialog_parquet = ui.code("[]", language="json").classes("w-full max-h-40 overflow-auto")
            ui.label("Tareas fallidas (failed_tasks_details)").classes("font-semibold text-sm mt-2")
            dialog_failed_tasks = ui.code("[]", language="json").classes("w-full max-h-56 overflow-auto")
            ui.label("Contexto JSON").classes("font-semibold text-sm mt-2")
            dialog_context = ui.code("{}", language="json").classes("w-full max-h-40 overflow-auto")

        def open_run_detail(run_id: str) -> None:
            run_data = state["runs_cache"].get(run_id)
            if not run_data:
                ui.notify(f"Run {run_id} no encontrado en caché local", type="warning")
                return
            dialog_title.set_text(f"Run: {run_data['run_id']}  ({run_data['status']})")
            prog = run_data.get("progress", {})
            timing = run_data.get("timing", {})
            dialog_meta.set_text(
                f"Job: {run_data['job_id']} | Modo: {run_data['execution_mode']} | "
                f"Progreso: {prog.get('succeeded', 0)}/{prog.get('total_tasks', 0)} "
                f"(Fallos: {prog.get('failed', 0)}) | Duración: {_fmt_duration(timing.get('elapsed_seconds'))}"
            )
            errors = run_data.get("errors", {})
            storage = run_data.get("storage", {})
            dialog_errors_summary.set_content(json.dumps(errors.get("by_category", {}), indent=2, ensure_ascii=False))
            dialog_parquet.set_content(json.dumps(storage.get("parquet_files", []), indent=2, ensure_ascii=False))
            dialog_failed_tasks.set_content(json.dumps(errors.get("failed_tasks", []), indent=2, ensure_ascii=False))
            dialog_context.set_content(json.dumps(run_data.get("context", {}), indent=2, ensure_ascii=False))
            run_dialog.open()

        # Pestañas principales
        with ui.tabs().classes("w-full bg-slate-800/60 px-2") as tabs:
            tab_overview = ui.tab("Overview", icon="dashboard")
            tab_runs = ui.tab("Jobs & Runs", icon="list_alt")
            tab_cluster = ui.tab("Workers & SQS", icon="memory")
            tab_proxy = ui.tab("Tráfico Proxy", icon="public")
            tab_domains = ui.tab("Dominios & Redis", icon="policy")

        with ui.tab_panels(tabs, value=tab_overview).classes("w-full p-4 bg-transparent"):
            # ==================== TAB 1: OVERVIEW ====================
            with ui.tab_panel(tab_overview).classes("gap-4"):
                with ui.row().classes("w-full grid grid-cols-2 md:grid-cols-3 lg:grid-cols-6 gap-3"):
                    with ui.card().classes("p-3"):
                        ui.label("Runs Activos").classes("text-xs text-slate-400")
                        kpi_active_runs = ui.label("0").classes("text-2xl font-bold text-sky-400")
                        kpi_total_runs = ui.label("Total: 0").classes("text-xs text-slate-400")
                    with ui.card().classes("p-3"):
                        ui.label("Tareas Hoy").classes("text-xs text-slate-400")
                        kpi_tasks_today = ui.label("0").classes("text-2xl font-bold text-emerald-400")
                        kpi_success_rate = ui.label("Éxito: 100%").classes("text-xs text-slate-400")
                    with ui.card().classes("p-3"):
                        ui.label("Colas SQS").classes("text-xs text-slate-400")
                        kpi_sqs_visible = ui.label("0").classes("text-2xl font-bold text-amber-400")
                        kpi_sqs_inflight = ui.label("En vuelo: 0").classes("text-xs text-slate-400")
                    with ui.card().classes("p-3"):
                        ui.label("Workers Activos").classes("text-xs text-slate-400")
                        kpi_workers = ui.label("0S / 0D").classes("text-2xl font-bold text-violet-400")
                        kpi_workers_sub = ui.label("Static / Dynamic").classes("text-xs text-slate-400")
                    with ui.card().classes("p-3"):
                        ui.label("Tráfico Proxy").classes("text-xs text-slate-400")
                        kpi_proxy_used = ui.label("0 MB").classes("text-2xl font-bold text-rose-400")
                        kpi_proxy_budget = ui.label("0% del presupuesto").classes("text-xs text-slate-400")
                    with ui.card().classes("p-3"):
                        ui.label("Filas Parquet Hoy").classes("text-xs text-slate-400")
                        kpi_rows_today = ui.label("0").classes("text-2xl font-bold text-cyan-400")
                        kpi_policies = ui.label("Políticas: 0").classes("text-xs text-slate-400")

                with ui.row().classes("w-full grid grid-cols-1 lg:grid-cols-2 gap-4 mt-2"):
                    with ui.card().classes("p-4"):
                        ui.label("Salud de Infraestructura").classes("text-sm font-semibold mb-2")
                        health_row = ui.row().classes("gap-3 flex-wrap")
                    with ui.card().classes("p-4"):
                        ui.label("Recursos del Nodo VPS (K3s)").classes("text-sm font-semibold mb-2")
                        nodes_container = ui.column().classes("w-full gap-2")

                with ui.card().classes("w-full p-4 mt-2"):
                    ui.label("Últimos 8 Runs").classes("text-sm font-semibold mb-2")
                    overview_runs_table = ui.table(
                        columns=[
                            {"name": "run_id", "label": "Run ID", "field": "run_id", "align": "left"},
                            {"name": "job_id", "label": "Job ID", "field": "job_id", "align": "left"},
                            {"name": "mode", "label": "Modo", "field": "mode", "align": "center"},
                            {"name": "status", "label": "Estado", "field": "status", "align": "center"},
                            {"name": "progress", "label": "Progreso", "field": "progress", "align": "center"},
                            {"name": "failed", "label": "Fallos", "field": "failed", "align": "right"},
                            {"name": "duration", "label": "Duración", "field": "duration", "align": "right"},
                        ],
                        rows=[],
                        row_key="run_id",
                    ).classes("w-full")
                    overview_runs_table.on(
                        "rowClick",
                        lambda e: open_run_detail(e.args[1]["run_id"]),
                    )

            # ==================== TAB 2: JOBS & RUNS ====================
            with ui.tab_panel(tab_runs).classes("gap-4"):
                with ui.row().classes("w-full items-end gap-3 flex-wrap"):
                    job_filter_input = ui.input("Filtrar por job_id").props("dense outlined clearable").classes("w-64")
                    status_filter = ui.select(
                        options=["ALL", "QUEUED", "RUNNING", "COMPACTING", "COMPACTING_PARTIAL", "COMPLETED", "FAILED"],
                        value="ALL",
                        label="Estado",
                    ).props("dense outlined").classes("w-48")
                    mode_filter = ui.select(
                        options=["ALL", "batch", "fast_batch"],
                        value="ALL",
                        label="Modo",
                    ).props("dense outlined").classes("w-40")
                    search_runs_btn = ui.button("Filtrar", icon="search").props("dense color=sky")
                    runs_total_lbl = ui.label("0 runs").classes("text-xs text-slate-400 ml-auto")

                runs_table = ui.table(
                    columns=[
                        {"name": "run_id", "label": "Run ID", "field": "run_id", "align": "left", "sortable": True},
                        {"name": "job_id", "label": "Job ID", "field": "job_id", "align": "left", "sortable": True},
                        {"name": "mode", "label": "Modo", "field": "mode", "align": "center"},
                        {"name": "status", "label": "Estado", "field": "status", "align": "center", "sortable": True},
                        {"name": "progress", "label": "Progreso", "field": "progress", "align": "center"},
                        {"name": "success_pct", "label": "Éxito %", "field": "success_pct", "align": "right"},
                        {"name": "failed", "label": "Fallos", "field": "failed", "align": "right"},
                        {"name": "rows", "label": "Filas Parquet", "field": "rows", "align": "right"},
                        {"name": "duration", "label": "Duración", "field": "duration", "align": "right"},
                        {"name": "created", "label": "Creado (UTC)", "field": "created", "align": "left"},
                    ],
                    rows=[],
                    row_key="run_id",
                    pagination={"rowsPerPage": 20},
                ).classes("w-full")
                runs_table.on(
                    "rowClick",
                    lambda e: open_run_detail(e.args[1]["run_id"]),
                )
                ui.label("Haz clic en cualquier fila para ver errores detallados, archivos Parquet y contexto JSON.").classes(
                    "text-xs text-slate-400"
                )

            # ==================== TAB 3: WORKERS, KEDA & SQS ====================
            with ui.tab_panel(tab_cluster).classes("gap-4"):
                k8s_banner = ui.label("").classes("text-xs text-amber-400")
                with ui.row().classes("w-full grid grid-cols-1 lg:grid-cols-2 gap-4"):
                    with ui.card().classes("p-4"):
                        ui.label("Deployments (Réplicas KEDA / K3s)").classes("text-sm font-semibold mb-2")
                        deployments_table = ui.table(
                            columns=[
                                {"name": "name", "label": "Deployment", "field": "name", "align": "left"},
                                {"name": "ready", "label": "Ready", "field": "ready", "align": "center"},
                                {"name": "desired", "label": "Deseadas", "field": "desired", "align": "center"},
                                {"name": "available", "label": "Disponibles", "field": "available", "align": "center"},
                            ],
                            rows=[],
                            row_key="name",
                        ).classes("w-full")

                    with ui.card().classes("p-4"):
                        ui.label("Colas Amazon SQS").classes("text-sm font-semibold mb-2")
                        queues_table = ui.table(
                            columns=[
                                {"name": "name", "label": "Cola", "field": "name", "align": "left"},
                                {"name": "status", "label": "Estado", "field": "status", "align": "center"},
                                {"name": "visible", "label": "Visibles", "field": "visible", "align": "right"},
                                {"name": "in_flight", "label": "En vuelo", "field": "in_flight", "align": "right"},
                                {"name": "delayed", "label": "Diferidos", "field": "delayed", "align": "right"},
                            ],
                            rows=[],
                            row_key="name",
                        ).classes("w-full")

                with ui.card().classes("w-full p-4"):
                    ui.label("Pods Activos en el Namespace").classes("text-sm font-semibold mb-2")
                    pods_table = ui.table(
                        columns=[
                            {"name": "name", "label": "Pod", "field": "name", "align": "left"},
                            {"name": "app", "label": "App", "field": "app", "align": "left"},
                            {"name": "phase", "label": "Fase", "field": "phase", "align": "center"},
                            {"name": "ready", "label": "Ready", "field": "ready", "align": "center"},
                            {"name": "restarts", "label": "Reinicios", "field": "restarts", "align": "right"},
                            {"name": "cpu", "label": "CPU (m)", "field": "cpu", "align": "right"},
                            {"name": "memory", "label": "RAM (MiB)", "field": "memory", "align": "right"},
                            {"name": "age", "label": "Edad", "field": "age", "align": "right"},
                        ],
                        rows=[],
                        row_key="name",
                    ).classes("w-full")

            # ==================== TAB 4: TRÁFICO PROXY ====================
            with ui.tab_panel(tab_proxy).classes("gap-4"):
                with ui.card().classes("w-full p-4"):
                    with ui.row().classes("w-full items-center justify-between"):
                        ui.label("Presupuesto de Tráfico Proxy (Solo worker-static)").classes(
                            "text-sm font-semibold"
                        )
                        proxy_budget_lbl = ui.label("0.000 GB (0%)").classes("text-sm font-bold text-sky-400")
                    proxy_progress = ui.linear_progress(value=0.0, show_value=False).props("size=16px rounded color=sky")
                    proxy_comparison_lbl = ui.label(
                        "Proxy: 0 req (0 MB) | Directo 0€: 0 req (0 MB)"
                    ).classes("text-xs text-slate-400 mt-1")

                with ui.card().classes("w-full p-4"):
                    ui.label("Consumo Diario vía Proxy (MB — Últimos 30 días)").classes("text-sm font-semibold mb-2")
                    daily_chart = ui.echart(
                        {
                            "tooltip": {"trigger": "axis"},
                            "xAxis": {"type": "category", "data": []},
                            "yAxis": {"type": "value", "name": "MB"},
                            "series": [{"name": "Proxy MB", "type": "bar", "data": [], "itemStyle": {"color": "#38bdf8"}}],
                        }
                    ).classes("w-full h-64")

                with ui.row().classes("w-full grid grid-cols-1 lg:grid-cols-3 gap-4"):
                    with ui.card().classes("p-4"):
                        ui.label("Top Dominios vía Proxy").classes("text-sm font-semibold mb-2")
                        proxy_domains_table = ui.table(
                            columns=[
                                {"name": "domain", "label": "Dominio", "field": "domain", "align": "left"},
                                {"name": "mb", "label": "MB", "field": "mb", "align": "right"},
                            ],
                            rows=[],
                            row_key="domain",
                        ).classes("w-full")

                    with ui.card().classes("p-4"):
                        ui.label("Top Jobs vía Proxy").classes("text-sm font-semibold mb-2")
                        proxy_jobs_table = ui.table(
                            columns=[
                                {"name": "job_id", "label": "Job ID", "field": "job_id", "align": "left"},
                                {"name": "mb", "label": "MB", "field": "mb", "align": "right"},
                            ],
                            rows=[],
                            row_key="job_id",
                        ).classes("w-full")

                    with ui.card().classes("p-4"):
                        ui.label("Tráfico Directo (0€)").classes("text-sm font-semibold mb-2")
                        direct_domains_table = ui.table(
                            columns=[
                                {"name": "domain", "label": "Dominio", "field": "domain", "align": "left"},
                                {"name": "mb", "label": "MB", "field": "mb", "align": "right"},
                            ],
                            rows=[],
                            row_key="domain",
                        ).classes("w-full")

            # ==================== TAB 5: DOMINIOS & REDIS ====================
            with ui.tab_panel(tab_domains).classes("gap-4"):
                with ui.row().classes("w-full grid grid-cols-1 lg:grid-cols-3 gap-4"):
                    with ui.card().classes("p-4 lg:col-span-2"):
                        ui.label("Políticas de Dominio Activas (PostgreSQL + L1 RAM)").classes(
                            "text-sm font-semibold mb-2"
                        )
                        domains_table = ui.table(
                            columns=[
                                {"name": "domain", "label": "Dominio", "field": "domain", "align": "left"},
                                {"name": "use_proxy", "label": "Usa Proxy", "field": "use_proxy", "align": "center"},
                                {"name": "hard_rl", "label": "Hard RL (req/s)", "field": "hard_rl", "align": "right"},
                                {"name": "def_rl", "label": "Default RL", "field": "def_rl", "align": "right"},
                                {"name": "robots", "label": "Robots.txt", "field": "robots", "align": "center"},
                            ],
                            rows=[],
                            row_key="domain",
                        ).classes("w-full")

                    with ui.card().classes("p-4"):
                        ui.label("Crear / Actualizar Política").classes("text-sm font-semibold mb-2")
                        new_domain_input = ui.input("Dominio (ej. example.com)").props("dense outlined").classes("w-full")
                        new_use_proxy = ui.switch("Usar Proxy Residencial", value=True).props("dense color=sky")
                        new_respect_robots = ui.switch("Respetar robots.txt", value=True).props("dense color=emerald")
                        new_hard_rl = ui.number("Hard Rate Limit (req/s)", value=None, min=0.1, step=0.5).props(
                            "dense outlined"
                        ).classes("w-full")

                        async def save_policy() -> None:
                            dom = (new_domain_input.value or "").strip().lower()
                            if not dom:
                                ui.notify("Introduce un dominio válido", type="warning")
                                return
                            try:
                                payload = DomainPolicyCreate(
                                    default_use_proxy=bool(new_use_proxy.value),
                                    default_respect_robots_txt=bool(new_respect_robots.value),
                                    hard_rate_limit=float(new_hard_rl.value) if new_hard_rl.value else None,
                                    default_rate_limit=float(new_hard_rl.value) if new_hard_rl.value else None,
                                )
                                await domain_service.upsert_policy(dom, payload)
                                ui.notify(f"Política guardada para '{dom}'", type="positive")
                                new_domain_input.set_value("")
                                await refresh_all(force=True)
                            except Exception as exc:
                                ui.notify(f"Error guardando política: {exc}", type="negative")

                        ui.button("Guardar Política", icon="save", on_click=save_policy).props(
                            "dense color=sky"
                        ).classes("w-full mt-2")

                with ui.card().classes("w-full p-4"):
                    ui.label("Dominios con robots.txt Cacheado en Redis (TTL 24h)").classes(
                        "text-sm font-semibold mb-2"
                    )
                    robots_chips_row = ui.row().classes("gap-2 flex-wrap")

        # ==================== LÓGICA DE REFRESCO ASÍNCRONO ====================
        def _format_run_row(r: Dict[str, Any]) -> Dict[str, Any]:
            prog = r.get("progress", {})
            timing = r.get("timing", {})
            storage = r.get("storage", {})
            created_raw = str(timing.get("created_at") or "")
            created_short = created_raw[:19].replace("T", " ") if created_raw else "-"
            return {
                "run_id": r["run_id"],
                "job_id": r["job_id"],
                "mode": r["execution_mode"],
                "status": r["status"],
                "progress": f"{prog.get('succeeded', 0)}/{prog.get('total_tasks', 0)}",
                "success_pct": f"{round(float(prog.get('success_rate', 0.0)) * 100.0, 1)}%",
                "failed": prog.get("failed", 0),
                "rows": storage.get("total_rows_compacted", 0),
                "duration": _fmt_duration(timing.get("elapsed_seconds")),
                "created": created_short,
            }

        async def refresh_runs_only() -> None:
            status_val = None if status_filter.value == "ALL" else status_filter.value
            mode_val = None if mode_filter.value == "ALL" else mode_filter.value
            job_val = (job_filter_input.value or "").strip() or None
            runs_resp = await monitor.get_runs(
                limit=100,
                offset=0,
                status=status_val,
                job_id=job_val,
                execution_mode=mode_val,
            )
            runs_list = runs_resp.get("runs", [])
            for item in runs_list:
                state["runs_cache"][item["run_id"]] = item
            rows = [_format_run_row(r) for r in runs_list]
            runs_table.rows = rows
            runs_table.update()
            runs_total_lbl.set_text(f"{runs_resp.get('total', 0)} runs encontrados")

            overview_runs_table.rows = rows[:8]
            overview_runs_table.update()

        async def refresh_all(force: bool = False) -> None:
            try:
                summary = await monitor.get_summary(force_refresh=force)
                cluster = await monitor.get_cluster(force_refresh=force)
                queues_resp = await monitor.get_queues(force_refresh=force)
                proxy = await monitor.get_proxy_usage(force_refresh=force)
                robots_domains = await monitor.get_redis_robots_domains(limit=60)
                await refresh_runs_only()

                # 1. KPIs Overview
                r_stats = summary.get("runs", {})
                kpi_active_runs.set_text(str(r_stats.get("active_runs", 0)))
                kpi_total_runs.set_text(f"Total histórico: {r_stats.get('total_runs', 0)}")
                kpi_tasks_today.set_text(str(r_stats.get("total_tasks_today", 0)))
                kpi_success_rate.set_text(
                    f"Éxito: {r_stats.get('success_rate_today', 100.0)}% (Fallos: {r_stats.get('failed_tasks_today', 0)})"
                )

                q_totals = summary.get("queues", {})
                kpi_sqs_visible.set_text(str(q_totals.get("visible", 0)))
                kpi_sqs_inflight.set_text(f"En vuelo: {q_totals.get('in_flight', 0)}")

                w_stats = summary.get("workers", {})
                kpi_workers.set_text(
                    f"{w_stats.get('static_ready', 0)}S / {w_stats.get('dynamic_ready', 0)}D"
                )
                kpi_workers_sub.set_text(
                    f"Deseados: {w_stats.get('static_desired', 0)}S / {w_stats.get('dynamic_desired', 0)}D"
                )

                p_stats = summary.get("proxy", {})
                kpi_proxy_used.set_text(f"{p_stats.get('proxy_mb_total', 0.0):.2f} MB")
                kpi_proxy_budget.set_text(
                    f"{p_stats.get('budget_used_percent', 0.0)}% de {p_stats.get('budget_gb', 5.0)} GB"
                )
                kpi_rows_today.set_text(str(r_stats.get("rows_compacted_today", 0)))
                kpi_policies.set_text(f"Políticas: {summary.get('domain_policies_count', 0)}")

                # Salud infraestructura
                health_row.clear()
                with health_row:
                    for svc_name, is_ok in summary.get("health", {}).items():
                        color = "positive" if is_ok else "negative"
                        icon = "check_circle" if is_ok else "error"
                        ui.badge(svc_name.upper(), color=color).props(f"icon={icon}").classes("px-3 py-1 text-xs")

                # Nodos VPS
                nodes_container.clear()
                with nodes_container:
                    nodes = cluster.get("nodes", [])
                    if not nodes:
                        ui.label(
                            cluster.get("reason", "Sin métricas de nodo disponibles")
                        ).classes("text-xs text-slate-400")
                    for node in nodes:
                        cpu_pct = node.get("cpu_percent") or 0.0
                        mem_pct = node.get("memory_percent") or 0.0
                        mem_color = "negative" if mem_pct >= 75.0 else "sky"
                        ui.label(
                            f"{node['name']} — CPU: {cpu_pct}% ({node.get('cpu_millicores') or 0:.0f}m) | "
                            f"RAM: {mem_pct}% ({node.get('memory_mib') or 0:.0f} MiB / {node.get('memory_capacity_mib') or 0:.0f} MiB)"
                        ).classes("text-xs")
                        ui.linear_progress(value=min(mem_pct / 100.0, 1.0), show_value=False).props(
                            f"size=10px rounded color={mem_color}"
                        )

                # 2. Workers, KEDA & SQS
                if cluster.get("available"):
                    k8s_banner.set_text("")
                else:
                    k8s_banner.set_text(f"Aviso K8s: {cluster.get('reason', 'No disponible')}")

                deployments_table.rows = cluster.get("deployments", [])
                deployments_table.update()

                pods_table.rows = [
                    {
                        "name": p["name"],
                        "app": p["app"],
                        "phase": p["phase"],
                        "ready": "Sí" if p["ready"] else "No",
                        "restarts": p["restarts"],
                        "cpu": _fmt_limit(p.get("cpu_millicores"), p.get("cpu_limit_millicores"), "m"),
                        "memory": _fmt_limit(p.get("memory_mib"), p.get("memory_limit_mib"), "Mi"),
                        "age": _fmt_age(p.get("age_seconds")),
                    }
                    for p in cluster.get("pods", [])
                ]
                pods_table.update()

                queues_table.rows = [
                    {
                        "name": q["name"],
                        "status": "OK" if q.get("available") else ("No config." if not q.get("configured") else "Error"),
                        "visible": q.get("visible", 0),
                        "in_flight": q.get("in_flight", 0),
                        "delayed": q.get("delayed", 0),
                    }
                    for q in queues_resp.get("queues", [])
                ]
                queues_table.update()

                # 3. Proxy DataImpulse
                used_pct = float(proxy.get("budget_used_percent", 0.0))
                bar_color = "negative" if used_pct >= 85 else ("warning" if used_pct >= 65 else "sky")
                proxy_progress.set_value(min(used_pct / 100.0, 1.0))
                proxy_progress.props(f"size=16px rounded color={bar_color}")
                proxy_budget_lbl.set_text(
                    f"{proxy.get('proxy_gb_total', 0.0):.4f} GB / {proxy.get('budget_gb', 5.0):.1f} GB "
                    f"({used_pct}% — Quedan {proxy.get('remaining_gb', 0.0):.4f} GB)"
                )
                proxy_comparison_lbl.set_text(
                    f"Vía Proxy: {proxy.get('proxy_requests_total', 0)} req ({proxy.get('proxy_mb_total', 0.0):.2f} MB)  |  "
                    f"Directo 0€: {proxy.get('direct_requests_total', 0)} req ({proxy.get('direct_mb_total', 0.0):.2f} MB)"
                )

                daily_data = proxy.get("daily", [])
                daily_chart.options["xAxis"]["data"] = [d["date"] for d in daily_data]
                daily_chart.options["series"][0]["data"] = [d["mb"] for d in daily_data]
                daily_chart.update()

                proxy_domains_table.rows = proxy.get("by_domain", [])
                proxy_domains_table.update()
                proxy_jobs_table.rows = proxy.get("by_job", [])
                proxy_jobs_table.update()
                direct_domains_table.rows = proxy.get("direct_by_domain", [])
                direct_domains_table.update()

                # 4. Dominios & Redis
                policies = domain_service.list_policies()
                domains_table.rows = [
                    {
                        "domain": p.domain,
                        "use_proxy": "Sí (Proxy)" if p.default_use_proxy else "No (Directo 0€)",
                        "hard_rl": p.hard_rate_limit if p.hard_rate_limit is not None else "-",
                        "def_rl": p.default_rate_limit if p.default_rate_limit is not None else "-",
                        "robots": "Sí" if p.default_respect_robots_txt else "No",
                    }
                    for p in policies
                ]
                domains_table.update()

                robots_chips_row.clear()
                with robots_chips_row:
                    if not robots_domains:
                        ui.label("Sin dominios robots.txt cacheados en Redis actualmente.").classes(
                            "text-xs text-slate-400"
                        )
                    for dom in robots_domains:
                        ui.chip(dom, icon="verified_user").props("dense outline color=emerald")

                now_str = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")
                last_update_lbl.set_text(f"Actualizado: {now_str}")
            except Exception as exc:
                logger.error(f"Error refrescando dashboard NiceGUI: {exc}")

        refresh_btn.on_click(lambda: refresh_all(force=True))
        search_runs_btn.on_click(refresh_runs_only)

        async def _timer_tick() -> None:
            if state["auto_refresh"]:
                await refresh_all(force=False)

        await refresh_all(force=True)
        ui.timer(5.0, _timer_tick)

    ui.run_with(
        app,
        mount_path=mount_path,
        title="WebScrapingDistributed — Monitor",
        favicon="🌐",
    )
    logger.info(f"Dashboard NiceGUI montado en '{mount_path}'.")
