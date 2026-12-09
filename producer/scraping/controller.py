from datetime import datetime, timedelta, timezone
from typing import Annotated
from uuid import uuid4

from fastapi import Depends, BackgroundTasks, APIRouter, HTTPException, Query
from starlette import status

from config.settings import settings
from scraping.services import ScrapingOrchestrator, RunTrackingService
from scraping.models import BulkTaskRequest, JobAcceptedResponse
from shared import ExecutionMode, RunStateResponse, JobRunsListResponse

from dependencies.dependencies import (
    get_scraping_orchestrator,
    get_run_tracking_service,
)

routesScrapingTasks = APIRouter(
    prefix="/scraping",
    tags=["Endpoints para la ingesta de datos para el scraping"],
)


# Añado una tarea / ejecución
@routesScrapingTasks.post(
    "/tasks",
    status_code=status.HTTP_202_ACCEPTED,
)
async def create_scraping_job(
    request: BulkTaskRequest,
    background_tasks: BackgroundTasks,
    orchestrator: Annotated[ScrapingOrchestrator, Depends(get_scraping_orchestrator)],
    run_tracker: Annotated[RunTrackingService, Depends(get_run_tracking_service)],
) -> JobAcceptedResponse:
    unique_count = len({str(t.url) for t in request.tasks})
    run_id = request.run_id or f"run-{uuid4().hex[:12]}"

    deadline_at: datetime | None = None
    if request.execution_mode == ExecutionMode.FAST_BATCH:
        timeout_s = request.deadline_seconds or settings.fast_batch_default_deadline_seconds
        deadline_at = datetime.now(timezone.utc) + timedelta(seconds=timeout_s)

    try:
        await run_tracker.initialize_run(
            run_id=run_id,
            job_id=request.job_id,
            execution_mode=request.execution_mode,
            total_tasks=unique_count,
            deadline_at=deadline_at,
            context=request.context,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc

    # Envia la tarea a BackgroundTasks para que la procese de forma asincrona con la peticion
    background_tasks.add_task(
        orchestrator.create_tasks_from_request,
        request,
        run_id,
        deadline_at,
    )
    return JobAcceptedResponse(
        job_id=request.job_id,
        run_id=run_id,
        execution_mode=request.execution_mode,
        deadline_at=deadline_at,
    )


@routesScrapingTasks.get(
    "/runs/{run_id}",
    response_model=RunStateResponse,
    status_code=status.HTTP_200_OK,
)
async def get_run_status(
    run_id: str,
    run_tracker: Annotated[RunTrackingService, Depends(get_run_tracking_service)],
) -> RunStateResponse:
    """Devuelve el estado detallado, métricas, rutas S3/Parquet y errores de un run concreto."""
    run_state = await run_tracker.get_run_state(run_id)
    if run_state is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No se encontró la ejecución (run_id) '{run_id}'.",
        )
    return run_state


@routesScrapingTasks.get(
    "/jobs/{job_id}/runs",
    response_model=JobRunsListResponse,
    status_code=status.HTTP_200_OK,
)
async def list_job_runs(
    job_id: str,
    run_tracker: Annotated[RunTrackingService, Depends(get_run_tracking_service)],
    limit: int = Query(default=20, ge=1, le=200),
) -> JobRunsListResponse:
    """Lista las ejecuciones históricas y activas asociadas a un job_id reutilizable."""
    return await run_tracker.list_job_runs(job_id=job_id, limit=limit)
