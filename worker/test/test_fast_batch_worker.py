"""Pruebas unitarias para PrioritySQSConsumer, JobBufferService fast_batch y WorkerController."""

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from infrastructure.task.sqs.priority_consumer import PrioritySQSConsumer
from scraping.controller import WorkerController
from scraping.exceptions import ErrorCategory, ScrapingError
from scraping.interfaces.interfaces import ParseResult
from scraping.services.storage_buffer import JobBufferService
from shared.models import ExecutionMode, ParserType, ScrapingTask


def _make_task(
    task_id: str = "t-1",
    job_id: str = "bancos-noticias",
    run_id: str | None = "run-0900",
    mode: ExecutionMode = ExecutionMode.FAST_BATCH,
    deadline_at: datetime | None = None,
    max_retries: int = 2,
    retry_count: int = 0,
    queue_url: str | None = None,
) -> ScrapingTask:
    ctx = {}
    if queue_url:
        ctx["_sqs_queue_url"] = queue_url
        ctx["_sqs_handle"] = f"handle-{task_id}"
    return ScrapingTask(
        task_id=task_id,
        batch_id="batch-1",
        job_id=job_id,
        run_id=run_id,
        execution_mode=mode,
        deadline_at=deadline_at,
        url=f"https://example.com/{task_id}",
        parser_type=ParserType.STATIC_CSS,
        parser_config={"selectors": {"title": "h1"}},
        max_retries=max_retries,
        retry_count=retry_count,
        context=ctx,
    )


@pytest.mark.asyncio
async def test_priority_consumer_drains_fast_before_batch_and_routes_acks():
    """PrioritySQSConsumer lee primero fast y enruta ACK/heartbeat a la cola exacta de origen."""
    priority_adapter = MagicMock()
    priority_adapter.queue_url = "https://sqs/static-fast"
    batch_adapter = MagicMock()
    batch_adapter.queue_url = "https://sqs/static"

    fast_task = _make_task("fast-1", queue_url=priority_adapter.queue_url)
    batch_task = _make_task("batch-1", mode=ExecutionMode.BATCH, queue_url=batch_adapter.queue_url)

    priority_adapter.fetch = AsyncMock(side_effect=[[fast_task], []])
    batch_adapter.fetch = AsyncMock(return_value=[batch_task])
    priority_adapter.acknowledge_batch = AsyncMock()
    batch_adapter.acknowledge_batch = AsyncMock()
    priority_adapter.heartbeat = AsyncMock()
    batch_adapter.heartbeat = AsyncMock()
    priority_adapter.close = AsyncMock()
    batch_adapter.close = AsyncMock()

    consumer = PrioritySQSConsumer(priority_consumer=priority_adapter, batch_consumer=batch_adapter)

    # 1er ciclo: hay tarea prioritaria -> no consulta batch
    r1 = await consumer.fetch(batch_size=5)
    assert r1 == [fast_task]
    batch_adapter.fetch.assert_not_awaited()

    # 2o ciclo: prioridad vacía -> cae a batch
    r2 = await consumer.fetch(batch_size=5)
    assert r2 == [batch_task]
    batch_adapter.fetch.assert_awaited_once_with(batch_size=5)

    # ACK mixto en lote se separa por cola de origen
    await consumer.acknowledge_batch([fast_task, batch_task])
    priority_adapter.acknowledge_batch.assert_awaited_once_with([fast_task])
    batch_adapter.acknowledge_batch.assert_awaited_once_with([batch_task])

    # Heartbeat enruta a la cola correcta
    await consumer.heartbeat(fast_task, visibility_timeout=10)
    priority_adapter.heartbeat.assert_awaited_once_with(fast_task, visibility_timeout=10)
    batch_adapter.heartbeat.assert_not_awaited()

    await consumer.close()
    priority_adapter.close.assert_awaited_once()
    batch_adapter.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_storage_buffer_fast_batch_isolates_run_prefix_and_reports_after_save():
    """En fast_batch el buffer escribe bajo job_id=.../run_id=... y reporta tras guardar en S3."""
    repo = MagicMock()
    repo.save = AsyncMock()
    repo.close = AsyncMock()

    reporter = MagicMock()
    reporter.report_succeeded_batch = AsyncMock()

    ack_queue: asyncio.Queue = asyncio.Queue()
    buffer_service = JobBufferService(
        repository=repo,
        ack_queue=ack_queue,
        fast_max_records=2,
        fast_max_seconds=2.0,
        run_reporter=reporter,
    )

    t1 = _make_task("t-1", job_id="bancos-noticias", run_id="run-0900")
    t2 = _make_task("t-2", job_id="bancos-noticias", run_id="run-0900")

    await buffer_service.add_record(ParseResult(task=t1, data={"title": "Noticia 1"}))
    await buffer_service.add_record(ParseResult(task=t2, data={"title": "Noticia 2"}))
    await buffer_service.close()

    repo.save.assert_awaited_once()
    saved_key = repo.save.call_args.kwargs["key"]
    assert saved_key.startswith("job_id=bancos-noticias/run_id=run-0900/part-")
    assert saved_key.endswith(".jsonl")

    reporter.report_succeeded_batch.assert_awaited_once()
    reported_tasks = reporter.report_succeeded_batch.call_args.args[0]
    assert [t.task_id for t in reported_tasks] == ["t-1", "t-2"]
    assert ack_queue.qsize() == 2


@pytest.mark.asyncio
async def test_storage_buffer_does_not_report_if_s3_save_fails():
    """Si falla la subida a S3/MinIO, NO se reporta éxito en Redis ni se envía ACK."""
    repo = MagicMock()
    repo.save = AsyncMock(side_effect=RuntimeError("MinIO down"))
    repo.close = AsyncMock()

    reporter = MagicMock()
    reporter.report_succeeded_batch = AsyncMock()

    ack_queue: asyncio.Queue = asyncio.Queue()
    buffer_service = JobBufferService(
        repository=repo,
        ack_queue=ack_queue,
        fast_max_records=1,
        run_reporter=reporter,
    )

    t1 = _make_task("t-fail-s3", run_id="run-fail")
    await buffer_service.add_record(ParseResult(task=t1, data={"title": "X"}))
    await buffer_service.close()

    reporter.report_succeeded_batch.assert_not_awaited()
    assert ack_queue.qsize() == 0


@pytest.mark.asyncio
async def test_controller_discards_expired_fast_task_and_uses_fast_retry_backoff():
    """Valida descarte por deadline_at y backoffs rápidos en modo fast_batch."""
    consumer = MagicMock()
    consumer.heartbeat = AsyncMock()
    parser_factory = MagicMock()
    robots = MagicMock()
    robots.is_allowed = AsyncMock(return_value=(True, "ALLOWED"))
    rate_limiter = MagicMock()
    rate_limiter.acquire = AsyncMock()
    reporter = MagicMock()
    reporter.report_failed_task = AsyncMock()

    controller = WorkerController(
        consumer=consumer,
        parser_factory=parser_factory,
        robots_service=robots,
        rate_limiter=rate_limiter,
        run_reporter=reporter,
    )

    # 1. Tarea ya expirada -> se descarta sin invocar parser
    expired_task = _make_task(
        "t-exp",
        deadline_at=datetime.now(timezone.utc) - timedelta(seconds=10),
    )
    await controller._process_task_wrapper(expired_task)
    parser_factory.get_parser.assert_not_called()
    reporter.report_failed_task.assert_awaited_once()
    assert reporter.report_failed_task.call_args.kwargs["category"] == "DEADLINE_EXCEEDED"
    assert controller.ack_queue.qsize() == 1

    # 2. Error BLOCKED en fast_batch con margen -> backoff corto (10s en vez de 60s)
    active_task = _make_task(
        "t-blk",
        deadline_at=datetime.now(timezone.utc) + timedelta(seconds=120),
        max_retries=2,
        retry_count=0,
    )
    await controller._handle_scraping_error(
        active_task, ScrapingError(ErrorCategory.BLOCKED, "HTTP 429", task_id=active_task.task_id)
    )
    consumer.heartbeat.assert_awaited_once_with(active_task, visibility_timeout=10)

    # 3. Error BLOCKED cuyo reintento (10s) excede el deadline restante (3s) -> descarta en vez de reintentar
    tight_task = _make_task(
        "t-tight",
        deadline_at=datetime.now(timezone.utc) + timedelta(seconds=3),
        max_retries=2,
        retry_count=0,
    )
    await controller._handle_scraping_error(
        tight_task, ScrapingError(ErrorCategory.BLOCKED, "HTTP 429", task_id=tight_task.task_id)
    )
    assert controller.ack_queue.qsize() == 2
    assert reporter.report_failed_task.await_count == 2


@pytest.mark.asyncio
async def test_priority_consumer_anti_starvation_yields_to_batch():
    """Cuando max_consecutive_priority_polls > 0, cede turno a batch tras N ciclos seguidos."""
    priority_adapter = MagicMock()
    priority_adapter.queue_url = "https://sqs/fast"
    batch_adapter = MagicMock()
    batch_adapter.queue_url = "https://sqs/batch"

    fast_task = _make_task("f1", queue_url=priority_adapter.queue_url)
    batch_task = _make_task("b1", mode=ExecutionMode.BATCH, queue_url=batch_adapter.queue_url)

    priority_adapter.fetch = AsyncMock(return_value=[fast_task])
    batch_adapter.fetch = AsyncMock(return_value=[batch_task])

    consumer = PrioritySQSConsumer(
        priority_consumer=priority_adapter,
        batch_consumer=batch_adapter,
        max_consecutive_priority_polls=2,
    )

    assert await consumer.fetch(5) == [fast_task]
    assert await consumer.fetch(5) == [fast_task]
    # Al 3er ciclo debe ceder el turno a batch
    assert await consumer.fetch(5) == [batch_task]


@pytest.mark.asyncio
async def test_worker_run_reporter_records_success_and_failure_via_lua():
    """Valida WorkerRunReporter: ejecución de Lua para éxitos/fallos y manejo de errores."""
    from scraping.services.run_reporter import WorkerRunReporter

    pipe = MagicMock()
    pipe.hincrby = MagicMock(return_value=pipe)
    pipe.expire = MagicMock(return_value=pipe)
    pipe.lpush = MagicMock(return_value=pipe)
    pipe.ltrim = MagicMock(return_value=pipe)
    pipe.execute = AsyncMock(return_value=[1, True, 1, True, True])

    lua_callable = AsyncMock(return_value=[1, "COMPACTING", 2, 0, 2, 1])
    fake_redis = MagicMock()
    fake_redis.register_script = MagicMock(return_value=lua_callable)
    fake_redis.pipeline = MagicMock(return_value=pipe)
    fake_redis.aclose = AsyncMock()

    reporter = WorkerRunReporter(redis_client=fake_redis)
    t1 = _make_task("t-ok-1", run_id="run-rep-1")
    t2 = _make_task("t-fail-1", run_id="run-rep-1")

    await reporter.report_succeeded_batch([t1])
    lua_callable.assert_awaited_once()

    await reporter.report_failed_task(t2, category="TIMEOUT", message="timed out")
    pipe.execute.assert_awaited_once()
    assert lua_callable.await_count == 2

    # Tarea sin run_id se ignora sin tocar Redis
    t_no_run = _make_task("t-legacy", run_id=None)
    await reporter.report_failed_task(t_no_run, category="NOT_FOUND", message="404")
    assert lua_callable.await_count == 2

    # Errores de Redis en report_succeeded_batch y report_failed_task se capturan sin romper worker
    fake_redis.register_script = MagicMock(side_effect=ConnectionError("Redis down"))
    reporter_err = WorkerRunReporter(redis_client=fake_redis)
    await reporter_err.report_succeeded_batch([t1])
    await reporter_err.report_failed_task(t2, category="TIMEOUT", message="err")

    await reporter.close()


@pytest.mark.asyncio
async def test_priority_consumer_acknowledge_and_batch_heartbeat():
    """Cubre acknowledge individual, batch vacío y heartbeat hacia cola batch."""
    priority_adapter = MagicMock()
    priority_adapter.queue_url = "https://sqs/fast"
    priority_adapter.acknowledge = AsyncMock()
    batch_adapter = MagicMock()
    batch_adapter.queue_url = "https://sqs/batch"
    batch_adapter.acknowledge = AsyncMock()
    batch_adapter.heartbeat = AsyncMock()

    fast_t = _make_task("f-ack", queue_url=priority_adapter.queue_url)
    batch_t = _make_task("b-ack", mode=ExecutionMode.BATCH, queue_url=batch_adapter.queue_url)

    consumer = PrioritySQSConsumer(priority_consumer=priority_adapter, batch_consumer=batch_adapter)
    await consumer.acknowledge_batch([])
    await consumer.acknowledge(fast_t)
    await consumer.acknowledge(batch_t)
    await consumer.heartbeat(batch_t, visibility_timeout=15)

    priority_adapter.acknowledge.assert_awaited_once_with(fast_t)
    batch_adapter.acknowledge.assert_awaited_once_with(batch_t)
    batch_adapter.heartbeat.assert_awaited_once_with(batch_t, visibility_timeout=15)
