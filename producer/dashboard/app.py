"""Dashboard interactivo de monitorización en tiempo real con NiceGUI montado sobre FastAPI."""

from datetime import datetime, timezone
import json
from typing import Any, Awaitable, Callable, Dict, List, Optional

from fastapi import FastAPI

from dependencies.dependencies import (
    get_domain_policy_service,
    get_monitor_service,
)
from shared.logging import Logger
from shared.models.domain_policy import DomainPolicyCreate

logger = Logger("NiceGUIDashboard")

# Constantes de estilos y etiquetas (evitan literales duplicados en SonarCloud)
CLS_MUTED_XS = "text-xs text-slate-400"
CLS_SECTION_TITLE = "text-sm font-semibold mb-2"
CLS_CARD_FULL = "w-full p-4"
CLS_CODE_BOX = "w-full max-h-40 overflow-auto"
CLS_GRID_2 = "w-full grid grid-cols-1 lg:grid-cols-2 gap-4"
CLS_GRID_3 = "w-full grid grid-cols-1 lg:grid-cols-3 gap-4"
PROPS_DENSE_OUTLINED = "dense outlined"
PROPS_DENSE_SKY = "dense color=sky"
LBL_JOB_ID = "Job ID"
LBL_RUN_ID = "Run ID"
LBL_STATUS = "Estado"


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


def _budget_bar_color(used_pct: float) -> str:
    """Devuelve el color de alerta de la barra de consumo según el porcentaje usado."""
    if used_pct >= 85.0:
        return "negative"
    if used_pct >= 65.0:
        return "warning"
    return "sky"


def _queue_status_label(queue_info: Dict[str, Any]) -> str:
    """Devuelve una etiqueta legible del estado de conectividad de una cola SQS."""
    if queue_info.get("available"):
        return "OK"
    if not queue_info.get("configured"):
        return "No config."
    return "Error"


def _format_run_row(run_data: Dict[str, Any]) -> Dict[str, Any]:
    """Formatea un run para las tablas del dashboard."""
    prog = run_data.get("progress", {})
    timing = run_data.get("timing", {})
    storage = run_data.get("storage", {})
    created_raw = str(timing.get("created_at") or "")
    created_short = created_raw[:19].replace("T", " ") if created_raw else "-"
    return {
        "run_id": run_data["run_id"],
        "job_id": run_data["job_id"],
        "mode": run_data["execution_mode"],
        "status": run_data["status"],
        "progress": f"{prog.get('succeeded', 0)}/{prog.get('total_tasks', 0)}",
        "success_pct": f"{round(float(prog.get('success_rate', 0.0)) * 100.0, 1)}%",
        "failed": prog.get("failed", 0),
        "rows": storage.get("total_rows_compacted", 0),
        "duration": _fmt_duration(timing.get("elapsed_seconds")),
        "created": created_short,
    }


def _format_pod_row(pod: Dict[str, Any]) -> Dict[str, Any]:
    """Formatea un pod K3s para la tabla de recursos."""
    return {
        "name": pod["name"],
        "app": pod["app"],
        "phase": pod["phase"],
        "ready": "Sí" if pod["ready"] else "No",
        "restarts": pod["restarts"],
        "cpu": _fmt_limit(pod.get("cpu_millicores"), pod.get("cpu_limit_millicores"), "m"),
        "memory": _fmt_limit(pod.get("memory_mib"), pod.get("memory_limit_mib"), "Mi"),
        "age": _fmt_age(pod.get("age_seconds")),
    }


def _format_queue_row(queue_info: Dict[str, Any]) -> Dict[str, Any]:
    """Formatea una cola SQS para la tabla de colas."""
    return {
        "name": queue_info["name"],
        "status": _queue_status_label(queue_info),
        "visible": queue_info.get("visible", 0),
        "in_flight": queue_info.get("in_flight", 0),
        "delayed": queue_info.get("delayed", 0),
    }


def _format_domain_row(policy: Any) -> Dict[str, Any]:
    """Formatea una política de dominio para la tabla de gobernanza."""
    return {
        "domain": policy.domain,
        "use_proxy": "Sí (Proxy)" if policy.default_use_proxy else "No (Directo 0€)",
        "hard_rl": policy.hard_rate_limit if policy.hard_rate_limit is not None else "-",
        "def_rl": policy.default_rate_limit if policy.default_rate_limit is not None else "-",
        "robots": "Sí" if policy.default_respect_robots_txt else "No",
    }


def _build_header(ui: Any, state: Dict[str, Any], dark: Any) -> Dict[str, Any]:
    """Construye la barra superior del dashboard."""
    with ui.header(elevated=True).classes("items-center justify-between bg-slate-900 px-4 py-2"):
        with ui.row().classes("items-center gap-3"):
            ui.icon("hub", size="md").classes("text-sky-400")
            ui.label("WebScrapingDistributed — Monitor").classes("text-lg font-bold tracking-wide")
            last_update_lbl = ui.label("Actualizando...").classes(f"{CLS_MUTED_XS} ml-2")

        with ui.row().classes("items-center gap-2"):
            auto_switch = ui.switch("Auto 5s", value=True).props(PROPS_DENSE_SKY)
            auto_switch.on_value_change(lambda e: state.__setitem__("auto_refresh", bool(e.value)))
            refresh_btn = ui.button("Refrescar", icon="refresh").props("dense outline color=sky")
            ui.button(icon="dark_mode", on_click=dark.toggle).props("dense flat round color=white")

    return {"last_update_lbl": last_update_lbl, "refresh_btn": refresh_btn}


def _build_run_dialog(ui: Any, state: Dict[str, Any]) -> Callable[[str], None]:
    """Construye el diálogo modal de detalle de un run y devuelve la función para abrirlo."""
    with ui.dialog() as run_dialog, ui.card().classes("w-full max-w-4xl"):
        with ui.row().classes("w-full items-center justify-between"):
            dialog_title = ui.label("Detalle del Run").classes("text-lg font-bold")
            ui.button(icon="close", on_click=run_dialog.close).props("flat round dense")
        dialog_meta = ui.label("").classes(CLS_MUTED_XS)
        ui.separator()
        with ui.row().classes("w-full gap-4"):
            with ui.column().classes("flex-1"):
                ui.label("Resumen de errores").classes("font-semibold text-sm")
                dialog_errors_summary = ui.code("{}", language="json").classes(CLS_CODE_BOX)
            with ui.column().classes("flex-1"):
                ui.label("Archivos Parquet generados").classes("font-semibold text-sm")
                dialog_parquet = ui.code("[]", language="json").classes(CLS_CODE_BOX)
        ui.label("Tareas fallidas (failed_tasks_details)").classes("font-semibold text-sm mt-2")
        dialog_failed_tasks = ui.code("[]", language="json").classes("w-full max-h-56 overflow-auto")
        ui.label("Contexto JSON").classes("font-semibold text-sm mt-2")
        dialog_context = ui.code("{}", language="json").classes(CLS_CODE_BOX)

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

    return open_run_detail


def _build_kpi_card(ui: Any, title: str, initial_val: str, color_cls: str, initial_sub: str) -> tuple[Any, Any]:
    with ui.card().classes("p-3"):
        ui.label(title).classes(CLS_MUTED_XS)
        val_lbl = ui.label(initial_val).classes(f"text-2xl font-bold {color_cls}")
        sub_lbl = ui.label(initial_sub).classes(CLS_MUTED_XS)
    return val_lbl, sub_lbl


def _build_overview_tab(ui: Any, open_run_detail: Callable[[str], None]) -> Dict[str, Any]:
    """Construye la pestaña Overview con KPIs, salud de infra, nodo VPS y últimos runs."""
    with ui.row().classes("w-full grid grid-cols-2 md:grid-cols-3 lg:grid-cols-6 gap-3"):
        kpi_active_runs, kpi_total_runs = _build_kpi_card(ui, "Runs Activos", "0", "text-sky-400", "Total: 0")
        kpi_tasks_today, kpi_success_rate = _build_kpi_card(ui, "Tareas Hoy", "0", "text-emerald-400", "Éxito: 100%")
        kpi_sqs_visible, kpi_sqs_inflight = _build_kpi_card(ui, "Colas SQS", "0", "text-amber-400", "En vuelo: 0")
        kpi_workers, kpi_workers_sub = _build_kpi_card(ui, "Workers Activos", "0S / 0D", "text-violet-400", "Static / Dynamic")
        kpi_proxy_used, kpi_proxy_budget = _build_kpi_card(ui, "Tráfico Proxy", "0 MB", "text-rose-400", "0% del presupuesto")
        kpi_rows_today, kpi_policies = _build_kpi_card(ui, "Filas Parquet Hoy", "0", "text-cyan-400", "Políticas: 0")

    with ui.row().classes(f"{CLS_GRID_2} mt-2"):
        with ui.card().classes("p-4"):
            ui.label("Salud de Infraestructura").classes(CLS_SECTION_TITLE)
            health_row = ui.row().classes("gap-3 flex-wrap")
        with ui.card().classes("p-4"):
            ui.label("Recursos del Nodo VPS (K3s)").classes(CLS_SECTION_TITLE)
            nodes_container = ui.column().classes("w-full gap-2")

    with ui.card().classes(f"{CLS_CARD_FULL} mt-2"):
        ui.label("Últimos 8 Runs").classes(CLS_SECTION_TITLE)
        overview_runs_table = ui.table(
            columns=[
                {"name": "run_id", "label": LBL_RUN_ID, "field": "run_id", "align": "left"},
                {"name": "job_id", "label": LBL_JOB_ID, "field": "job_id", "align": "left"},
                {"name": "mode", "label": "Modo", "field": "mode", "align": "center"},
                {"name": "status", "label": LBL_STATUS, "field": "status", "align": "center"},
                {"name": "progress", "label": "Progreso", "field": "progress", "align": "center"},
                {"name": "failed", "label": "Fallos", "field": "failed", "align": "right"},
                {"name": "duration", "label": "Duración", "field": "duration", "align": "right"},
            ],
            rows=[],
            row_key="run_id",
        ).classes("w-full")
        overview_runs_table.on("rowClick", lambda e: open_run_detail(e.args[1]["run_id"]))

    return {
        "kpi_active_runs": kpi_active_runs,
        "kpi_total_runs": kpi_total_runs,
        "kpi_tasks_today": kpi_tasks_today,
        "kpi_success_rate": kpi_success_rate,
        "kpi_sqs_visible": kpi_sqs_visible,
        "kpi_sqs_inflight": kpi_sqs_inflight,
        "kpi_workers": kpi_workers,
        "kpi_workers_sub": kpi_workers_sub,
        "kpi_proxy_used": kpi_proxy_used,
        "kpi_proxy_budget": kpi_proxy_budget,
        "kpi_rows_today": kpi_rows_today,
        "kpi_policies": kpi_policies,
        "health_row": health_row,
        "nodes_container": nodes_container,
        "overview_runs_table": overview_runs_table,
    }


def _build_runs_tab(ui: Any, open_run_detail: Callable[[str], None]) -> Dict[str, Any]:
    """Construye la pestaña Jobs & Runs con filtros y tabla paginada."""
    with ui.row().classes("w-full items-end gap-3 flex-wrap"):
        job_filter_input = ui.input("Filtrar por job_id").props(f"{PROPS_DENSE_OUTLINED} clearable").classes("w-64")
        status_filter = ui.select(
            options=["ALL", "QUEUED", "RUNNING", "COMPACTING", "COMPACTING_PARTIAL", "COMPLETED", "FAILED"],
            value="ALL",
            label=LBL_STATUS,
        ).props(PROPS_DENSE_OUTLINED).classes("w-48")
        mode_filter = ui.select(
            options=["ALL", "batch", "fast_batch"],
            value="ALL",
            label="Modo",
        ).props(PROPS_DENSE_OUTLINED).classes("w-40")
        search_runs_btn = ui.button("Filtrar", icon="search").props(PROPS_DENSE_SKY)
        runs_total_lbl = ui.label("0 runs").classes(f"{CLS_MUTED_XS} ml-auto")

    runs_table = ui.table(
        columns=[
            {"name": "run_id", "label": LBL_RUN_ID, "field": "run_id", "align": "left", "sortable": True},
            {"name": "job_id", "label": LBL_JOB_ID, "field": "job_id", "align": "left", "sortable": True},
            {"name": "mode", "label": "Modo", "field": "mode", "align": "center"},
            {"name": "status", "label": LBL_STATUS, "field": "status", "align": "center", "sortable": True},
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
    runs_table.on("rowClick", lambda e: open_run_detail(e.args[1]["run_id"]))
    ui.label("Haz clic en cualquier fila para ver errores detallados, archivos Parquet y contexto JSON.").classes(CLS_MUTED_XS)

    return {
        "job_filter_input": job_filter_input,
        "status_filter": status_filter,
        "mode_filter": mode_filter,
        "search_runs_btn": search_runs_btn,
        "runs_total_lbl": runs_total_lbl,
        "runs_table": runs_table,
    }


def _build_cluster_tab(ui: Any) -> Dict[str, Any]:
    """Construye la pestaña Workers, KEDA & SQS."""
    k8s_banner = ui.label("").classes("text-xs text-amber-400")
    with ui.row().classes(CLS_GRID_2):
        with ui.card().classes("p-4"):
            ui.label("Deployments (Réplicas KEDA / K3s)").classes(CLS_SECTION_TITLE)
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
            ui.label("Colas Amazon SQS").classes(CLS_SECTION_TITLE)
            queues_table = ui.table(
                columns=[
                    {"name": "name", "label": "Cola", "field": "name", "align": "left"},
                    {"name": "status", "label": LBL_STATUS, "field": "status", "align": "center"},
                    {"name": "visible", "label": "Visibles", "field": "visible", "align": "right"},
                    {"name": "in_flight", "label": "En vuelo", "field": "in_flight", "align": "right"},
                    {"name": "delayed", "label": "Diferidos", "field": "delayed", "align": "right"},
                ],
                rows=[],
                row_key="name",
            ).classes("w-full")

    with ui.card().classes(CLS_CARD_FULL):
        ui.label("Pods Activos en el Namespace").classes(CLS_SECTION_TITLE)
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

    return {
        "k8s_banner": k8s_banner,
        "deployments_table": deployments_table,
        "queues_table": queues_table,
        "pods_table": pods_table,
    }


def _build_proxy_tab(ui: Any) -> Dict[str, Any]:
    """Construye la pestaña de Tráfico Proxy y comparativa con tráfico directo 0€."""
    with ui.card().classes(CLS_CARD_FULL):
        with ui.row().classes("w-full items-center justify-between"):
            ui.label("Presupuesto de Tráfico Proxy (Solo worker-static)").classes("text-sm font-semibold")
            proxy_budget_lbl = ui.label("0.000 GB (0%)").classes("text-sm font-bold text-sky-400")
        proxy_progress = ui.linear_progress(value=0.0, show_value=False).props("size=16px rounded color=sky")
        proxy_comparison_lbl = ui.label("Proxy: 0 req (0 MB) | Directo 0€: 0 req (0 MB)").classes(f"{CLS_MUTED_XS} mt-1")

    with ui.card().classes(CLS_CARD_FULL):
        ui.label("Consumo Diario vía Proxy (MB — Últimos 30 días)").classes(CLS_SECTION_TITLE)
        daily_chart = ui.echart(
            {
                "tooltip": {"trigger": "axis"},
                "xAxis": {"type": "category", "data": []},
                "yAxis": {"type": "value", "name": "MB"},
                "series": [{"name": "Proxy MB", "type": "bar", "data": [], "itemStyle": {"color": "#38bdf8"}}],
            }
        ).classes("w-full h-64")

    with ui.row().classes(CLS_GRID_3):
        with ui.card().classes("p-4"):
            ui.label("Top Dominios vía Proxy").classes(CLS_SECTION_TITLE)
            proxy_domains_table = ui.table(
                columns=[
                    {"name": "domain", "label": "Dominio", "field": "domain", "align": "left"},
                    {"name": "mb", "label": "MB", "field": "mb", "align": "right"},
                ],
                rows=[],
                row_key="domain",
            ).classes("w-full")

        with ui.card().classes("p-4"):
            ui.label("Top Jobs vía Proxy").classes(CLS_SECTION_TITLE)
            proxy_jobs_table = ui.table(
                columns=[
                    {"name": "job_id", "label": LBL_JOB_ID, "field": "job_id", "align": "left"},
                    {"name": "mb", "label": "MB", "field": "mb", "align": "right"},
                ],
                rows=[],
                row_key="job_id",
            ).classes("w-full")

        with ui.card().classes("p-4"):
            ui.label("Tráfico Directo (0€)").classes(CLS_SECTION_TITLE)
            direct_domains_table = ui.table(
                columns=[
                    {"name": "domain", "label": "Dominio", "field": "domain", "align": "left"},
                    {"name": "mb", "label": "MB", "field": "mb", "align": "right"},
                ],
                rows=[],
                row_key="domain",
            ).classes("w-full")

    return {
        "proxy_budget_lbl": proxy_budget_lbl,
        "proxy_progress": proxy_progress,
        "proxy_comparison_lbl": proxy_comparison_lbl,
        "daily_chart": daily_chart,
        "proxy_domains_table": proxy_domains_table,
        "proxy_jobs_table": proxy_jobs_table,
        "direct_domains_table": direct_domains_table,
    }


def _build_domains_tab(
    ui: Any,
    domain_service: Any,
    on_saved: Callable[[], Awaitable[None]],
) -> Dict[str, Any]:
    """Construye la pestaña de Dominios y caché robots.txt en Redis."""
    with ui.row().classes(CLS_GRID_3):
        with ui.card().classes("p-4 lg:col-span-2"):
            ui.label("Políticas de Dominio Activas (PostgreSQL + L1 RAM)").classes(CLS_SECTION_TITLE)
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
            ui.label("Crear / Actualizar Política").classes(CLS_SECTION_TITLE)
            new_domain_input = ui.input("Dominio (ej. example.com)").props(PROPS_DENSE_OUTLINED).classes("w-full")
            new_use_proxy = ui.switch("Usar Proxy Residencial", value=True).props(PROPS_DENSE_SKY)
            new_respect_robots = ui.switch("Respetar robots.txt", value=True).props("dense color=emerald")
            new_hard_rl = ui.number("Hard Rate Limit (req/s)", value=None, min=0.1, step=0.5).props(
                PROPS_DENSE_OUTLINED
            ).classes("w-full")

            async def save_policy() -> None:
                dom = (new_domain_input.value or "").strip().lower()
                if not dom:
                    ui.notify("Introduce un dominio válido", type="warning")
                    return
                try:
                    rl_val = float(new_hard_rl.value) if new_hard_rl.value else None
                    payload = DomainPolicyCreate(
                        default_use_proxy=bool(new_use_proxy.value),
                        default_respect_robots_txt=bool(new_respect_robots.value),
                        hard_rate_limit=rl_val,
                        default_rate_limit=rl_val,
                    )
                    await domain_service.upsert_policy(dom, payload)
                    ui.notify(f"Política guardada para '{dom}'", type="positive")
                    new_domain_input.set_value("")
                    await on_saved()
                except Exception as exc:
                    ui.notify(f"Error guardando política: {exc}", type="negative")

            ui.button("Guardar Política", icon="save", on_click=save_policy).props(PROPS_DENSE_SKY).classes("w-full mt-2")

    with ui.card().classes(CLS_CARD_FULL):
        ui.label("Dominios con robots.txt Cacheado en Redis (TTL 24h)").classes(CLS_SECTION_TITLE)
        robots_chips_row = ui.row().classes("gap-2 flex-wrap")

    return {"domains_table": domains_table, "robots_chips_row": robots_chips_row}


def _update_overview_widgets(ui: Any, widgets: Dict[str, Any], summary: Dict[str, Any], cluster: Dict[str, Any]) -> None:
    """Actualiza los KPIs, salud de infraestructura y nodos en la pestaña Overview."""
    r_stats = summary.get("runs", {})
    widgets["kpi_active_runs"].set_text(str(r_stats.get("active_runs", 0)))
    widgets["kpi_total_runs"].set_text(f"Total histórico: {r_stats.get('total_runs', 0)}")
    widgets["kpi_tasks_today"].set_text(str(r_stats.get("total_tasks_today", 0)))
    widgets["kpi_success_rate"].set_text(
        f"Éxito: {r_stats.get('success_rate_today', 100.0)}% (Fallos: {r_stats.get('failed_tasks_today', 0)})"
    )

    q_totals = summary.get("queues", {})
    widgets["kpi_sqs_visible"].set_text(str(q_totals.get("visible", 0)))
    widgets["kpi_sqs_inflight"].set_text(f"En vuelo: {q_totals.get('in_flight', 0)}")

    w_stats = summary.get("workers", {})
    widgets["kpi_workers"].set_text(f"{w_stats.get('static_ready', 0)}S / {w_stats.get('dynamic_ready', 0)}D")
    widgets["kpi_workers_sub"].set_text(
        f"Deseados: {w_stats.get('static_desired', 0)}S / {w_stats.get('dynamic_desired', 0)}D"
    )

    p_stats = summary.get("proxy", {})
    widgets["kpi_proxy_used"].set_text(f"{p_stats.get('proxy_mb_total', 0.0):.2f} MB")
    widgets["kpi_proxy_budget"].set_text(
        f"{p_stats.get('budget_used_percent', 0.0)}% de {p_stats.get('budget_gb', 5.0)} GB"
    )
    widgets["kpi_rows_today"].set_text(str(r_stats.get("rows_compacted_today", 0)))
    widgets["kpi_policies"].set_text(f"Políticas: {summary.get('domain_policies_count', 0)}")

    widgets["health_row"].clear()
    with widgets["health_row"]:
        for svc_name, is_ok in summary.get("health", {}).items():
            color = "positive" if is_ok else "negative"
            icon = "check_circle" if is_ok else "error"
            ui.badge(svc_name.upper(), color=color).props(f"icon={icon}").classes("px-3 py-1 text-xs")

    widgets["nodes_container"].clear()
    with widgets["nodes_container"]:
        nodes = cluster.get("nodes", [])
        if not nodes:
            ui.label(cluster.get("reason", "Sin métricas de nodo disponibles")).classes(CLS_MUTED_XS)
            return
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


def _update_cluster_widgets(widgets: Dict[str, Any], cluster: Dict[str, Any], queues_resp: Dict[str, Any]) -> None:
    """Actualiza las tablas de Deployments, Pods y Colas SQS."""
    banner = "" if cluster.get("available") else f"Aviso K8s: {cluster.get('reason', 'No disponible')}"
    widgets["k8s_banner"].set_text(banner)

    widgets["deployments_table"].rows = cluster.get("deployments", [])
    widgets["deployments_table"].update()

    widgets["pods_table"].rows = [_format_pod_row(p) for p in cluster.get("pods", [])]
    widgets["pods_table"].update()

    widgets["queues_table"].rows = [_format_queue_row(q) for q in queues_resp.get("queues", [])]
    widgets["queues_table"].update()


def _update_proxy_widgets(widgets: Dict[str, Any], proxy: Dict[str, Any]) -> None:
    """Actualiza la pestaña de Tráfico Proxy y la gráfica diaria ECharts."""
    used_pct = float(proxy.get("budget_used_percent", 0.0))
    bar_color = _budget_bar_color(used_pct)
    widgets["proxy_progress"].set_value(min(used_pct / 100.0, 1.0))
    widgets["proxy_progress"].props(f"size=16px rounded color={bar_color}")
    widgets["proxy_budget_lbl"].set_text(
        f"{proxy.get('proxy_gb_total', 0.0):.4f} GB / {proxy.get('budget_gb', 5.0):.1f} GB "
        f"({used_pct}% — Quedan {proxy.get('remaining_gb', 0.0):.4f} GB)"
    )
    widgets["proxy_comparison_lbl"].set_text(
        f"Vía Proxy: {proxy.get('proxy_requests_total', 0)} req ({proxy.get('proxy_mb_total', 0.0):.2f} MB)  |  "
        f"Directo 0€: {proxy.get('direct_requests_total', 0)} req ({proxy.get('direct_mb_total', 0.0):.2f} MB)"
    )

    daily_data = proxy.get("daily", [])
    widgets["daily_chart"].options["xAxis"]["data"] = [d["date"] for d in daily_data]
    widgets["daily_chart"].options["series"][0]["data"] = [d["mb"] for d in daily_data]
    widgets["daily_chart"].update()

    widgets["proxy_domains_table"].rows = proxy.get("by_domain", [])
    widgets["proxy_domains_table"].update()
    widgets["proxy_jobs_table"].rows = proxy.get("by_job", [])
    widgets["proxy_jobs_table"].update()
    widgets["direct_domains_table"].rows = proxy.get("direct_by_domain", [])
    widgets["direct_domains_table"].update()


def _update_domains_widgets(ui: Any, widgets: Dict[str, Any], policies: List[Any], robots_domains: List[str]) -> None:
    """Actualiza la tabla de políticas de dominio y chips de robots.txt."""
    widgets["domains_table"].rows = [_format_domain_row(p) for p in policies]
    widgets["domains_table"].update()

    widgets["robots_chips_row"].clear()
    with widgets["robots_chips_row"]:
        if not robots_domains:
            ui.label("Sin dominios robots.txt cacheados en Redis actualmente.").classes(CLS_MUTED_XS)
            return
        for dom in robots_domains:
            ui.chip(dom, icon="verified_user").props("dense outline color=emerald")


def mount_dashboard(app: FastAPI, mount_path: str = "/dashboard") -> None:
    """Registra las páginas de NiceGUI y monta el dashboard sobre la aplicación FastAPI."""
    from nicegui import ui

    @ui.page("/")
    async def dashboard_home() -> None:
        monitor = get_monitor_service()
        domain_service = get_domain_policy_service()

        dark = ui.dark_mode(value=True)
        state: Dict[str, Any] = {"auto_refresh": True, "runs_cache": {}}

        header_w = _build_header(ui, state, dark)
        open_run_detail = _build_run_dialog(ui, state)

        with ui.tabs().classes("w-full bg-slate-800/60 px-2") as tabs:
            tab_overview = ui.tab("Overview", icon="dashboard")
            tab_runs = ui.tab("Jobs & Runs", icon="list_alt")
            tab_cluster = ui.tab("Workers & SQS", icon="memory")
            tab_proxy = ui.tab("Tráfico Proxy", icon="public")
            tab_domains = ui.tab("Dominios & Redis", icon="policy")

        async def _trigger_force_refresh() -> None:
            await refresh_all(force=True)

        with ui.tab_panels(tabs, value=tab_overview).classes("w-full p-4 bg-transparent"):
            with ui.tab_panel(tab_overview).classes("gap-4"):
                overview_w = _build_overview_tab(ui, open_run_detail)
            with ui.tab_panel(tab_runs).classes("gap-4"):
                runs_w = _build_runs_tab(ui, open_run_detail)
            with ui.tab_panel(tab_cluster).classes("gap-4"):
                cluster_w = _build_cluster_tab(ui)
            with ui.tab_panel(tab_proxy).classes("gap-4"):
                proxy_w = _build_proxy_tab(ui)
            with ui.tab_panel(tab_domains).classes("gap-4"):
                domains_w = _build_domains_tab(ui, domain_service, _trigger_force_refresh)

        async def refresh_runs_only() -> None:
            status_val = None if runs_w["status_filter"].value == "ALL" else runs_w["status_filter"].value
            mode_val = None if runs_w["mode_filter"].value == "ALL" else runs_w["mode_filter"].value
            job_val = (runs_w["job_filter_input"].value or "").strip() or None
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
            runs_w["runs_table"].rows = rows
            runs_w["runs_table"].update()
            runs_w["runs_total_lbl"].set_text(f"{runs_resp.get('total', 0)} runs encontrados")
            overview_w["overview_runs_table"].rows = rows[:8]
            overview_w["overview_runs_table"].update()

        async def refresh_all(force: bool = False) -> None:
            try:
                summary = await monitor.get_summary(force_refresh=force)
                cluster = await monitor.get_cluster(force_refresh=force)
                queues_resp = await monitor.get_queues(force_refresh=force)
                proxy = await monitor.get_proxy_usage(force_refresh=force)
                robots_domains = await monitor.get_redis_robots_domains(limit=60)
                await refresh_runs_only()

                _update_overview_widgets(ui, overview_w, summary, cluster)
                _update_cluster_widgets(cluster_w, cluster, queues_resp)
                _update_proxy_widgets(proxy_w, proxy)
                _update_domains_widgets(ui, domains_w, domain_service.list_policies(), robots_domains)

                now_str = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")
                header_w["last_update_lbl"].set_text(f"Actualizado: {now_str}")
            except Exception as exc:
                logger.error(f"Error refrescando dashboard NiceGUI: {exc}")

        header_w["refresh_btn"].on_click(_trigger_force_refresh)
        runs_w["search_runs_btn"].on_click(refresh_runs_only)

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
