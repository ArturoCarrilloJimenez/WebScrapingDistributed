"""Reportero atómico de progreso de ejecuciones (runs) desde el Worker hacia Redis."""

from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import redis.asyncio as aioredis

from config.settings import settings
from shared import (
    ACTIVE_FAST_RUNS_ZSET_KEY,
    DEFAULT_RUN_REDIS_TTL_SECONDS,
    ExecutionMode,
    FAST_COMPACTION_QUEUE_KEY,
    FailedTaskDetail,
    LUA_RECORD_TASKS_SCRIPT,
    MAX_STORED_FAILED_TASK_DETAILS,
    build_fast_compaction_payload,
    run_done_set_key,
    run_error_counts_key,
    run_failed_tasks_key,
    run_state_key,
)
from shared.logging import Logger
from shared.models import ScrapingTask

log = Logger("Worker Run Reporter")


class WorkerRunReporter:
    """
    Actualiza contadores y estado de cada run_id usando el script Lua atómico en Redis.
    Garantiza contabilidad Exactly-Once (SADD por task_id) y disparo único del Fast Compactor.
    """

    def __init__(
        self,
        redis_client: Optional[aioredis.Redis] = None,
        redis_host: str = settings.redis_host,
        redis_port: int = settings.redis_port,
        redis_password: str = settings.redis_password,
        redis_db: int = settings.redis_db,
        ttl_seconds: int = DEFAULT_RUN_REDIS_TTL_SECONDS,
    ):
        self._redis_client = redis_client
        self._redis_host = redis_host
        self._redis_port = redis_port
        self._redis_password = redis_password or None
        self._redis_db = redis_db
        self._ttl_seconds = ttl_seconds
        self._owns_client = redis_client is None
        self._record_script: Any = None

    def _get_redis(self) -> aioredis.Redis:
        if self._redis_client is None:
            self._redis_client = aioredis.Redis(
                host=self._redis_host,
                port=self._redis_port,
                password=self._redis_password,
                db=self._redis_db,
                decode_responses=True,
                socket_connect_timeout=2.0,
                socket_timeout=2.0,
            )
            self._owns_client = True
        return self._redis_client

    async def _exec_lua_record(
        self,
        *,
        run_id: str,
        job_id: str,
        outcome: str,
        task_ids: List[str],
    ) -> Optional[List[Any]]:
        if not task_ids:
            return None
        r = self._get_redis()
        if self._record_script is None:
            self._record_script = r.register_script(LUA_RECORD_TASKS_SCRIPT)

        now_iso = datetime.now(timezone.utc).isoformat()
        payload = build_fast_compaction_payload(run_id=run_id, job_id=job_id, partial=False)

        result = await self._record_script(
            keys=[
                run_state_key(run_id),
                run_done_set_key(run_id),
                FAST_COMPACTION_QUEUE_KEY,
                ACTIVE_FAST_RUNS_ZSET_KEY,
            ],
            args=[outcome, now_iso, payload, str(self._ttl_seconds), *task_ids],
        )

        if result and int(result[0]) == 1:
            log.info(
                f"Run '{run_id}' (job='{job_id}') transicionó atómicamente a [{result[1]}] "
                f"(ok={result[2]}, fail={result[3]}, total={result[4]})."
            )
        return result

    async def report_succeeded_batch(self, tasks: List[ScrapingTask]) -> None:
        """
        Notifica en bloque las tareas ya escritas de forma durable en MinIO/S3.
        Se invoca estrictamente después de repository.save() para evitar race conditions.
        """
        grouped: Dict[Tuple[str, str], List[str]] = defaultdict(list)
        for task in tasks:
            if task.run_id:
                grouped[(task.run_id, task.job_id)].append(task.task_id)

        for (run_id, job_id), task_ids in grouped.items():
            try:
                await self._exec_lua_record(
                    run_id=run_id,
                    job_id=job_id,
                    outcome="succeeded",
                    task_ids=task_ids,
                )
            except Exception as e:
                log.warning(
                    f"No se pudo reportar éxito en Redis para run '{run_id}' ({len(task_ids)} tareas): {e}"
                )

    async def report_failed_task(
        self,
        task: ScrapingTask,
        category: str,
        message: str,
    ) -> None:
        """Registra el detalle del error y contabiliza atómicamente la tarea fallida en el run."""
        if not task.run_id:
            return

        now = datetime.now(timezone.utc)
        detail = FailedTaskDetail(
            task_id=task.task_id,
            url=str(task.url),
            category=category,
            message=message[:500],
            failed_at=now,
        )

        try:
            r = self._get_redis()
            err_counts_key = run_error_counts_key(task.run_id)
            failed_list_key = run_failed_tasks_key(task.run_id)

            pipe = r.pipeline()
            pipe.hincrby(err_counts_key, category, 1)
            pipe.expire(err_counts_key, self._ttl_seconds)
            pipe.lpush(failed_list_key, detail.model_dump_json())
            pipe.ltrim(failed_list_key, 0, MAX_STORED_FAILED_TASK_DETAILS - 1)
            pipe.expire(failed_list_key, self._ttl_seconds)
            await pipe.execute()

            await self._exec_lua_record(
                run_id=task.run_id,
                job_id=task.job_id,
                outcome="failed",
                task_ids=[task.task_id],
            )
        except Exception as e:
            log.warning(
                f"No se pudo reportar fallo en Redis para run '{task.run_id}' (task={task.task_id}): {e}"
            )

    async def close(self) -> None:
        """Cierra limpiamente la conexión Redis si pertenece a esta instancia."""
        if self._redis_client is not None and self._owns_client:
            try:
                await self._redis_client.aclose()
            except Exception:
                pass
            self._redis_client = None
