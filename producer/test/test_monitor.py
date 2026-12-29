"""Tests unitarios completos para monitorización, K8sMonitorClient, MonitorService y Dashboard NiceGUI."""

from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from dashboard.app import (
    _budget_bar_color,
    _build_cluster_tab,
    _build_domains_tab,
    _build_header,
    _build_overview_tab,
    _build_proxy_tab,
    _build_run_dialog,
    _build_runs_tab,
    _fmt_age,
    _fmt_duration,
    _fmt_limit,
    _format_domain_row,
    _format_pod_row,
    _format_queue_row,
    _format_run_row,
    _queue_status_label,
    _update_cluster_widgets,
    _update_domains_widgets,
    _update_overview_widgets,
    _update_proxy_widgets,
    mount_dashboard,
)
from infrastructure.database.run_repository import (
    PostgresRunRepository,
    RunStateInput,
    build_run_state_from_fields,
)
from infrastructure.k8s.monitor_client import (
    K8sMonitorClient,
    _compute_age_seconds,
    parse_cpu_millicores,
    parse_memory_mib,
)
from infrastructure.task.sqs.adapter import SQSAioBotoAdapter
from scraping.services.domain_policy_service import DomainPolicyService
from scraping.services.monitor_service import MonitorService
from shared import ExecutionMode, RunStatus
from shared.models.domain_policy import DomainPolicy


# ==================== K8sMonitorClient ====================

def test_k8s_unit_parsers():
    assert parse_cpu_millicores(None) == 0.0
    assert parse_cpu_millicores("250m") == 250.0
    assert parse_cpu_millicores("1") == 1000.0
    assert parse_cpu_millicores("500000000n") == 500.0
    assert parse_cpu_millicores("2000u") == 2.0
    assert parse_cpu_millicores("bad") == 0.0

    assert parse_memory_mib(None) == 0.0
    assert parse_memory_mib("256Mi") == 256.0
    assert parse_memory_mib("1Gi") == 1024.0
    assert parse_memory_mib("1024Ki") == 1.0
    assert parse_memory_mib("1048576") == 1.0
    assert parse_memory_mib("bad") == 0.0

    assert _compute_age_seconds(None) is None
    assert _compute_age_seconds("invalid-ts") is None
    assert _compute_age_seconds("2025-01-01T00:00:00Z") >= 0


@pytest.mark.asyncio
async def test_k8s_monitor_client_graceful_outside_cluster(tmp_path: Path):
    client = K8sMonitorClient(
        namespace="web-scraping-distributed",
        token_path=tmp_path / "nonexistent-token",
    )
    snap = await client.get_cluster_snapshot()
    assert snap["available"] is False
    assert snap["pods"] == []
    assert snap["deployments"] == []


@pytest.mark.asyncio
async def test_k8s_monitor_client_full_snapshot(tmp_path: Path):
    token_file = tmp_path / "token"
    token_file.write_text("fake-k8s-jwt", encoding="utf-8")

    responses = {
        "/api/v1/namespaces/web-scraping-distributed/pods": {
            "items": [
                {
                    "metadata": {
                        "name": "worker-static-abc",
                        "labels": {"app": "worker-static"},
                        "creationTimestamp": "2026-01-01T00:00:00Z",
                    },
                    "spec": {
                        "nodeName": "node-1",
                        "containers": [{"resources": {"limits": {"cpu": "1000m", "memory": "1Gi"}}}],
                    },
                    "status": {
                        "phase": "Running",
                        "containerStatuses": [{"ready": True, "restartCount": 1}],
                    },
                }
            ]
        },
        "/apis/apps/v1/namespaces/web-scraping-distributed/deployments": {
            "items": [
                {
                    "metadata": {"name": "worker-static"},
                    "spec": {"replicas": 2},
                    "status": {"readyReplicas": 2, "availableReplicas": 2, "updatedReplicas": 2},
                }
            ]
        },
        "/apis/metrics.k8s.io/v1beta1/namespaces/web-scraping-distributed/pods": {
            "items": [
                {
                    "metadata": {"name": "worker-static-abc"},
                    "containers": [{"usage": {"cpu": "250m", "memory": "256Mi"}}],
                }
            ]
        },
        "/api/v1/nodes": {
            "items": [
                {
                    "metadata": {"name": "node-1"},
                    "status": {
                        "allocatable": {"cpu": "4", "memory": "8Gi"},
                        "conditions": [{"type": "Ready", "status": "True"}],
                    },
                }
            ]
        },
        "/apis/metrics.k8s.io/v1beta1/nodes": {
            "items": [
                {
                    "metadata": {"name": "node-1"},
                    "usage": {"cpu": "1000m", "memory": "4Gi"},
                }
            ]
        },
    }

    class _FakeResp:
        def __init__(self, status_code: int, payload=None):
            self.status_code = status_code
            self._payload = payload

        def json(self):
            return self._payload

    class _FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def get(self, url: str):
            for suffix, payload in responses.items():
                if url.endswith(suffix):
                    return _FakeResp(200, payload)
            return _FakeResp(404)

    with patch("infrastructure.k8s.monitor_client.httpx.AsyncClient", _FakeAsyncClient):
        client = K8sMonitorClient(
            namespace="web-scraping-distributed",
            token_path=token_file,
            ca_path=tmp_path / "missing-ca",
        )
        snap = await client.get_cluster_snapshot()

    assert snap["available"] is True
    assert snap["metrics_server_available"] is True
    assert len(snap["deployments"]) == 1
    assert snap["deployments"][0]["ready"] == 2
    assert len(snap["pods"]) == 1
    assert snap["pods"][0]["cpu_millicores"] == 250.0
    assert snap["pods"][0]["memory_mib"] == 256.0
    assert snap["pods"][0]["restarts"] == 1
    assert len(snap["nodes"]) == 1
    assert snap["nodes"][0]["cpu_percent"] == 25.0
    assert snap["nodes"][0]["memory_percent"] == 50.0


@pytest.mark.asyncio
async def test_k8s_monitor_client_api_denied(tmp_path: Path):
    token_file = tmp_path / "token"
    token_file.write_text("fake-k8s-jwt", encoding="utf-8")

    class _DeniedAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def get(self, url: str):
            raise RuntimeError("Forbidden")

    with patch("infrastructure.k8s.monitor_client.httpx.AsyncClient", _DeniedAsyncClient):
        client = K8sMonitorClient(namespace="ns", token_path=token_file, ca_path=tmp_path / "no-ca")
        snap = await client.get_cluster_snapshot()

    assert snap["available"] is False


# ==================== MonitorService + SQS + RunRepo ====================

class _FakeRedisPipeline:
    def __init__(self, results):
        self._results = results

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        return None

    def get(self, *args, **kwargs):
        return self

    def hgetall(self, *args, **kwargs):
        return self

    async def execute(self):
        return self._results


@pytest.mark.asyncio
async def test_monitor_service_summary_runs_and_proxy_usage():
    run_repo = PostgresRunRepository(pool=None)
    run_1 = build_run_state_from_fields(
        RunStateInput(
            run_id="run-001",
            job_id="job-alpha",
            execution_mode=ExecutionMode.BATCH,
            status=RunStatus.RUNNING,
            total_tasks=10,
            succeeded=6,
            failed=1,
            created_at=datetime.now(timezone.utc),
        )
    )
    run_2 = build_run_state_from_fields(
        RunStateInput(
            run_id="run-002",
            job_id="job-beta",
            execution_mode=ExecutionMode.FAST_BATCH,
            status=RunStatus.COMPLETED,
            total_tasks=5,
            succeeded=5,
            failed=0,
            created_at=datetime.now(timezone.utc),
            total_rows_compacted=42,
        )
    )
    await run_repo.create_run(run_1)
    await run_repo.create_run(run_2)

    domain_service = DomainPolicyService(repository=None)
    db_manager = MagicMock()
    db_manager.pool = None

    k8s_client = MagicMock()
    k8s_client.get_cluster_snapshot = AsyncMock(
        return_value={
            "available": True,
            "namespace": "web-scraping-distributed",
            "deployments": [
                {"name": "worker-static", "desired": 2, "ready": 2, "available": 2},
                {"name": "worker-dynamic", "desired": 0, "ready": 0, "available": 0},
            ],
            "pods": [],
            "nodes": [],
        }
    )

    sqs_static = MagicMock()
    sqs_static.get_queue_metrics = AsyncMock(
        return_value={"available": True, "visible": 12, "in_flight": 3, "delayed": 0}
    )

    async def _fake_scan_iter(*args, **kwargs):
        for k in ["robots:sec.gov", "robots:example.com"]:
            yield k

    redis_mock = MagicMock()
    redis_mock.ping = AsyncMock(return_value=True)
    redis_mock.scan_iter = _fake_scan_iter
    redis_mock.pipeline.return_value = _FakeRedisPipeline(
        [
            str(1024 * 1024 * 10),
            "25",
            str(1024 * 1024 * 50),
            "100",
            {"2026-12-29": str(1024 * 1024 * 10)},
            {"2026-12-29": "25"},
            {"target.com": str(1024 * 1024 * 10)},
            {"job-alpha": str(1024 * 1024 * 10)},
            {"sec.gov": str(1024 * 1024 * 50)},
        ]
    )

    svc = MonitorService(
        run_repository=run_repo,
        domain_policy_service=domain_service,
        db_manager=db_manager,
        k8s_client=k8s_client,
        sqs_adapters={"static": sqs_static, "dynamic": None},
        cache_ttl_seconds=10.0,
        proxy_budget_gb=5.0,
        redis_client=redis_mock,
    )

    summary = await svc.get_summary()
    assert summary["runs"]["active_runs"] == 1
    assert summary["runs"]["total_runs"] == 2
    assert summary["workers"]["static_ready"] == 2
    assert summary["workers"]["dynamic_ready"] == 0
    assert summary["queues"]["visible"] == 12
    assert summary["proxy"]["proxy_mb_total"] == 10.0
    assert summary["health"]["redis"] is True

    # Verificar caché TTL
    await svc.get_cluster()
    assert k8s_client.get_cluster_snapshot.await_count == 1

    # Verificar robots scan
    robots = await svc.get_redis_robots_domains(limit=10)
    assert robots == ["example.com", "sec.gov"]

    # Verificar filtros en get_runs
    filtered = await svc.get_runs(status="COMPLETED", job_id="beta", execution_mode="fast_batch")
    assert filtered["total"] == 1
    assert filtered["runs"][0]["run_id"] == "run-002"

    # Verificar degradación ante error de Redis en get_proxy_usage
    redis_mock.pipeline.side_effect = ConnectionError("Redis down")
    err_proxy = await svc.get_proxy_usage(force_refresh=True)
    assert err_proxy["available"] is False
    assert err_proxy["remaining_gb"] == 5.0

    await svc.close()


@pytest.mark.asyncio
async def test_sqs_adapter_get_queue_metrics():
    adapter = SQSAioBotoAdapter(endpoint_url="http://localhost:4566", queue_url="http://q/static")
    fake_client = MagicMock()
    fake_client.get_queue_attributes = AsyncMock(
        return_value={
            "Attributes": {
                "ApproximateNumberOfMessages": "7",
                "ApproximateNumberOfMessagesNotVisible": "2",
                "ApproximateNumberOfMessagesDelayed": "1",
            }
        }
    )
    adapter._client = fake_client

    metrics = await adapter.get_queue_metrics()
    assert metrics["available"] is True
    assert metrics["visible"] == 7
    assert metrics["in_flight"] == 2
    assert metrics["delayed"] == 1

    fake_client.get_queue_attributes = AsyncMock(side_effect=RuntimeError("SQS timeout"))
    err_metrics = await adapter.get_queue_metrics()
    assert err_metrics["available"] is False


@pytest.mark.asyncio
async def test_postgres_run_repository_sql_paths():
    now = datetime.now(timezone.utc)
    fake_row = {
        "run_id": "run-sql-1",
        "job_id": "job-sql",
        "execution_mode": "batch",
        "status": "COMPLETED",
        "total_tasks": 4,
        "succeeded_tasks": 4,
        "failed_tasks": 0,
        "created_at": now,
        "started_at": now,
        "scraping_completed_at": now,
        "compacted_at": now,
        "deadline_at": None,
        "raw_bucket": "raw",
        "raw_prefix": "p",
        "target_bucket": "target",
        "compacted_prefix": "c",
        "parquet_files": "[]",
        "total_rows_compacted": 20,
        "error_summary": "{}",
        "failed_tasks_details": "[]",
        "context": "{}",
    }
    stats_row = {
        "total_runs": 5,
        "active_runs": 1,
        "runs_today": 2,
        "total_tasks_today": 20,
        "succeeded_tasks_today": 18,
        "failed_tasks_today": 2,
        "rows_compacted_today": 100,
    }

    fake_conn = MagicMock()
    fake_conn.fetchval = AsyncMock(return_value=1)
    fake_conn.fetch = AsyncMock(return_value=[fake_row])
    fake_conn.fetchrow = AsyncMock(return_value=stats_row)

    class _AcquireCtx:
        async def __aenter__(self):
            return fake_conn

        async def __aexit__(self, *args):
            return None

    fake_pool = MagicMock()
    fake_pool.acquire.return_value = _AcquireCtx()

    repo = PostgresRunRepository(pool=fake_pool)
    runs, total = await repo.list_recent_runs(status="COMPLETED", job_id="sql", execution_mode="batch")
    assert total == 1
    assert runs[0].run_id == "run-sql-1"

    stats = await repo.get_runs_summary_stats()
    assert stats["total_runs"] == 5
    assert stats["success_rate_today"] == 90.0


def test_monitor_endpoints_http():
    from main import app
    from dependencies.dependencies import get_monitor_service

    fake_svc = MagicMock()
    fake_svc.get_summary = AsyncMock(return_value={"runs": {"active_runs": 1}})
    fake_svc.get_runs = AsyncMock(return_value={"total": 0, "limit": 50, "offset": 0, "runs": []})
    fake_svc.get_cluster = AsyncMock(return_value={"available": False, "pods": [], "deployments": [], "nodes": []})
    fake_svc.get_queues = AsyncMock(return_value={"queues": [], "totals": {"visible": 0, "in_flight": 0, "delayed": 0}})
    fake_svc.get_proxy_usage = AsyncMock(return_value={"available": True, "budget_gb": 5.0, "proxy_mb_total": 0.0})

    app.dependency_overrides[get_monitor_service] = lambda: fake_svc
    try:
        client = TestClient(app)
        assert client.get("/v1/monitor/summary").status_code == 200
        assert client.get("/v1/monitor/runs").status_code == 200
        assert client.get("/v1/monitor/cluster").status_code == 200
        assert client.get("/v1/monitor/queues").status_code == 200
        assert client.get("/v1/monitor/proxy-usage").status_code == 200
    finally:
        app.dependency_overrides.clear()


# ==================== Dashboard Helpers & UI Builders ====================

def test_dashboard_formatting_helpers():
    assert _fmt_age(None) == "-"
    assert _fmt_age(45) == "45s"
    assert _fmt_age(125) == "2m"
    assert _fmt_age(3700) == "1h 1m"
    assert _fmt_age(90000) == "1d 1h"

    assert _fmt_duration(None) == "-"
    assert _fmt_duration(12.34) == "12.3s"
    assert _fmt_duration(125.0) == "2m 5s"

    assert _fmt_limit(120.5, 500.0, "m") == "120.5m / 500m"
    assert _fmt_limit(None, None, "Mi") == "-"

    assert _budget_bar_color(10.0) == "sky"
    assert _budget_bar_color(70.0) == "warning"
    assert _budget_bar_color(90.0) == "negative"

    assert _queue_status_label({"available": True, "configured": True}) == "OK"
    assert _queue_status_label({"available": False, "configured": False}) == "No config."
    assert _queue_status_label({"available": False, "configured": True}) == "Error"

    run_row = _format_run_row(
        {
            "run_id": "r1",
            "job_id": "j1",
            "execution_mode": "batch",
            "status": "COMPLETED",
            "progress": {"succeeded": 9, "total_tasks": 10, "success_rate": 0.9, "failed": 1},
            "timing": {"created_at": "2026-12-29T10:00:00+00:00", "elapsed_seconds": 15.2},
            "storage": {"total_rows_compacted": 55},
        }
    )
    assert run_row["progress"] == "9/10"
    assert run_row["success_pct"] == "90.0%"

    pod_row = _format_pod_row(
        {
            "name": "p1",
            "app": "worker-static",
            "phase": "Running",
            "ready": True,
            "restarts": 0,
            "cpu_millicores": 50.0,
            "cpu_limit_millicores": 1000.0,
            "memory_mib": 120.0,
            "memory_limit_mib": 1024.0,
            "age_seconds": 120,
        }
    )
    assert pod_row["ready"] == "Sí"
    assert pod_row["age"] == "2m"

    q_row = _format_queue_row({"name": "static", "available": True, "visible": 3, "in_flight": 1, "delayed": 0})
    assert q_row["status"] == "OK"

    d_row = _format_domain_row(DomainPolicy(domain="sec.gov", default_use_proxy=False, hard_rate_limit=10.0))
    assert d_row["use_proxy"] == "No (Directo 0€)"


class _FakeUIElement:
    def __init__(self, value=None):
        self.value = value
        self.rows = []
        self.options = {"xAxis": {"data": []}, "series": [{"data": []}]}
        self.text = ""
        self.content = ""
        self.opened = False
        self._callbacks = {}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def classes(self, *args, **kwargs):
        return self

    def props(self, *args, **kwargs):
        return self

    def set_text(self, val):
        self.text = val

    def set_content(self, val):
        self.content = val

    def set_value(self, val):
        self.value = val

    def update(self):
        return None

    def clear(self):
        return None

    def open(self):
        self.opened = True

    def close(self):
        self.opened = False

    def toggle(self):
        return None

    def on(self, event, cb):
        self._callbacks[event] = cb

    def on_click(self, cb):
        self._callbacks["click"] = cb

    def on_value_change(self, cb):
        self._callbacks["change"] = cb


class _FakeUI:
    def __init__(self):
        self.notifications = []
        self.page_fn = None

    def __getattr__(self, name):
        def _factory(*args, **kwargs):
            return _FakeUIElement(value=kwargs.get("value"))

        return _factory

    def notify(self, msg, **kwargs):
        self.notifications.append((msg, kwargs))

    def page(self, path):
        def _decorator(fn):
            self.page_fn = fn
            return fn

        return _decorator

    def run_with(self, *args, **kwargs):
        return None

    def timer(self, interval, cb):
        self.timer_cb = cb
        return _FakeUIElement()


@pytest.mark.asyncio
async def test_dashboard_builders_and_updaters():
    fake_ui = _FakeUI()
    state = {
        "auto_refresh": True,
        "runs_cache": {
            "r1": {
                "run_id": "r1",
                "job_id": "j1",
                "execution_mode": "batch",
                "status": "COMPLETED",
                "progress": {"succeeded": 1, "total_tasks": 1, "failed": 0},
                "timing": {"elapsed_seconds": 3.0},
                "errors": {"by_category": {}, "failed_tasks": []},
                "storage": {"parquet_files": ["a.parquet"]},
                "context": {"k": "v"},
            }
        },
    }
    dark = MagicMock()
    _build_header(fake_ui, state, dark)
    open_detail = _build_run_dialog(fake_ui, state)
    open_detail("r1")
    open_detail("missing-id")
    assert any("no encontrado" in n[0] for n in fake_ui.notifications)

    overview_w = _build_overview_tab(fake_ui, open_detail)
    _build_runs_tab(fake_ui, open_detail)
    cluster_w = _build_cluster_tab(fake_ui)
    proxy_w = _build_proxy_tab(fake_ui)

    domain_svc = DomainPolicyService(repository=None)
    domains_w = _build_domains_tab(fake_ui, domain_svc, AsyncMock())

    summary = {
        "runs": {"active_runs": 1, "total_runs": 3, "total_tasks_today": 10, "success_rate_today": 90.0, "failed_tasks_today": 1, "rows_compacted_today": 50},
        "queues": {"visible": 4, "in_flight": 1},
        "workers": {"static_ready": 1, "static_desired": 1, "dynamic_ready": 0, "dynamic_desired": 0},
        "proxy": {"proxy_mb_total": 12.5, "budget_used_percent": 0.25, "budget_gb": 5.0},
        "domain_policies_count": 2,
        "health": {"postgres": True, "redis": True, "k8s_api": True, "sqs": False},
    }
    cluster = {
        "available": True,
        "deployments": [{"name": "worker-static", "ready": 1, "desired": 1, "available": 1}],
        "pods": [{"name": "p1", "app": "worker-static", "phase": "Running", "ready": True, "restarts": 0, "cpu_millicores": 10.0, "cpu_limit_millicores": 1000.0, "memory_mib": 100.0, "memory_limit_mib": 1024.0, "age_seconds": 60}],
        "nodes": [{"name": "vps-1", "cpu_percent": 20.0, "cpu_millicores": 800.0, "memory_percent": 80.0, "memory_mib": 6400.0, "memory_capacity_mib": 8000.0}],
    }
    queues_resp = {"queues": [{"name": "static", "available": True, "configured": True, "visible": 4, "in_flight": 1, "delayed": 0}]}
    proxy = {
        "budget_used_percent": 70.0,
        "proxy_gb_total": 3.5,
        "budget_gb": 5.0,
        "remaining_gb": 1.5,
        "proxy_requests_total": 100,
        "proxy_mb_total": 3584.0,
        "direct_requests_total": 200,
        "direct_mb_total": 500.0,
        "daily": [{"date": "2026-12-29", "mb": 12.5}],
        "by_domain": [{"domain": "a.com", "mb": 12.5}],
        "by_job": [{"job_id": "j1", "mb": 12.5}],
        "direct_by_domain": [{"domain": "sec.gov", "mb": 500.0}],
    }

    _update_overview_widgets(fake_ui, overview_w, summary, cluster)
    _update_cluster_widgets(cluster_w, cluster, queues_resp)
    _update_proxy_widgets(proxy_w, proxy)
    _update_domains_widgets(fake_ui, domains_w, domain_svc.list_policies(), ["sec.gov"])
    _update_domains_widgets(fake_ui, domains_w, domain_svc.list_policies(), [])

    assert overview_w["kpi_active_runs"].text == "1"
    assert len(cluster_w["pods_table"].rows) == 1
    assert proxy_w["daily_chart"].options["xAxis"]["data"] == ["2026-12-29"]


@pytest.mark.asyncio
async def test_mount_dashboard_executes_page():
    fake_ui = _FakeUI()
    fake_monitor = MagicMock()
    fake_monitor.get_summary = AsyncMock(return_value={"runs": {}, "queues": {}, "workers": {}, "proxy": {}, "health": {}})
    fake_monitor.get_cluster = AsyncMock(return_value={"available": False, "reason": "local", "deployments": [], "pods": [], "nodes": []})
    fake_monitor.get_queues = AsyncMock(return_value={"queues": []})
    fake_monitor.get_proxy_usage = AsyncMock(return_value={"budget_used_percent": 0.0, "daily": [], "by_domain": [], "by_job": [], "direct_by_domain": []})
    fake_monitor.get_redis_robots_domains = AsyncMock(return_value=[])
    fake_monitor.get_runs = AsyncMock(return_value={"total": 0, "runs": []})

    fake_domain_svc = DomainPolicyService(repository=None)

    with patch.dict("sys.modules", {"nicegui": MagicMock(ui=fake_ui)}), \
         patch("dashboard.app.get_monitor_service", return_value=fake_monitor), \
         patch("dashboard.app.get_domain_policy_service", return_value=fake_domain_svc):
        mount_dashboard(FastAPI(), mount_path="/dashboard")
        assert fake_ui.page_fn is not None
        await fake_ui.page_fn()
        await fake_ui.timer_cb()


@pytest.mark.asyncio
async def test_monitor_service_merges_live_redis_state_for_non_terminal_runs():
    run_repo = PostgresRunRepository(pool=None)
    queued_run = build_run_state_from_fields(
        RunStateInput(
            run_id="run-live-1",
            job_id="sec-8k",
            execution_mode=ExecutionMode.BATCH,
            status=RunStatus.QUEUED,
            total_tasks=13,
            succeeded=0,
            failed=0,
            created_at=datetime.now(timezone.utc),
        )
    )
    await run_repo.create_run(queued_run)

    completed_run = build_run_state_from_fields(
        RunStateInput(
            run_id="run-live-1",
            job_id="sec-8k",
            execution_mode=ExecutionMode.BATCH,
            status=RunStatus.COMPLETED,
            total_tasks=13,
            succeeded=13,
            failed=0,
            created_at=queued_run.timing.created_at,
        )
    )

    fake_tracker = MagicMock()

    async def _fake_sync(run):
        await run_repo.update_run_state(completed_run)
        return completed_run

    fake_tracker.sync_run_with_redis = AsyncMock(side_effect=_fake_sync)

    k8s_client = MagicMock()
    k8s_client.get_cluster_snapshot = AsyncMock(
        return_value={"available": False, "deployments": [], "pods": [], "nodes": []}
    )
    redis_mock = MagicMock()
    redis_mock.ping = AsyncMock(return_value=True)
    redis_mock.pipeline.side_effect = ConnectionError("skip")

    svc = MonitorService(
        run_repository=run_repo,
        domain_policy_service=DomainPolicyService(repository=None),
        db_manager=MagicMock(pool=None),
        k8s_client=k8s_client,
        sqs_adapters={},
        redis_client=redis_mock,
        run_tracking_service=fake_tracker,
    )

    runs_resp = await svc.get_runs()
    assert runs_resp["runs"][0]["status"] == "COMPLETED"
    assert runs_resp["runs"][0]["progress"]["succeeded"] == 13
    assert runs_resp["runs"][0]["progress"]["success_rate"] == 1.0

    summary = await svc.get_summary(force_refresh=True)
    assert summary["runs"]["active_runs"] == 0
    assert summary["runs"]["succeeded_tasks_today"] == 13

