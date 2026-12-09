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
