from typing import Any, Dict, List, Optional
from pydantic import BaseModel, HttpUrl, Field, field_validator, ConfigDict, model_validator
from uuid import uuid4
import re

from shared import ParserType, ParserValidatedMixin, ExecutionMode


class TaskModel(BaseModel, ParserValidatedMixin):
    url: HttpUrl = Field(..., min_length=1,
                         max_length=100000, description="URL a scrapear")
    parser_type: ParserType = Field(..., min_length=1)
    parser_config: Dict[str, Any] = Field(
        default_factory=dict, validate_default=True)
    priority: int = Field(default=1, ge=1, le=10)
    max_depth: int = Field(default=1, ge=0)
    max_retries: int = Field(default=3, ge=0, le=10)
    headers: Optional[Dict[str, str]] = Field(
        default=None,
        description="Cabeceras HTTP personalizadas para la peticion (ej: User-Agent oficial de SEC EDGAR)",
    )
    respect_robots_txt: Optional[bool] = Field(
        default=None,
        description="Sobreescribe la politica de robots.txt para esta tarea especifica",
    )

    context: Optional[Dict[str, Any]] = Field(
        default_factory=dict,
        description="Metadatos o contexto específico de esta tarea (sobrescribe claves del contexto global)",
    )

    @field_validator("url", mode="after")
    @classmethod
    def convert_url_to_string(cls, v: HttpUrl) -> str:
        return str(v)



class BulkTaskRequest(BaseModel):
    # Configuración de Pydantic V2
    model_config = ConfigDict(
        str_strip_whitespace=True, arbitrary_types_allowed=True)

    job_id: Optional[str] = Field(
        default_factory=lambda: f"job-{uuid4().hex[:8]}",
        description="ID del dataset/misión alfanumérico (reutilizable entre días y ejecuciones).",
    )

    run_id: Optional[str] = Field(
        default=None,
        description="ID único de esta ejecución concreta (opcional; se autogenera si no se especifica).",
    )

    execution_mode: ExecutionMode = Field(
        default=ExecutionMode.BATCH,
        description="Modo de ejecución: 'batch' (alto volumen) o 'fast_batch' (baja latencia prioritaria).",
    )

    deadline_seconds: Optional[int] = Field(
        default=None,
        ge=30,
        le=3600,
        description="Tiempo límite en segundos para cerrar automáticamente un run fast_batch (por defecto 300s).",
    )

    tasks: List[TaskModel] = Field(
        ..., min_length=1, max_length=1000, description="Lista de tareas a ejecutar"
    )

    context: Optional[Dict[str, Any]] = Field(
        default_factory=dict,
        description="Metadatos globales que se propagan a todas las tareas del lote (pueden ser sobreescritos por el contexto individual)",
    )

    @field_validator("job_id")
    @classmethod
    def validate_job_id(cls, v: str) -> str:
        if v and not re.match(r"^[a-zA-Z0-9\-_]+$", v):
            raise ValueError("job_id contiene caracteres no permitidos")
        return v

    @field_validator("run_id")
    @classmethod
    def validate_run_id(cls, v: Optional[str]) -> Optional[str]:
        if v and not re.match(r"^[a-zA-Z0-9\-_.:]+$", v):
            raise ValueError("run_id contiene caracteres no permitidos")
        return v
