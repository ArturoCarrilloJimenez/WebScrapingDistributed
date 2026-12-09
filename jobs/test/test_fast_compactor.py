"""Pruebas de compactación rápida selectiva por run_id y aislamiento respecto al CronJob batch."""

import asyncio
import json
from datetime import datetime, timezone

import pytest

from compact_s3 import (
    _finalize_fast_run_state,
    _get_client,
    _parse_cli_args,
    _process_fast_daemon_item,
    compact_single_run,
    get_list_of_batches,
)
from config.settings import settings
from interfaces.compact_s3 import ParseResult
from shared.models import ExecutionMode, ParserType, RunStatus, ScrapingTask


def _build_jsonl_line(task_id: str, job_id: str, run_id: str | None) -> str:
    task = ScrapingTask(
        task_id=task_id,
        batch_id="batch-1",
        job_id=job_id,
        run_id=run_id,
        execution_mode=ExecutionMode.FAST_BATCH if run_id else ExecutionMode.BATCH,
        url=f"https://example.com/{task_id}",
        parser_type=ParserType.STATIC_CSS,
        parser_config={"selectors": {"title": "h1"}},
        created_at=datetime(2026, 12, 9, 9, 0, 0, tzinfo=timezone.utc),
    )
    return ParseResult(task=task, data={"title": f"Noticia {task_id}"}).model_dump_json()


@pytest.mark.asyncio
async def test_compact_single_run_isolates_run_and_outputs_standard_hive_parquet(s3_mock):
    """compact_single_run compacta SOLO su run_id, deja intactos otros runs y usa Hive estándar."""
    job_id = "bancos-noticias"
    run1_key = f"{settings.s3_prefix_raw_data}/job_id={job_id}/run_id=run-0900/part-1.jsonl"
    run2_key = f"{settings.s3_prefix_raw_data}/job_id={job_id}/run_id=run-1400/part-1.jsonl"
    batch_key = f"{settings.s3_prefix_raw_data}/job_id={job_id}/part-batch.jsonl"

    s3_mock.put_object(
        Bucket="test-bucket",
        Key=run1_key,
        Body=(
            _build_jsonl_line("t-1", job_id, "run-0900")
            + "\n"
            + _build_jsonl_line("t-2", job_id, "run-0900")
            + "\n"
        ).encode("utf-8"),
    )
    s3_mock.put_object(
        Bucket="test-bucket",
        Key=run2_key,
        Body=(_build_jsonl_line("t-3", job_id, "run-1400") + "\n").encode("utf-8"),
    )
    s3_mock.put_object(
        Bucket="test-bucket",
        Key=batch_key,
        Body=(_build_jsonl_line("t-4", job_id, None) + "\n").encode("utf-8"),
    )

    async with _get_client() as client:
        summary = await compact_single_run(
            client,
            client,
            job_id=job_id,
            run_id="run-0900",
            force=True,
            raw_bucket="test-bucket",
            target_bucket="test-bucket",
        )

    assert summary["job_id"] == job_id
    assert summary["run_id"] == "run-0900"
    assert summary["total_rows"] == 2
    assert len(summary["parquet_files"]) == 1
    assert summary["parquet_files"][0].startswith(
        f"{settings.s3_prefix_compacted_data}/job_id={job_id}/year=2026/month=12/day=9/part-0000-"
    )
    assert summary["parquet_files"][0].endswith(".parquet")

    # run-0900 fue purgado tras compactar, pero run-1400 y el batch siguen intactos
    remaining = [
        o["Key"]
        for o in s3_mock.list_objects_v2(
            Bucket="test-bucket", Prefix=f"{settings.s3_prefix_raw_data}/job_id={job_id}/"
        ).get("Contents", [])
    ]
    assert run1_key not in remaining
    assert run2_key in remaining
    assert batch_key in remaining


@pytest.mark.asyncio
async def test_batch_cron_ignores_recent_fast_run_files(s3_mock):
    """El CronJob batch ignora archivos recientes con /run_id= pero sí recoge archivos batch."""
    job_id = "bancos-noticias"
    fast_key = f"{settings.s3_prefix_raw_data}/job_id={job_id}/run_id=run-active/part-1.jsonl"
    batch_key = f"{settings.s3_prefix_raw_data}/job_id={job_id}/part-batch.jsonl"

    s3_mock.put_object(Bucket="test-bucket", Key=fast_key, Body=b"{}\n")
    s3_mock.put_object(Bucket="test-bucket", Key=batch_key, Body=b"{}\n")

    async with _get_client() as client:
        listed = await get_list_of_batches(
            client,
            f"{settings.s3_prefix_raw_data}/job_id={job_id}/",
            asyncio.Semaphore(5),
            bucket_name="test-bucket",
            ignore_active_fast_runs=True,
        )

    listed_keys = [b.key for b in listed.batches]
    assert batch_key in listed_keys
    assert fast_key not in listed_keys


class _MiniRedisPipe:
    def __init__(self, store: dict):
        self._store = store
        self._ops = []

    def hset(self, key: str, mapping: dict):
        self._ops.append(("hset", key, mapping))
        return self

    def expire(self, key: str, ttl: int):
        self._ops.append(("expire", key, ttl))
        return self

    def hgetall(self, key: str):
        self._ops.append(("hgetall", key))
        return self

    def lrange(self, key: str, start: int, end: int):
        self._ops.append(("lrange", key, start, end))
        return self

    async def execute(self):
        out = []
        for op in self._ops:
            if op[0] == "hset":
                self._store.setdefault(op[1], {}).update(op[2])
                out.append(True)
            elif op[0] == "expire":
                out.append(True)
            elif op[0] == "hgetall":
                out.append(dict(self._store.get(op[1], {})))
            elif op[0] == "lrange":
                out.append(list(self._store.get(op[1], [])))
        self._ops.clear()
        return out


class _MiniRedis:
    def __init__(self):
        self.store = {}

    def pipeline(self):
        return _MiniRedisPipe(self.store)


@pytest.mark.asyncio
async def test_finalize_fast_run_state_sets_ready_and_partial_ready():
    """Valida escritura final READY y PARTIAL_READY con rutas Parquet en Redis."""
    fake_redis = _MiniRedis()

    st_ready = await _finalize_fast_run_state(
        run_id="run-1",
        job_id="bancos-noticias",
        partial=False,
        parquet_files=["compacted-data/job_id=bancos-noticias/year=2026/month=12/day=9/p.parquet"],
        total_rows=12,
        redis_client=fake_redis,
        pg_pool=None,
    )
    assert st_ready == RunStatus.READY
    assert fake_redis.store["run:run-1:state"]["status"] == "READY"
    assert json.loads(fake_redis.store["run:run-1:state"]["parquet_files"]) == [
        "compacted-data/job_id=bancos-noticias/year=2026/month=12/day=9/p.parquet"
    ]

    st_partial = await _finalize_fast_run_state(
        run_id="run-2",
        job_id="bancos-noticias",
        partial=True,
        parquet_files=["compacted-data/job_id=bancos-noticias/year=2026/month=12/day=9/p2.parquet"],
        total_rows=7,
        redis_client=fake_redis,
        pg_pool=None,
    )
    assert st_partial == RunStatus.PARTIAL_READY
    assert fake_redis.store["run:run-2:state"]["status"] == "PARTIAL_READY"


class _AsyncCtxMock:
    def __init__(self, conn):
        self._conn = conn

    async def __aenter__(self):
        return self._conn

    async def __aexit__(self, exc_type, exc, tb):
        return False


@pytest.mark.asyncio
async def test_finalize_fast_run_state_updates_postgres_and_handles_failed(s3_mock, monkeypatch):
    """Cubre actualización en PostgreSQL, estado FAILED y flujo de _process_fast_daemon_item."""
    from unittest.mock import AsyncMock, MagicMock

    fake_redis = _MiniRedis()
    fake_redis.store["run:run-pg:state"] = {
        "succeeded": "5",
        "failed": "1",
        "started_at": "2026-12-09T09:00:00+00:00",
        "scraping_completed_at": "2026-12-09T09:00:30+00:00",
    }
    fake_redis.store["run:run-pg:error_counts"] = {"TIMEOUT": "1"}
    fake_redis.store["run:run-pg:failed_tasks"] = ['{"task_id":"t-9","category":"TIMEOUT"}']

    conn = MagicMock()
    conn.execute = AsyncMock()
    pg_pool = MagicMock()
    pg_pool.acquire = MagicMock(return_value=_AsyncCtxMock(conn))

    st_fail = await _finalize_fast_run_state(
        run_id="run-pg",
        job_id="bancos-noticias",
        partial=False,
        parquet_files=[],
        total_rows=0,
        redis_client=fake_redis,
        pg_pool=pg_pool,
        failed_error="S3 boom",
    )
    assert st_fail == RunStatus.FAILED
    conn.execute.assert_awaited_once()

    # _process_fast_daemon_item con run vacío en S3 -> PARTIAL_READY con 0 filas
    monkeypatch.setattr(settings, "fast_compactor_partial_flush_grace_seconds", 0.0)
    async with _get_client() as client:
        await _process_fast_daemon_item(
            client,
            client,
            fake_redis,
            pg_pool,
            json.dumps({"run_id": "run-empty", "job_id": "bancos-noticias", "partial": True}),
        )
    assert fake_redis.store["run:run-empty:state"]["status"] == "PARTIAL_READY"


@pytest.mark.asyncio
async def test_compact_single_run_edge_cases_and_daemon_cancellation(s3_mock, monkeypatch):
    """Cubre force=False, delete_raw=False, run_fast_daemon con CancelledError y run_single_job_cli."""
    from unittest.mock import AsyncMock, MagicMock
    import compact_s3

    job_id = "bancos-edge"
    raw_key = f"{settings.s3_prefix_raw_data}/job_id={job_id}/part-1.jsonl"
    s3_mock.put_object(
        Bucket="test-bucket",
        Key=raw_key,
        Body=(_build_jsonl_line("t-edge", job_id, None) + "\n").encode("utf-8"),
    )

    async with _get_client() as client:
        # force=False sobre archivo pequeño -> omitido
        skipped = await compact_single_run(
            client, client, job_id=job_id, run_id=None, force=False,
            raw_bucket="test-bucket", target_bucket="test-bucket",
        )
        assert skipped["total_rows"] == 0

        # delete_raw_after_compaction=False -> etiqueta compacted=true en vez de borrar
        monkeypatch.setattr(settings, "delete_raw_after_compaction", False)
        tagged = await compact_single_run(
            client, client, job_id=job_id, run_id=None, force=True,
            raw_bucket="test-bucket", target_bucket="test-bucket",
        )
        assert tagged["total_rows"] == 1

    # run_single_job_cli
    await compact_s3.run_single_job_cli(job_id=job_id, run_id=None, force=True)

    # run_fast_daemon: procesa un mensaje y re-lanza CancelledError limpiamente
    fake_redis = MagicMock()
    fake_redis.blpop = AsyncMock(
        side_effect=[
            (
                "compaction:fast:queue",
                json.dumps({"run_id": "run-d1", "job_id": job_id, "partial": False}),
            ),
            asyncio.CancelledError(),
        ]
    )
    fake_redis.pipeline = MagicMock(return_value=_MiniRedisPipe({}))
    fake_redis.aclose = AsyncMock()

    monkeypatch.setattr(compact_s3.aioredis, "Redis", MagicMock(return_value=fake_redis))
    monkeypatch.setattr(
        compact_s3.asyncpg,
        "create_pool",
        AsyncMock(side_effect=ConnectionError("PG disabled in test")),
    )

    with pytest.raises(asyncio.CancelledError):
        await compact_s3.run_fast_daemon()
    fake_redis.aclose.assert_awaited_once()


def test_parse_cli_args_modes(monkeypatch):
    """Valida los modos CLI --fast-daemon y --job-id/--run-id/--force."""
    monkeypatch.setattr("sys.argv", ["compact_s3.py", "--fast-daemon"])
    args_daemon = _parse_cli_args()
    assert args_daemon.fast_daemon is True

    monkeypatch.setattr(
        "sys.argv",
        ["compact_s3.py", "--job-id", "bancos-noticias", "--run-id", "run-1", "--force"],
    )
    args_single = _parse_cli_args()
    assert args_single.job_id == "bancos-noticias"
    assert args_single.run_id == "run-1"
    assert args_single.force is True
