"""Pruebas de arquitectura híbrida Fast-Batch, enrutamiento prioritario y seguimiento de runs."""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from config.settings import settings
from infrastructure.database.run_repository import PostgresRunRepository
from scraping.services.run_tracking_service import RunTrackingService
from shared import ExecutionMode, RunStatus


class FakeRedisPipeline:
    """Pipeline ligero en memoria para validar la sincronización Producer <-> Redis."""

    def __init__(self, store: dict):
        self._store = store
        self._ops = []

    def hset(self, key: str, mapping: dict):
        self._ops.append(("hset", key, mapping))
        return self

    def expire(self, key: str, ttl: int):
        self._ops.append(("expire", key, ttl))
        return self

    def zadd(self, key: str, mapping: dict):
        self._ops.append(("zadd", key, mapping))
        return self

    def hgetall(self, key: str):
        self._ops.append(("hgetall", key))
        return self

    def lrange(self, key: str, start: int, end: int):
        self._ops.append(("lrange", key, start, end))
        return self

    async def execute(self):
        results = []
        for op in self._ops:
            kind = op[0]
            if kind == "hset":
                _, key, mapping = op
                self._store.setdefault(key, {}).update({k: str(v) for k, v in mapping.items()})
                results.append(True)
            elif kind == "expire":
                results.append(True)
            elif kind == "zadd":
                _, key, mapping = op
                self._store.setdefault(key, {}).update(mapping)
                results.append(len(mapping))
            elif kind == "hgetall":
                _, key = op
                val = self._store.get(key, {})
                results.append(dict(val) if isinstance(val, dict) else {})
            elif kind == "lrange":
                _, key, _, _ = op
                val = self._store.get(key, [])
                results.append(list(val) if isinstance(val, list) else [])
        self._ops.clear()
        return results


class FakeRedisClient:
    """Cliente Redis mockeado para pruebas deterministas sin servidor externo."""

    def __init__(self):
        self.store: dict = {}
        self.expire_script_calls = []

    def pipeline(self):
        return FakeRedisPipeline(self.store)

    def register_script(self, script_text: str):
        async def _run(keys, args):
            self.expire_script_calls.append((keys, args))
            state_key, queue_key, zset_key = keys
            run_id, now_iso, payload = args
            self.store.get(zset_key, {}).pop(run_id, None)
            state = self.store.get(state_key)
            if not state:
                return [0, "UNKNOWN", 0, 0, 0]
            if state.get("status") in ("QUEUED", "RUNNING"):
                state["status"] = "COMPACTING_PARTIAL"
                state["scraping_completed_at"] = now_iso
                self.store.setdefault(queue_key, []).append(payload)
                return [
                    1,
                    "COMPACTING_PARTIAL",
                    int(state.get("succeeded", 0)),
                    int(state.get("failed", 0)),
                    int(state.get("total_tasks", 0)),
                ]
            return [0, state.get("status"), 0, 0, 0]

        return _run

    async def zrangebyscore(self, key: str, min_score, max_score):
        zset = self.store.get(key, {})
        return [k for k, v in zset.items() if float(v) <= float(max_score)]

    async def zrem(self, key: str, member: str):
        self.store.get(key, {}).pop(member, None)

    async def aclose(self):
        pass


@pytest.mark.asyncio
async def test_fast_batch_routes_to_priority_queues_and_tracks_run(async_client, sqs_mock):
    """Un POST con execution_mode=fast_batch enruta a colas -fast y habilita GET /runs/{run_id}."""
    payload = {
        "job_id": "bancos-noticias",
        "run_id": "run-bancos-0900",
        "execution_mode": "fast_batch",
        "deadline_seconds": 300,
        "context": {"source": "airflow-0900"},
        "tasks": [
            {
                "url": "https://example.com/santander-news-1",
                "parser_type": "static_css",
                "parser_config": {"selectors": {"title": "h1"}},
                "max_retries": 5,
            },
            {
                "url": "https://example.com/bbva-news-2",
                "parser_type": "dynamic_playwright",
                "parser_config": {"selectors": {"title": "h1"}},
            },
        ],
    }

    resp = await async_client.post("/v1/scraping/tasks", json=payload)
    assert resp.status_code == 202
    body = resp.json()
    assert body["job_id"] == "bancos-noticias"
    assert body["run_id"] == "run-bancos-0900"
    assert body["execution_mode"] == "fast_batch"
    assert body["deadline_at"] is not None

    # Verificar que los mensajes llegaron a las colas prioritarias y NO a las batch
    static_batch_msgs = sqs_mock.receive_message(
        QueueUrl=settings.sqs_queue_url, MaxNumberOfMessages=10
    ).get("Messages", [])
    dynamic_batch_msgs = sqs_mock.receive_message(
        QueueUrl=settings.sqs_queue_url_dynamic, MaxNumberOfMessages=10
    ).get("Messages", [])
    assert len(static_batch_msgs) == 0
    assert len(dynamic_batch_msgs) == 0

    static_fast_msgs = sqs_mock.receive_message(
        QueueUrl=settings.sqs_queue_url_static_fast, MaxNumberOfMessages=10
    ).get("Messages", [])
    dynamic_fast_msgs = sqs_mock.receive_message(
        QueueUrl=settings.sqs_queue_url_dynamic_fast, MaxNumberOfMessages=10
    ).get("Messages", [])
    assert len(static_fast_msgs) == 1
    assert len(dynamic_fast_msgs) == 1

    static_task = json.loads(static_fast_msgs[0]["Body"])
    assert static_task["run_id"] == "run-bancos-0900"
    assert static_task["execution_mode"] == "fast_batch"
    assert static_task["deadline_at"] is not None
    assert static_task["max_retries"] == 2  # Acotado en fast_batch para proteger SLA

    # Verificar GET /v1/scraping/runs/{run_id}
    run_resp = await async_client.get("/v1/scraping/runs/run-bancos-0900")
    assert run_resp.status_code == 200
    run_data = run_resp.json()
    assert run_data["run_id"] == "run-bancos-0900"
    assert run_data["job_id"] == "bancos-noticias"
    assert run_data["status"] == "QUEUED"
    assert run_data["is_terminal"] is False
    assert run_data["progress"]["total_tasks"] == 2
    assert run_data["progress"]["pending"] == 2
    assert run_data["storage"]["raw_prefix"].endswith("job_id=bancos-noticias/run_id=run-bancos-0900/")
    assert run_data["context"]["source"] == "airflow-0900"


@pytest.mark.asyncio
async def test_same_job_id_supports_multiple_runs_and_rejects_duplicate_run_id(async_client, sqs_mock):
    """Un mismo job_id reutilizable (como SEC o bancos) admite múltiples run_ids independientes."""
    base_payload = {
        "job_id": "bancos-noticias",
        "execution_mode": "fast_batch",
        "tasks": [
            {
                "url": "https://example.com/news-a",
                "parser_type": "static_css",
                "parser_config": {"selectors": {"title": "h1"}},
            }
        ],
    }

    r1 = await async_client.post("/v1/scraping/tasks", json={**base_payload, "run_id": "run-0900"})
    r2 = await async_client.post("/v1/scraping/tasks", json={**base_payload, "run_id": "run-1400"})
    assert r1.status_code == 202
    assert r2.status_code == 202

    # Duplicar el mismo run_id debe devolver 409 Conflict
    r_dup = await async_client.post("/v1/scraping/tasks", json={**base_payload, "run_id": "run-0900"})
    assert r_dup.status_code == 409

    # Listar histórico de runs del mismo job_id
    hist = await async_client.get("/v1/scraping/jobs/bancos-noticias/runs")
    assert hist.status_code == 200
    hist_data = hist.json()
    assert hist_data["job_id"] == "bancos-noticias"
    assert hist_data["total"] == 2
    assert {r["run_id"] for r in hist_data["runs"]} == {"run-0900", "run-1400"}


@pytest.mark.asyncio
async def test_run_tracking_service_merges_redis_state_and_expires_deadline():
    """Valida fusión PostgreSQL+Redis y disparo atómico de COMPACTING_PARTIAL al vencer deadline."""
    repo = PostgresRunRepository(pool=None)
    fake_redis = FakeRedisClient()
    tracker = RunTrackingService(repository=repo, redis_client=fake_redis)

    past_deadline = datetime.now(timezone.utc) - timedelta(seconds=5)
    await tracker.initialize_run(
        run_id="run-expired-1",
        job_id="bancos-noticias",
        execution_mode=ExecutionMode.FAST_BATCH,
        total_tasks=10,
        deadline_at=past_deadline,
        context={"bank": "SAN"},
    )

    # Simulamos que workers ya procesaron 8 tareas y 1 error en Redis
    fake_redis.store["run:run-expired-1:state"]["status"] = "RUNNING"
    fake_redis.store["run:run-expired-1:state"]["succeeded"] = "8"
    fake_redis.store["run:run-expired-1:error_counts"] = {"TIMEOUT": "1"}

    expired_count = await tracker.check_and_expire_deadlines()
    assert expired_count == 1
    assert len(fake_redis.store.get("compaction:fast:queue", [])) == 1

    queued_payload = json.loads(fake_redis.store["compaction:fast:queue"][0])
    assert queued_payload == {
        "run_id": "run-expired-1",
        "job_id": "bancos-noticias",
        "partial": True,
    }

    state = await tracker.get_run_state("run-expired-1")
    assert state is not None
    assert state.status == RunStatus.COMPACTING_PARTIAL
    assert state.progress.succeeded == 8
    assert state.progress.pending == 2
    assert state.errors.by_category == {"TIMEOUT": 1}


@pytest.mark.asyncio
async def test_get_run_status_returns_404_for_unknown_run(async_client, sqs_mock):
    """GET /v1/scraping/runs/{run_id} devuelve 404 cuando el run no existe."""
    resp = await async_client.get("/v1/scraping/runs/run-inexistente")
    assert resp.status_code == 404


class _AsyncCtxMock:
    def __init__(self, conn):
        self._conn = conn

    async def __aenter__(self):
        return self._conn

    async def __aexit__(self, exc_type, exc, tb):
        return False


def _make_pg_row(run_id: str = "run-pg-1", status: str = "RUNNING") -> dict:
    now = datetime.now(timezone.utc)
    return {
        "run_id": run_id,
        "job_id": "bancos-noticias",
        "execution_mode": "fast_batch",
        "status": status,
        "total_tasks": 10,
        "succeeded_tasks": 4,
        "failed_tasks": 1,
        "created_at": now,
        "started_at": now,
        "scraping_completed_at": None,
        "compacted_at": None,
        "deadline_at": now + timedelta(minutes=5),
        "raw_bucket": "scraping-data-lake",
        "raw_prefix": f"raw-data/job_id=bancos-noticias/run_id={run_id}/",
        "target_bucket": "scraping-data-lake",
        "compacted_prefix": "compacted-data/job_id=bancos-noticias/",
        "parquet_files": '["compacted-data/p.parquet"]',
        "total_rows_compacted": 4,
        "error_summary": '{"TIMEOUT": 1}',
        "failed_tasks_details": json.dumps(
            [{"task_id": "t-1", "url": "https://x.com", "category": "TIMEOUT", "message": "t/o"}]
        ),
        "context": '{"env": "prod"}',
    }


@pytest.mark.asyncio
async def test_postgres_run_repository_with_mock_pool():
    """Cubre todas las operaciones SQL de PostgresRunRepository con un pool mockeado."""
    import asyncpg
    from infrastructure.database.run_repository import RunStateInput, build_run_state_from_fields

    conn = MagicMock()
    conn.execute = AsyncMock(return_value="UPDATE 1")
    conn.fetchrow = AsyncMock(return_value=_make_pg_row())
    conn.fetch = AsyncMock(return_value=[_make_pg_row()])

    pool = MagicMock()
    pool.acquire = MagicMock(return_value=_AsyncCtxMock(conn))

    repo = PostgresRunRepository(pool=pool)
    await repo.ensure_schema()
    conn.execute.assert_awaited_once()

    sample_run = build_run_state_from_fields(
        RunStateInput(
            run_id="run-pg-1",
            job_id="bancos-noticias",
            execution_mode=ExecutionMode.FAST_BATCH,
            status=RunStatus.QUEUED,
            total_tasks=10,
            succeeded=0,
            failed=0,
            created_at=datetime.now(timezone.utc),
        )
    )
    created = await repo.create_run(sample_run)
    assert created.run_id == "run-pg-1"

    fetched = await repo.get_by_run_id("run-pg-1")
    assert fetched is not None
    assert fetched.storage.parquet_files == ["compacted-data/p.parquet"]
    assert fetched.errors.failed_tasks[0].task_id == "t-1"

    listed = await repo.list_by_job_id("bancos-noticias", limit=5)
    assert len(listed) == 1

    await repo.update_run_state(fetched)
    assert await repo.transition_status_if_active("run-pg-1", RunStatus.COMPACTING_PARTIAL) is True

    expired = await repo.list_expired_fast_runs(datetime.now(timezone.utc))
    assert len(expired) == 1

    # UniqueViolationError debe traducirse en ValueError (HTTP 409)
    conn.execute = AsyncMock(side_effect=asyncpg.UniqueViolationError("duplicate"))
    with pytest.raises(ValueError):
        await repo.create_run(sample_run)


@pytest.mark.asyncio
async def test_run_tracking_service_lazy_deadline_and_redis_fallback():
    """Cubre expiración perezosa en get_run_state, list_job_runs y fallback si Redis falla."""
    repo = PostgresRunRepository(pool=None)
    broken_redis = MagicMock()
    broken_redis.pipeline = MagicMock(side_effect=ConnectionError("Redis offline"))
    broken_redis.register_script = MagicMock(side_effect=ConnectionError("Redis offline"))
    broken_redis.zrangebyscore = AsyncMock(side_effect=ConnectionError("Redis offline"))
    broken_redis.aclose = AsyncMock()

    tracker = RunTrackingService(repository=repo, redis_client=broken_redis)
    past = datetime.now(timezone.utc) - timedelta(seconds=10)
    await tracker.initialize_run(
        run_id="run-lazy-exp",
        job_id="bancos-noticias",
        execution_mode=ExecutionMode.FAST_BATCH,
        total_tasks=5,
        deadline_at=past,
    )

    state = await tracker.get_run_state("run-lazy-exp")
    assert state is not None
    assert state.status == RunStatus.COMPACTING_PARTIAL

    hist = await tracker.list_job_runs("bancos-noticias")
    assert hist.total == 1
    await tracker.close()


@pytest.mark.asyncio
async def test_run_tracking_helpers_and_postgres_error_resilience():
    """Cubre helpers de parseo Redis, limpieza ZSET huérfano y fallos de conexión en Postgres."""
    from scraping.services.run_tracking_service import (
        _parse_iso_dt,
        _resolve_error_summary,
        _resolve_failed_details,
        _resolve_parquet_files,
        _resolve_redis_status,
    )
    from infrastructure.database.run_repository import RunStateInput, build_run_state_from_fields

    assert _parse_iso_dt(None) is None
    assert _parse_iso_dt("not-a-date") is None
    assert _parse_iso_dt("2026-12-09T09:00:00") is not None

    assert _resolve_redis_status(RunStatus.RUNNING, None) == RunStatus.RUNNING
    assert _resolve_redis_status(RunStatus.RUNNING, "INVALID") == RunStatus.RUNNING
    assert _resolve_redis_status(RunStatus.READY, "QUEUED") == RunStatus.READY
    assert _resolve_parquet_files([], "{bad-json") == []
    assert _resolve_error_summary({"A": 1}, {"B": "not-int"}) == {"A": 1}
    assert _resolve_failed_details([], ["{bad-json"]) == []

    # ZSET con run_id inexistente -> se limpia con zrem
    repo = PostgresRunRepository(pool=None)
    fake_redis = FakeRedisClient()
    fake_redis.store["runs:fast:deadlines"] = {"run-ghost": 1.0}
    tracker = RunTrackingService(repository=repo, redis_client=fake_redis)
    assert await tracker.check_and_expire_deadlines() == 0
    assert "run-ghost" not in fake_redis.store["runs:fast:deadlines"]

    # Pool que falla en todas las consultas -> PostgresRunRepository degrada sin romper
    broken_conn = MagicMock()
    broken_conn.execute = AsyncMock(side_effect=RuntimeError("PG down"))
    broken_conn.fetchrow = AsyncMock(side_effect=RuntimeError("PG down"))
    broken_conn.fetch = AsyncMock(side_effect=RuntimeError("PG down"))
    broken_pool = MagicMock()
    broken_pool.acquire = MagicMock(return_value=_AsyncCtxMock(broken_conn))

    pg_repo = PostgresRunRepository(pool=broken_pool)
    await pg_repo.ensure_schema()
    sample = build_run_state_from_fields(
        RunStateInput(
            run_id="run-err",
            job_id="j1",
            execution_mode=ExecutionMode.BATCH,
            status=RunStatus.QUEUED,
            total_tasks=1,
            succeeded=0,
            failed=0,
            created_at=datetime.now(timezone.utc),
        )
    )
    await pg_repo.create_run(sample)
    assert await pg_repo.get_by_run_id("run-err") is not None
    assert await pg_repo.list_by_job_id("j1") == []
    await pg_repo.update_run_state(sample)
    assert await pg_repo.transition_status_if_active("run-err", RunStatus.RUNNING) is False
    assert await pg_repo.list_expired_fast_runs(datetime.now(timezone.utc)) == []
