"""Endpoints REST de telemetría y monitorización (/v1/monitor/*)."""

from typing import Annotated, Any, Dict, Optional

from fastapi import APIRouter, Depends, Query, status

from dependencies.dependencies import get_monitor_service
from scraping.services.monitor_service import MonitorService

monitor_router = APIRouter(
    prefix="/monitor",
    tags=["Monitorización y Observabilidad"],
)


@monitor_router.get(
    "/summary",
    status_code=status.HTTP_200_OK,
    summary="Resumen global en vivo (KPIs, salud de infraestructura, workers, SQS y proxy)",
)
async def get_monitor_summary(
    service: Annotated[MonitorService, Depends(get_monitor_service)],
    refresh: Annotated[bool, Query(description="Ignora caché TTL de 5s")] = False,
) -> Dict[str, Any]:
    return await service.get_summary(force_refresh=refresh)


@monitor_router.get(
    "/runs",
    status_code=status.HTTP_200_OK,
    summary="Listado paginado y filtrable de todas las ejecuciones (runs)",
)
async def get_monitor_runs(
    service: Annotated[MonitorService, Depends(get_monitor_service)],
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    run_status: Annotated[Optional[str], Query(alias="status")] = None,
    job_id: Annotated[Optional[str], Query()] = None,
    execution_mode: Annotated[Optional[str], Query()] = None,
) -> Dict[str, Any]:
    return await service.get_runs(
        limit=limit,
        offset=offset,
        status=run_status,
        job_id=job_id,
        execution_mode=execution_mode,
    )


@monitor_router.get(
    "/cluster",
    status_code=status.HTTP_200_OK,
    summary="Estado en vivo de Deployments, Pods y Nodos K3s (CPU/RAM)",
)
async def get_monitor_cluster(
    service: Annotated[MonitorService, Depends(get_monitor_service)],
    refresh: Annotated[bool, Query()] = False,
) -> Dict[str, Any]:
    return await service.get_cluster(force_refresh=refresh)


@monitor_router.get(
    "/queues",
    status_code=status.HTTP_200_OK,
    summary="Profundidad en vivo de las colas Amazon SQS (visibles, en vuelo, diferidos)",
)
async def get_monitor_queues(
    service: Annotated[MonitorService, Depends(get_monitor_service)],
    refresh: Annotated[bool, Query()] = False,
) -> Dict[str, Any]:
    return await service.get_queues(force_refresh=refresh)


@monitor_router.get(
    "/proxy-usage",
    status_code=status.HTTP_200_OK,
    summary="Consumo acumulado de tráfico proxy residencial vs directo (0€)",
)
async def get_monitor_proxy_usage(
    service: Annotated[MonitorService, Depends(get_monitor_service)],
    refresh: Annotated[bool, Query()] = False,
) -> Dict[str, Any]:
    return await service.get_proxy_usage(force_refresh=refresh)
