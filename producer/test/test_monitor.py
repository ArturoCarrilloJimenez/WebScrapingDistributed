"""Tests unitarios para el sistema de monitorización (/v1/monitor/*, K8sMonitorClient y MonitorService)."""

from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from infrastructure.database.run_repository import PostgresRunRepository, RunStateInput, build_run_state_from_fields
from infrastructure.k8s.monitor_client import K8sMonitorClient, parse_cpu_millicores, parse_memory_mib
from scraping.services.domain_policy_service import DomainPolicyService
from scraping.services.monitor_service import MonitorService
from shared import ExecutionMode, RunStatus

pytestmark = pytest.mark.asyncio


def test_k8s_unit_parsers():
    assert parse_cpu_millicores("250m") == 250.0
    assert parse_cpu_millicores("1") == 1000.0
    assert parse_cpu_millicores("500000000n") == 500.0
    assert parse_memory_mib("256Mi") == 256.0
    assert parse_memory_mib("1Gi") == 1024.0
    assert parse_memory_mib("1024Ki") == 1.0


async def test_k8s_monitor_client_graceful_outside_cluster(tmp_path: Path):
    client = K8sMonitorClient(
        namespace="web-scraping-distributed",
        token_path=tmp_path / "nonexistent-token",
    )
    snap = await client.get_cluster_snapshot()
    assert snap["available"] is False
    assert snap["pods"] == []
    assert snap["deployments"] == []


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

    redis_mock = MagicMock()
    redis_mock.ping = AsyncMock(return_value=True)
    redis_mock.pipeline.return_value = _FakeRedisPipeline(
        [
            str(1024 * 1024 * 10),  # 10 MB proxy
            "25",
            str(1024 * 1024 * 50),  # 50 MB direct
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

    # Verificar caché TTL (segunda llamada no debe volver a llamar a K8s)
    await svc.get_cluster()
    assert k8s_client.get_cluster_snapshot.await_count == 1

    # Verificar filtros en get_runs
    filtered = await svc.get_runs(status="COMPLETED", job_id="beta")
    assert filtered["total"] == 1
    assert filtered["runs"][0]["run_id"] == "run-002"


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
