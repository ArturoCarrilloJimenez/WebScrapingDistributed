"""Modelos compartidos para el seguimiento de ejecuciones (runs) y modos híbridos."""

from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field


class ExecutionMode(str, Enum):
    """Define la estrategia de prioridad, buffering, reintentos y compactación."""

    BATCH = "batch"
    FAST_BATCH = "fast_batch"


class RunStatus(str, Enum):
    """Ciclo de vida de una ejecución (run) dentro de un job_id."""

    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    COMPACTING = "COMPACTING"
    COMPACTING_PARTIAL = "COMPACTING_PARTIAL"
    READY = "READY"
    PARTIAL_READY = "PARTIAL_READY"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"

    @property
    def is_terminal(self) -> bool:
        """Indica si el run ha alcanzado un estado final consultable por orquestadores."""
        return self in {
            RunStatus.READY,
            RunStatus.PARTIAL_READY,
            RunStatus.COMPLETED,
            RunStatus.FAILED,
        }


class RunProgress(BaseModel):
    """Métricas cuantitativas de progreso de un run."""

    total_tasks: int = Field(default=0, ge=0)
    succeeded: int = Field(default=0, ge=0)
    failed: int = Field(default=0, ge=0)
    pending: int = Field(default=0, ge=0)
    completion_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    success_rate: float = Field(default=0.0, ge=0.0, le=1.0)


class RunTiming(BaseModel):
    """Marcas temporales y duraciones de cada fase del run."""

    created_at: datetime
    started_at: Optional[datetime] = None
    scraping_completed_at: Optional[datetime] = None
    compacted_at: Optional[datetime] = None
    deadline_at: Optional[datetime] = None
    elapsed_seconds: Optional[float] = None
    scraping_duration_seconds: Optional[float] = None
    compaction_duration_seconds: Optional[float] = None


class RunStorageInfo(BaseModel):
    """Ubicaciones S3/MinIO y archivos Parquet generados para el run."""

    raw_bucket: Optional[str] = None
    raw_prefix: Optional[str] = None
    target_bucket: Optional[str] = None
    compacted_prefix: Optional[str] = None
    parquet_files: List[str] = Field(default_factory=list)
    total_rows_compacted: int = Field(default=0, ge=0)


class FailedTaskDetail(BaseModel):
    """Detalle individual de una tarea fallida o descartada en el run."""

    task_id: str
    url: str
    category: str
    message: str
    failed_at: Optional[datetime] = None


class RunErrorsInfo(BaseModel):
    """Resumen agregado y muestra de errores ocurridos durante el run."""

    by_category: Dict[str, int] = Field(default_factory=dict)
    failed_tasks: List[FailedTaskDetail] = Field(default_factory=list)


class RunStateResponse(BaseModel):
    """Respuesta completa del estado de un run para Airflow y observabilidad."""

    model_config = ConfigDict(populate_by_name=True)

    run_id: str
    job_id: str
    execution_mode: ExecutionMode
    status: RunStatus
    is_terminal: bool
    progress: RunProgress
    timing: RunTiming
    storage: RunStorageInfo
    errors: RunErrorsInfo
    context: Dict[str, Any] = Field(default_factory=dict)


class JobRunsListResponse(BaseModel):
    """Listado paginado/reciente de ejecuciones históricas asociadas a un job_id."""

    job_id: str
    total: int
    runs: List[RunStateResponse]
