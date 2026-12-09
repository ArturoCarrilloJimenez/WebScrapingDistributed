from datetime import datetime, timezone
from pydantic import BaseModel, HttpUrl, Field, model_validator, ConfigDict
from typing import Optional, Dict, Any
from uuid import uuid4

from shared.models import ParserType, ParserValidatedMixin
from shared.models.run_state import ExecutionMode


class ScrapingTask(ParserValidatedMixin, BaseModel):
    # Identificadores de Rastreabilidad
    task_id: str = Field(
        default_factory=lambda: str(uuid4()),
        description="ID único de la tarea para deduplicación",
    )
    batch_id: str = Field(
        ..., description="ID del late de de la tarea para deduplicación"
    )
    job_id: str = Field(
        ..., description="ID del grupo de scraping (ej: amazon-beauty-2026)"
    )
    run_id: Optional[str] = Field(
        default=None,
        description="ID único de la ejecución (run) asociada a una llamada POST /scraping/tasks",
    )
    execution_mode: ExecutionMode = Field(
        default=ExecutionMode.BATCH,
        description="Modo de ejecución: 'batch' (alto volumen) o 'fast_batch' (baja latencia prioritaria)",
    )
    deadline_at: Optional[datetime] = Field(
        default=None,
        description="Fecha/hora UTC límite para descartar tareas vencidas en modo fast_batch",
    )

    # Objetivo
    url: HttpUrl = Field(..., description="URL validada a extraer")

    # Configuración del Motor (Dinámico)
    parser_type: ParserType = Field(
        ...,
        description="Determina el script o lógica a usar (ej: 'static_css', 'playwright_amazon')",
    )
    parser_config: Dict[str, Any] = Field(
        default_factory=dict,
        validate_default=True,
        description="Selectores CSS o parámetros para el script dinámico",
    )

    # Control de Flujo y Escalabilidad
    priority: int = Field(default=1, ge=1, le=10,
                          description="Prioridad en SQS (1-10)")
    depth: int = Field(
        default=0, ge=0, description="Nivel de profundidad para modo recursivo"
    )
    max_depth: int = Field(
        default=1, ge=0, description="Límite para evitar bucles infinitos"
    )

    # Resiliencia
    retry_count: int = Field(
        default=0, description="Contador de reintentos realizados")
    max_retries: int = Field(
        default=3, le=10, description="Máximo de intentos antes de ir a la DLQ"
    )

    # Metadata y Auditoría
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc))
    context: Optional[Dict[str, Any]] = Field(
        default_factory=dict,
        description="Datos extra que viajan con la tarea (ej: ID de categoría, sesión)",
    )

    # Gobernanza, Cumplimiento Legal y Enrutamiento de Red
    headers: Optional[Dict[str, str]] = Field(
        default=None,
        description="Cabeceras HTTP personalizadas para la petición (ej: User-Agent oficial de SEC EDGAR)",
    )
    use_proxy: Optional[bool] = Field(
        default=None,
        description="Control explícito de proxy: False para IP directa (coste 0€) o True para proxy residencial",
    )
    respect_robots_txt: Optional[bool] = Field(
        default=None,
        description="Indica si el Worker debe verificar y respetar robots.txt antes de scrapear",
    )
    rate_limit_per_second: Optional[float] = Field(
        default=None,
        description="Tasa de peticiones por segundo asignada por la política del dominio",
    )

    model_config = ConfigDict(populate_by_name=True,
                              arbitrary_types_allowed=True)

