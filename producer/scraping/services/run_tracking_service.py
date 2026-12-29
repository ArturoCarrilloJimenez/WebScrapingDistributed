"""Servicio de seguimiento de ejecuciones (runs) coordinando PostgreSQL y Redis."""

from datetime import datetime, timezone
import json
from typing import Any, Dict, List, Optional

import redis.asyncio as aioredis

from config.settings import settings
from infrastructure.database.run_repository import (
    RunRepositoryInterface,
    RunStateInput,
    build_run_state_from_fields,
)
from shared import (
    ACTIVE_FAST_RUNS_ZSET_KEY,
    DEFAULT_RUN_REDIS_TTL_SECONDS,
    ExecutionMode,
    FAST_COMPACTION_QUEUE_KEY,
    FailedTaskDetail,
    JobRunsListResponse,
    LUA_EXPIRE_RUN_SCRIPT,
    RunStateResponse,
    RunStatus,
    build_fast_compaction_payload,
    run_error_counts_key,
    run_failed_tasks_key,
    run_state_key,
)
from shared.logging import Logger

logger = Logger(__name__)

# Precedencia de estados para combinar PostgreSQL + Redis sin retrocesos
_STATUS_RANK: Dict[RunStatus, int] = {
    RunStatus.QUEUED: 0,
    RunStatus.RUNNING: 1,
    RunStatus.COMPACTING: 2,
    RunStatus.COMPACTING_PARTIAL: 2,
    RunStatus.COMPLETED: 3,
    RunStatus.READY: 3,
    RunStatus.PARTIAL_READY: 3,
    RunStatus.FAILED: 3,
}


def _resolve_redis_status(current: RunStatus, raw_status: Optional[str]) -> RunStatus:
    """Resuelve el estado más avanzado entre PostgreSQL y Redis sin retrocesos."""
    if not raw_status:
        return current
    try:
        candidate = RunStatus(raw_status)
    except ValueError:
        return current
    return candidate if _STATUS_RANK.get(candidate, 0) >= _STATUS_RANK.get(current, 0) else current


def _resolve_parquet_files(existing: List[str], raw_json: Optional[str]) -> List[str]:
    """Extrae la lista de claves Parquet desde Redis cuando aún no está en PostgreSQL."""
    if existing or not raw_json:
        return list(existing)
    try:
        parsed = json.loads(raw_json)
        return [str(x) for x in parsed] if isinstance(parsed, list) else []
    except Exception:
        return []


def _resolve_error_summary(existing: Dict[str, int], raw_counts: Optional[Dict[str, Any]]) -> Dict[str, int]:
    """Fusiona el conteo agregado de errores por categoría."""
    summary = dict(existing)
    for cat, cnt in (raw_counts or {}).items():
        try:
            summary[str(cat)] = max(summary.get(str(cat), 0), int(cnt))
        except Exception:
            continue
    return summary


def _resolve_failed_details(
    existing: List[FailedTaskDetail],
    raw_list: Optional[List[str]],
) -> List[FailedTaskDetail]:
    """Deserializa el detalle de tareas fallidas almacenado en Redis."""
    if not raw_list or len(raw_list) <= len(existing):
        return list(existing)
    parsed: List[FailedTaskDetail] = []
    for raw_item in raw_list:
        try:
            parsed.append(FailedTaskDetail.model_validate_json(raw_item))
        except Exception:
            continue
    return parsed or list(existing)
def _parse_iso_dt(value: Optional[str]) -> Optional[datetime]:
    """Convierte un string ISO-8601 a datetime con zona UTC si no está vacío."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


class RunTrackingService:
    """
    Orquesta el ciclo de vida de cada ejecución (run_id) combinando:
    - PostgreSQL como registro persistente e histórico por job_id.
    - Redis para contadores atómicos en caliente y cola de compactación rápida.
    """

    def __init__(
        self,
        repository: RunRepositoryInterface,
        redis_client: Optional[aioredis.Redis] = None,
        redis_host: str = settings.redis_host,
        redis_port: int = settings.redis_port,
        redis_password: Optional[str] = settings.redis_password,
        redis_db: int = settings.redis_db,
        ttl_seconds: int = DEFAULT_RUN_REDIS_TTL_SECONDS,
    ):
        self._repository = repository
        self._redis_client = redis_client
        self._redis_host = redis_host
        self._redis_port = redis_port
        self._redis_password = redis_password
        self._redis_db = redis_db
        self._ttl_seconds = ttl_seconds
        self._owns_redis_client = redis_client is None
        self._expire_script: Any = None

    def _get_redis(self) -> aioredis.Redis:
        """Inicialización perezosa del cliente asíncrono de Redis."""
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
            self._owns_redis_client = True
        return self._redis_client

    async def initialize_run(
        self,
        *,
        run_id: str,
        job_id: str,
        execution_mode: ExecutionMode,
        total_tasks: int,
        deadline_at: Optional[datetime] = None,
        context: Optional[Dict[str, Any]] = None,
    ) -> RunStateResponse:
        """
        Registra un nuevo run en PostgreSQL e inicializa su estado atómico en Redis
        antes de devolver 202 Accepted al cliente.
        """
        now = datetime.now(timezone.utc)
        raw_prefix = (
            f"{settings.s3_prefix_raw_data}/job_id={job_id}/run_id={run_id}/"
            if execution_mode == ExecutionMode.FAST_BATCH
            else f"{settings.s3_prefix_raw_data}/job_id={job_id}/"
        )
        compacted_prefix = f"{settings.s3_prefix_compacted_data}/job_id={job_id}/"

        run_state = build_run_state_from_fields(
            RunStateInput(
                run_id=run_id,
                job_id=job_id,
                execution_mode=execution_mode,
                status=RunStatus.QUEUED,
                total_tasks=total_tasks,
                succeeded=0,
                failed=0,
                created_at=now,
                deadline_at=deadline_at,
                raw_bucket=settings.raw_s3_bucket_name,
                raw_prefix=raw_prefix,
                target_bucket=settings.target_s3_bucket_name,
                compacted_prefix=compacted_prefix,
                context=context or {},
            )
        )

        # 1. Persistir en PostgreSQL (valida unicidad de run_id)
        await self._repository.create_run(run_state)

        # 2. Inicializar estado caliente en Redis (tolerante a fallos locales/tests)
        try:
            r = self._get_redis()
            state_key = run_state_key(run_id)
            mapping = {
                "run_id": run_id,
                "job_id": job_id,
                "execution_mode": execution_mode.value,
                "status": RunStatus.QUEUED.value,
                "total_tasks": str(total_tasks),
                "succeeded": "0",
                "failed": "0",
                "created_at": now.isoformat(),
                "started_at": "",
                "scraping_completed_at": "",
                "compacted_at": "",
                "deadline_at": deadline_at.isoformat() if deadline_at else "",
                "parquet_files": "[]",
                "total_rows_compacted": "0",
            }
            pipe = r.pipeline()
            pipe.hset(state_key, mapping=mapping)
            pipe.expire(state_key, self._ttl_seconds)
            if execution_mode == ExecutionMode.FAST_BATCH and deadline_at is not None:
                pipe.zadd(ACTIVE_FAST_RUNS_ZSET_KEY, {run_id: deadline_at.timestamp()})
            await pipe.execute()
        except Exception as e:
            logger.warning(
                f"No se pudo inicializar el estado en Redis para run '{run_id}' (se continúa con PostgreSQL): {e}"
            )

        return run_state

    async def _merge_redis_state(self, run: RunStateResponse) -> RunStateResponse:
        """Combina el registro persistente de PostgreSQL con contadores en vivo de Redis."""
        try:
            r = self._get_redis()
            state_key = run_state_key(run.run_id)
            err_counts_key = run_error_counts_key(run.run_id)
            failed_list_key = run_failed_tasks_key(run.run_id)

            pipe = r.pipeline()
            pipe.hgetall(state_key)
            pipe.hgetall(err_counts_key)
            pipe.lrange(failed_list_key, 0, -1)
            raw_state, raw_err_counts, raw_failed_list = await pipe.execute()
        except Exception:
            return run

        if not raw_state:
            return run

        redis_status = _resolve_redis_status(run.status, raw_state.get("status"))
        succeeded = max(run.progress.succeeded, int(raw_state.get("succeeded", 0) or 0))
        failed = max(run.progress.failed, int(raw_state.get("failed", 0) or 0))
        parquet_files = _resolve_parquet_files(run.storage.parquet_files, raw_state.get("parquet_files"))
        total_rows_compacted = max(
            run.storage.total_rows_compacted,
            int(raw_state.get("total_rows_compacted", 0) or 0),
        )

        merged = build_run_state_from_fields(
            RunStateInput(
                run_id=run.run_id,
                job_id=run.job_id,
                execution_mode=run.execution_mode,
                status=redis_status,
                total_tasks=run.progress.total_tasks,
                succeeded=succeeded,
                failed=failed,
                created_at=run.timing.created_at,
                started_at=run.timing.started_at or _parse_iso_dt(raw_state.get("started_at")),
                scraping_completed_at=(
                    run.timing.scraping_completed_at
                    or _parse_iso_dt(raw_state.get("scraping_completed_at"))
                ),
                compacted_at=run.timing.compacted_at or _parse_iso_dt(raw_state.get("compacted_at")),
                deadline_at=run.timing.deadline_at,
                raw_bucket=run.storage.raw_bucket,
                raw_prefix=run.storage.raw_prefix,
                target_bucket=run.storage.target_bucket,
                compacted_prefix=run.storage.compacted_prefix,
                parquet_files=parquet_files,
                total_rows_compacted=total_rows_compacted,
                error_summary=_resolve_error_summary(run.errors.by_category, raw_err_counts),
                failed_tasks_details=_resolve_failed_details(run.errors.failed_tasks, raw_failed_list),
                context=run.context,
            )
        )

        if (
            merged.status != run.status
            or merged.progress.succeeded != run.progress.succeeded
            or merged.progress.failed != run.progress.failed
            or len(merged.storage.parquet_files) != len(run.storage.parquet_files)
        ):
            await self._repository.update_run_state(merged)

        return merged

    async def expire_run_if_due(self, run: RunStateResponse) -> bool:
        """
        Cierra por deadline un run fast_batch usando el script Lua atómico en Redis
        (y CAS en PostgreSQL) para evitar doble disparo con el último worker.
        """
        if run.execution_mode != ExecutionMode.FAST_BATCH:
            return False
        if run.status not in (RunStatus.QUEUED, RunStatus.RUNNING):
            return False

        now = datetime.now(timezone.utc)
        now_iso = now.isoformat()
        payload = build_fast_compaction_payload(run.run_id, run.job_id, partial=True)

        transitioned = False
        try:
            r = self._get_redis()
            if self._expire_script is None:
                self._expire_script = r.register_script(LUA_EXPIRE_RUN_SCRIPT)
            result = await self._expire_script(
                keys=[
                    run_state_key(run.run_id),
                    FAST_COMPACTION_QUEUE_KEY,
                    ACTIVE_FAST_RUNS_ZSET_KEY,
                ],
                args=[run.run_id, now_iso, payload],
            )
            transitioned = bool(result and int(result[0]) == 1)
        except Exception as e:
            logger.warning(
                f"Fallo al ejecutar script Lua de expiración en Redis para '{run.run_id}': {e}"
            )
            transitioned = await self._repository.transition_status_if_active(
                run.run_id,
                RunStatus.COMPACTING_PARTIAL,
                scraping_completed_at=now,
            )

        if transitioned:
            await self._repository.transition_status_if_active(
                run.run_id,
                RunStatus.COMPACTING_PARTIAL,
                scraping_completed_at=now,
            )
            logger.warning(
                f"Deadline alcanzado para run fast_batch '{run.run_id}' (job='{run.job_id}'). "
                f"Disparada compactación parcial (COMPACTING_PARTIAL)."
            )

        return transitioned

    async def sync_run_with_redis(self, run: RunStateResponse) -> RunStateResponse:
        """Sincroniza un run no terminal con los contadores vivos de Redis y persiste cambios en PostgreSQL."""
        if run.is_terminal:
            return run
        return await self._merge_redis_state(run)

    async def get_run_state(self, run_id: str) -> Optional[RunStateResponse]:
        """Consulta el estado enriquecido en tiempo real de un run_id."""
        run = await self._repository.get_by_run_id(run_id)
        if run is None:
            return None

        merged = await self._merge_redis_state(run)

        # Verificación perezosa de deadline al consultar GET /runs/{run_id}
        now = datetime.now(timezone.utc)
        if (
            merged.execution_mode == ExecutionMode.FAST_BATCH
            and merged.status in (RunStatus.QUEUED, RunStatus.RUNNING)
            and merged.timing.deadline_at is not None
            and merged.timing.deadline_at <= now
        ):
            expired = await self.expire_run_if_due(merged)
            if expired:
                refreshed = await self._repository.get_by_run_id(run_id)
                if refreshed is not None:
                    merged = await self._merge_redis_state(refreshed)

        return merged

    async def list_job_runs(self, job_id: str, limit: int = 20) -> JobRunsListResponse:
        """Lista ejecuciones recientes de un job_id enriqueciendo las no terminales."""
        runs = await self._repository.list_by_job_id(job_id=job_id, limit=limit)
        enriched: List[RunStateResponse] = []
        for r in runs:
            if not r.is_terminal:
                enriched.append(await self._merge_redis_state(r))
            else:
                enriched.append(r)
        return JobRunsListResponse(job_id=job_id, total=len(enriched), runs=enriched)

    async def check_and_expire_deadlines(self) -> int:
        """
        Escanea ejecuciones fast_batch vencidas (vía ZSET Redis y fallback PostgreSQL)
        y dispara su cierre parcial atómico.
        """
        now = datetime.now(timezone.utc)
        expired_run_ids: List[str] = []

        try:
            r = self._get_redis()
            expired_run_ids = await r.zrangebyscore(
                ACTIVE_FAST_RUNS_ZSET_KEY, "-inf", now.timestamp()
            )
        except Exception:
            expired_run_ids = []

        # Fallback por si Redis perdió el ZSET: consultar PostgreSQL
        pg_expired = await self._repository.list_expired_fast_runs(now)
        seen = set(expired_run_ids)
        for run in pg_expired:
            if run.run_id not in seen:
                expired_run_ids.append(run.run_id)
                seen.add(run.run_id)

        closed_count = 0
        for run_id in expired_run_ids:
            run = await self._repository.get_by_run_id(run_id)
            if run is None:
                try:
                    await self._get_redis().zrem(ACTIVE_FAST_RUNS_ZSET_KEY, run_id)
                except Exception:
                    pass
                continue
            merged = await self._merge_redis_state(run)
            if await self.expire_run_if_due(merged):
                closed_count += 1

        return closed_count

    async def close(self) -> None:
        """Cierra la conexión con Redis si fue creada por este servicio."""
        if self._redis_client is not None and self._owns_redis_client:
            try:
                await self._redis_client.aclose()
            except Exception:
                pass
            self._redis_client = None
