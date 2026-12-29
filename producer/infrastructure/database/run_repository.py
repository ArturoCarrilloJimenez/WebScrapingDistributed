"""Repositorio asíncrono en PostgreSQL para el registro persistente de ejecuciones (runs)."""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
from typing import Any, Dict, List, Optional

import asyncpg

from shared import (
    ExecutionMode,
    FailedTaskDetail,
    RunErrorsInfo,
    RunProgress,
    RunStateResponse,
    RunStatus,
    RunStorageInfo,
    RunTiming,
)
from shared.logging import Logger

logger = Logger(__name__)

CREATE_SCRAPING_RUNS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS scraping_runs (
    run_id VARCHAR(128) PRIMARY KEY,
    job_id VARCHAR(255) NOT NULL,
    execution_mode VARCHAR(32) NOT NULL DEFAULT 'batch',
    status VARCHAR(32) NOT NULL DEFAULT 'QUEUED',
    total_tasks INTEGER NOT NULL DEFAULT 0,
    succeeded_tasks INTEGER NOT NULL DEFAULT 0,
    failed_tasks INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    started_at TIMESTAMPTZ NULL,
    scraping_completed_at TIMESTAMPTZ NULL,
    compacted_at TIMESTAMPTZ NULL,
    deadline_at TIMESTAMPTZ NULL,
    raw_bucket VARCHAR(255) NULL,
    raw_prefix TEXT NULL,
    target_bucket VARCHAR(255) NULL,
    compacted_prefix TEXT NULL,
    parquet_files JSONB NOT NULL DEFAULT '[]'::jsonb,
    total_rows_compacted INTEGER NOT NULL DEFAULT 0,
    error_summary JSONB NOT NULL DEFAULT '{}'::jsonb,
    failed_tasks_details JSONB NOT NULL DEFAULT '[]'::jsonb,
    context JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_scraping_runs_job_id_created_at
    ON scraping_runs (job_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_scraping_runs_mode_status_deadline
    ON scraping_runs (execution_mode, status, deadline_at);
"""


def _parse_json_field(value: Any, default: Any) -> Any:
    """Normaliza campos JSONB devueltos por asyncpg (str o ya deserializados)."""
    if value is None:
        return default
    if isinstance(value, str):
        try:
            return json.loads(value)
        except Exception:
            return default
    return value


@dataclass
class RunStateInput:
    """Agrupa los campos necesarios para construir un RunStateResponse."""

    run_id: str
    job_id: str
    execution_mode: ExecutionMode
    status: RunStatus
    total_tasks: int
    succeeded: int
    failed: int
    created_at: datetime
    started_at: Optional[datetime] = None
    scraping_completed_at: Optional[datetime] = None
    compacted_at: Optional[datetime] = None
    deadline_at: Optional[datetime] = None
    raw_bucket: Optional[str] = None
    raw_prefix: Optional[str] = None
    target_bucket: Optional[str] = None
    compacted_prefix: Optional[str] = None
    parquet_files: List[str] = field(default_factory=list)
    total_rows_compacted: int = 0
    error_summary: Dict[str, int] = field(default_factory=dict)
    failed_tasks_details: List[FailedTaskDetail] = field(default_factory=list)
    context: Dict[str, Any] = field(default_factory=dict)


def _ensure_utc(dt: datetime) -> datetime:
    """Asegura que el datetime tenga zona horaria UTC."""
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _compute_duration_seconds(
    start: Optional[datetime],
    end: Optional[datetime],
) -> Optional[float]:
    """Calcula la duración en segundos entre dos marcas temporales si ambas existen."""
    if start is None or end is None:
        return None
    delta = (_ensure_utc(end) - _ensure_utc(start)).total_seconds()
    return round(max(delta, 0.0), 3)


def build_run_state_from_fields(data: RunStateInput) -> RunStateResponse:
    """Construye un RunStateResponse completo calculando ratios y duraciones."""
    now = datetime.now(timezone.utc)
    created_at = _ensure_utc(data.created_at)

    total = data.total_tasks
    done = min(data.succeeded + data.failed, total) if total > 0 else (data.succeeded + data.failed)
    pending = max(total - (data.succeeded + data.failed), 0)
    completion_rate = round(done / total, 4) if total > 0 else 1.0
    success_rate = round(min(data.succeeded, total) / total, 4) if total > 0 else 1.0

    end_ref = data.compacted_at or data.scraping_completed_at or now
    elapsed_seconds = _compute_duration_seconds(created_at, end_ref)
    scraping_duration = _compute_duration_seconds(
        data.started_at or created_at,
        data.scraping_completed_at,
    )
    compaction_duration = _compute_duration_seconds(
        data.scraping_completed_at,
        data.compacted_at,
    )

    return RunStateResponse(
        run_id=data.run_id,
        job_id=data.job_id,
        execution_mode=data.execution_mode,
        status=data.status,
        is_terminal=data.status.is_terminal,
        progress=RunProgress(
            total_tasks=total,
            succeeded=data.succeeded,
            failed=data.failed,
            pending=pending,
            completion_rate=completion_rate,
            success_rate=success_rate,
        ),
        timing=RunTiming(
            created_at=created_at,
            started_at=data.started_at,
            scraping_completed_at=data.scraping_completed_at,
            compacted_at=data.compacted_at,
            deadline_at=data.deadline_at,
            elapsed_seconds=elapsed_seconds,
            scraping_duration_seconds=scraping_duration,
            compaction_duration_seconds=compaction_duration,
        ),
        storage=RunStorageInfo(
            raw_bucket=data.raw_bucket,
            raw_prefix=data.raw_prefix,
            target_bucket=data.target_bucket,
            compacted_prefix=data.compacted_prefix,
            parquet_files=data.parquet_files,
            total_rows_compacted=data.total_rows_compacted,
        ),
        errors=RunErrorsInfo(
            by_category=data.error_summary,
            failed_tasks=data.failed_tasks_details,
        ),
        context=data.context,
    )


class RunRepositoryInterface(ABC):
    """Interfaz del repositorio persistente de ejecuciones (runs)."""

    @abstractmethod
    async def ensure_schema(self) -> None:
        """Crea la tabla scraping_runs e índices si no existen."""

    @abstractmethod
    async def create_run(self, run: RunStateResponse) -> RunStateResponse:
        """Persiste una nueva ejecución."""

    @abstractmethod
    async def get_by_run_id(self, run_id: str) -> Optional[RunStateResponse]:
        """Recupera el estado de una ejecución concreta por run_id."""

    @abstractmethod
    async def list_by_job_id(self, job_id: str, limit: int = 20) -> List[RunStateResponse]:
        """Lista ejecuciones recientes asociadas a un job_id."""

    @abstractmethod
    async def update_run_state(self, run: RunStateResponse) -> None:
        """Actualiza estado, contadores, marcas de tiempo y errores de un run."""

    @abstractmethod
    async def transition_status_if_active(
        self,
        run_id: str,
        new_status: RunStatus,
        scraping_completed_at: Optional[datetime] = None,
    ) -> bool:
        """Transición atómica (CAS) desde QUEUED/RUNNING hacia un nuevo estado."""

    @abstractmethod
    async def list_expired_fast_runs(self, now: datetime) -> List[RunStateResponse]:
        """Obtiene runs fast_batch activos cuyo deadline_at ya venció."""

    @abstractmethod
    async def list_recent_runs(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        status: Optional[str] = None,
        job_id: Optional[str] = None,
        execution_mode: Optional[str] = None,
    ) -> tuple[List[RunStateResponse], int]:
        """Lista runs filtrados y paginados junto con el total coincidente."""

    @abstractmethod
    async def get_runs_summary_stats(self) -> Dict[str, Any]:
        """Devuelve agregados globales y del día actual sobre scraping_runs."""


class PostgresRunRepository(RunRepositoryInterface):
    """Implementación asíncrona con asyncpg y respaldo en memoria cuando Postgres no está conectado."""

    def __init__(self, pool: Optional[asyncpg.Pool] = None):
        self._pool = pool
        self._memory_store: Dict[str, RunStateResponse] = {}

    def set_pool(self, pool: Optional[asyncpg.Pool]) -> None:
        """Inyecta o actualiza el pool de conexiones de PostgreSQL."""
        self._pool = pool

    def _row_to_run(self, row: Any) -> RunStateResponse:
        raw_failed = _parse_json_field(row["failed_tasks_details"], [])
        failed_details: List[FailedTaskDetail] = []
        for item in raw_failed:
            try:
                failed_details.append(FailedTaskDetail.model_validate(item))
            except Exception:
                continue

        return build_run_state_from_fields(
            RunStateInput(
                run_id=row["run_id"],
                job_id=row["job_id"],
                execution_mode=ExecutionMode(row["execution_mode"]),
                status=RunStatus(row["status"]),
                total_tasks=int(row["total_tasks"]),
                succeeded=int(row["succeeded_tasks"]),
                failed=int(row["failed_tasks"]),
                created_at=row["created_at"],
                started_at=row["started_at"],
                scraping_completed_at=row["scraping_completed_at"],
                compacted_at=row["compacted_at"],
                deadline_at=row["deadline_at"],
                raw_bucket=row["raw_bucket"],
                raw_prefix=row["raw_prefix"],
                target_bucket=row["target_bucket"],
                compacted_prefix=row["compacted_prefix"],
                parquet_files=list(_parse_json_field(row["parquet_files"], [])),
                total_rows_compacted=int(row["total_rows_compacted"] or 0),
                error_summary=dict(_parse_json_field(row["error_summary"], {})),
                failed_tasks_details=failed_details,
                context=dict(_parse_json_field(row["context"], {})),
            )
        )

    async def ensure_schema(self) -> None:
        """Garantiza la existencia de la tabla scraping_runs en despliegues existentes."""
        if not self._pool:
            return
        try:
            async with self._pool.acquire() as conn:
                await conn.execute(CREATE_SCRAPING_RUNS_SCHEMA_SQL)
            logger.info("Esquema de tabla 'scraping_runs' verificado en PostgreSQL.")
        except Exception as e:
            logger.error(f"Error al asegurar esquema de scraping_runs en PostgreSQL: {e}")

    async def create_run(self, run: RunStateResponse) -> RunStateResponse:
        """Inserta un nuevo run en PostgreSQL (o en memoria si no hay pool)."""
        if not self._pool:
            if run.run_id in self._memory_store:
                raise ValueError(f"El run_id '{run.run_id}' ya existe.")
            self._memory_store[run.run_id] = run
            return run

        query = """
        INSERT INTO scraping_runs (
            run_id, job_id, execution_mode, status,
            total_tasks, succeeded_tasks, failed_tasks,
            created_at, started_at, scraping_completed_at, compacted_at, deadline_at,
            raw_bucket, raw_prefix, target_bucket, compacted_prefix,
            parquet_files, total_rows_compacted, error_summary, failed_tasks_details,
            context, updated_at
        ) VALUES (
            $1, $2, $3, $4,
            $5, $6, $7,
            $8, $9, $10, $11, $12,
            $13, $14, $15, $16,
            $17::jsonb, $18, $19::jsonb, $20::jsonb,
            $21::jsonb, NOW()
        );
        """
        try:
            async with self._pool.acquire() as conn:
                await conn.execute(
                    query,
                    run.run_id,
                    run.job_id,
                    run.execution_mode.value,
                    run.status.value,
                    run.progress.total_tasks,
                    run.progress.succeeded,
                    run.progress.failed,
                    run.timing.created_at,
                    run.timing.started_at,
                    run.timing.scraping_completed_at,
                    run.timing.compacted_at,
                    run.timing.deadline_at,
                    run.storage.raw_bucket,
                    run.storage.raw_prefix,
                    run.storage.target_bucket,
                    run.storage.compacted_prefix,
                    json.dumps(run.storage.parquet_files),
                    run.storage.total_rows_compacted,
                    json.dumps(run.errors.by_category),
                    json.dumps([d.model_dump(mode="json") for d in run.errors.failed_tasks]),
                    json.dumps(run.context, default=str),
                )
            self._memory_store[run.run_id] = run
            return run
        except asyncpg.UniqueViolationError as exc:
            raise ValueError(f"El run_id '{run.run_id}' ya existe.") from exc
        except Exception as e:
            logger.error(f"Error al crear scraping_run '{run.run_id}' en PostgreSQL: {e}")
            self._memory_store[run.run_id] = run
            return run

    async def get_by_run_id(self, run_id: str) -> Optional[RunStateResponse]:
        """Recupera un run por su identificador único."""
        if not self._pool:
            return self._memory_store.get(run_id)

        query = "SELECT * FROM scraping_runs WHERE run_id = $1;"
        try:
            async with self._pool.acquire() as conn:
                row = await conn.fetchrow(query, run_id)
                if not row:
                    return self._memory_store.get(run_id)
                return self._row_to_run(row)
        except Exception as e:
            logger.error(f"Error al consultar scraping_run '{run_id}' en PostgreSQL: {e}")
            return self._memory_store.get(run_id)

    async def list_by_job_id(self, job_id: str, limit: int = 20) -> List[RunStateResponse]:
        """Devuelve los runs más recientes de un job_id."""
        if not self._pool:
            matching = [r for r in self._memory_store.values() if r.job_id == job_id]
            matching.sort(key=lambda r: r.timing.created_at, reverse=True)
            return matching[:limit]

        query = """
        SELECT * FROM scraping_runs
        WHERE job_id = $1
        ORDER BY created_at DESC
        LIMIT $2;
        """
        try:
            async with self._pool.acquire() as conn:
                rows = await conn.fetch(query, job_id, limit)
                return [self._row_to_run(r) for r in rows]
        except Exception as e:
            logger.error(f"Error al listar runs del job '{job_id}' en PostgreSQL: {e}")
            return []

    async def update_run_state(self, run: RunStateResponse) -> None:
        """Sincroniza en PostgreSQL el estado consolidado del run."""
        self._memory_store[run.run_id] = run
        if not self._pool:
            return

        query = """
        UPDATE scraping_runs
        SET status = $2,
            succeeded_tasks = $3,
            failed_tasks = $4,
            started_at = COALESCE($5, started_at),
            scraping_completed_at = COALESCE($6, scraping_completed_at),
            compacted_at = COALESCE($7, compacted_at),
            parquet_files = CASE WHEN $8::jsonb <> '[]'::jsonb THEN $8::jsonb ELSE parquet_files END,
            total_rows_compacted = GREATEST($9, total_rows_compacted),
            error_summary = $10::jsonb,
            failed_tasks_details = $11::jsonb,
            updated_at = NOW()
        WHERE run_id = $1;
        """
        try:
            async with self._pool.acquire() as conn:
                await conn.execute(
                    query,
                    run.run_id,
                    run.status.value,
                    run.progress.succeeded,
                    run.progress.failed,
                    run.timing.started_at,
                    run.timing.scraping_completed_at,
                    run.timing.compacted_at,
                    json.dumps(run.storage.parquet_files),
                    run.storage.total_rows_compacted,
                    json.dumps(run.errors.by_category),
                    json.dumps([d.model_dump(mode="json") for d in run.errors.failed_tasks]),
                )
        except Exception as e:
            logger.error(f"Error al actualizar scraping_run '{run.run_id}' en PostgreSQL: {e}")

    async def transition_status_if_active(
        self,
        run_id: str,
        new_status: RunStatus,
        scraping_completed_at: Optional[datetime] = None,
    ) -> bool:
        """Transiciona atómicamente el estado en PostgreSQL solo si sigue en QUEUED/RUNNING."""
        if not self._pool:
            existing = self._memory_store.get(run_id)
            if existing and existing.status in (RunStatus.QUEUED, RunStatus.RUNNING):
                updated = existing.model_copy(
                    update={
                        "status": new_status,
                        "is_terminal": new_status.is_terminal,
                        "timing": existing.timing.model_copy(
                            update={
                                "scraping_completed_at": scraping_completed_at
                                or existing.timing.scraping_completed_at
                            }
                        ),
                    }
                )
                self._memory_store[run_id] = updated
                return True
            return False

        query = """
        UPDATE scraping_runs
        SET status = $2,
            scraping_completed_at = COALESCE($3, scraping_completed_at),
            updated_at = NOW()
        WHERE run_id = $1 AND status IN ('QUEUED', 'RUNNING');
        """
        try:
            async with self._pool.acquire() as conn:
                res = await conn.execute(query, run_id, new_status.value, scraping_completed_at)
                return "UPDATE 1" in res
        except Exception as e:
            logger.error(f"Error en transición CAS de '{run_id}' en PostgreSQL: {e}")
            return False

    async def list_expired_fast_runs(self, now: datetime) -> List[RunStateResponse]:
        """Recupera runs fast_batch activos cuyo deadline_at ha vencido."""
        if not self._pool:
            expired: List[RunStateResponse] = []
            for r in self._memory_store.values():
                if (
                    r.execution_mode == ExecutionMode.FAST_BATCH
                    and r.status in (RunStatus.QUEUED, RunStatus.RUNNING)
                    and r.timing.deadline_at is not None
                    and r.timing.deadline_at <= now
                ):
                    expired.append(r)
            return expired

        query = """
        SELECT * FROM scraping_runs
        WHERE execution_mode = 'fast_batch'
          AND status IN ('QUEUED', 'RUNNING')
          AND deadline_at IS NOT NULL
          AND deadline_at <= $1;
        """
        try:
            async with self._pool.acquire() as conn:
                rows = await conn.fetch(query, now)
                return [self._row_to_run(r) for r in rows]
        except Exception as e:
            logger.error(f"Error al buscar runs expirados en PostgreSQL: {e}")
            return []

    async def list_recent_runs(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        status: Optional[str] = None,
        job_id: Optional[str] = None,
        execution_mode: Optional[str] = None,
    ) -> tuple[List[RunStateResponse], int]:
        """Lista ejecuciones recientes con filtros opcionales y paginación."""
        if not self._pool:
            items = list(self._memory_store.values())
            if status:
                items = [r for r in items if r.status.value == status]
            if job_id:
                needle = job_id.lower()
                items = [r for r in items if needle in r.job_id.lower()]
            if execution_mode:
                items = [r for r in items if r.execution_mode.value == execution_mode]
            items.sort(key=lambda r: r.timing.created_at, reverse=True)
            return items[offset : offset + limit], len(items)

        conditions: List[str] = []
        params: List[Any] = []
        if status:
            params.append(status)
            conditions.append(f"status = ${len(params)}")
        if job_id:
            params.append(f"%{job_id}%")
            conditions.append(f"job_id ILIKE ${len(params)}")
        if execution_mode:
            params.append(execution_mode)
            conditions.append(f"execution_mode = ${len(params)}")

        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        count_query = f"SELECT COUNT(*) FROM scraping_runs {where_clause};"
        data_query = (
            f"SELECT * FROM scraping_runs {where_clause} "
            f"ORDER BY created_at DESC LIMIT ${len(params) + 1} OFFSET ${len(params) + 2};"
        )

        try:
            async with self._pool.acquire() as conn:
                total = int(await conn.fetchval(count_query, *params) or 0)
                rows = await conn.fetch(data_query, *params, limit, offset)
                return [self._row_to_run(r) for r in rows], total
        except Exception as e:
            logger.error(f"Error al listar runs recientes en PostgreSQL: {e}")
            return [], 0

    async def get_runs_summary_stats(self) -> Dict[str, Any]:
        """Calcula KPIs globales y del día actual (UTC) sobre scraping_runs."""
        today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        if not self._pool:
            runs = list(self._memory_store.values())
            active = sum(
                1
                for r in runs
                if r.status in (RunStatus.QUEUED, RunStatus.RUNNING, RunStatus.COMPACTING, RunStatus.COMPACTING_PARTIAL)
            )
            today_runs = [r for r in runs if _ensure_utc(r.timing.created_at) >= today_start]
            succeeded_today = sum(r.progress.succeeded for r in today_runs)
            failed_today = sum(r.progress.failed for r in today_runs)
            total_tasks_today = sum(r.progress.total_tasks for r in today_runs)
            rows_today = sum(r.storage.total_rows_compacted for r in today_runs)
            done_today = succeeded_today + failed_today
            return {
                "total_runs": len(runs),
                "active_runs": active,
                "runs_today": len(today_runs),
                "total_tasks_today": total_tasks_today,
                "succeeded_tasks_today": succeeded_today,
                "failed_tasks_today": failed_today,
                "success_rate_today": round((succeeded_today / done_today) * 100.0, 1) if done_today > 0 else 100.0,
                "rows_compacted_today": rows_today,
            }

        query = """
        SELECT
            COUNT(*) AS total_runs,
            COUNT(*) FILTER (WHERE status IN ('QUEUED', 'RUNNING', 'COMPACTING', 'COMPACTING_PARTIAL')) AS active_runs,
            COUNT(*) FILTER (WHERE created_at >= $1) AS runs_today,
            COALESCE(SUM(total_tasks) FILTER (WHERE created_at >= $1), 0) AS total_tasks_today,
            COALESCE(SUM(succeeded_tasks) FILTER (WHERE created_at >= $1), 0) AS succeeded_tasks_today,
            COALESCE(SUM(failed_tasks) FILTER (WHERE created_at >= $1), 0) AS failed_tasks_today,
            COALESCE(SUM(total_rows_compacted) FILTER (WHERE created_at >= $1), 0) AS rows_compacted_today
        FROM scraping_runs;
        """
        try:
            async with self._pool.acquire() as conn:
                row = await conn.fetchrow(query, today_start)
                succeeded_today = int(row["succeeded_tasks_today"] or 0)
                failed_today = int(row["failed_tasks_today"] or 0)
                done_today = succeeded_today + failed_today
                return {
                    "total_runs": int(row["total_runs"] or 0),
                    "active_runs": int(row["active_runs"] or 0),
                    "runs_today": int(row["runs_today"] or 0),
                    "total_tasks_today": int(row["total_tasks_today"] or 0),
                    "succeeded_tasks_today": succeeded_today,
                    "failed_tasks_today": failed_today,
                    "success_rate_today": round((succeeded_today / done_today) * 100.0, 1) if done_today > 0 else 100.0,
                    "rows_compacted_today": int(row["rows_compacted_today"] or 0),
                }
        except Exception as e:
            logger.error(f"Error al calcular estadísticas de runs en PostgreSQL: {e}")
            return {
                "total_runs": 0,
                "active_runs": 0,
                "runs_today": 0,
                "total_tasks_today": 0,
                "succeeded_tasks_today": 0,
                "failed_tasks_today": 0,
                "success_rate_today": 100.0,
                "rows_compacted_today": 0,
            }
