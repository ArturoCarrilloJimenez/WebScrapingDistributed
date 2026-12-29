from typing import Annotated, Optional

from config.settings import settings
from infrastructure.task.sqs.adapter import SQSAioBotoAdapter
from infrastructure.task.base import TaskProducer
from infrastructure.database import (
    DatabaseConnectionManager,
    PostgresDomainPolicyRepository,
    PostgresRunRepository,
)
from infrastructure.k8s import K8sMonitorClient
from scraping.services.scraping_service import ScrapingOrchestrator
from scraping.services.domain_policy_service import DomainPolicyService
from scraping.services.run_tracking_service import RunTrackingService
from scraping.services.monitor_service import MonitorService
from fastapi import Depends

_adapter_sqs_instance = SQSAioBotoAdapter(
    endpoint_url=settings.sqs_endpoint_url,
    queue_url=settings.sqs_queue_url,
    region=settings.default_region_aws,
)

_adapter_sqs_dinamic_instance = SQSAioBotoAdapter(
    endpoint_url=settings.sqs_endpoint_url,
    queue_url=settings.sqs_queue_url_dynamic,
    region=settings.default_region_aws,
)

_adapter_sqs_static_fast_instance: Optional[SQSAioBotoAdapter] = (
    SQSAioBotoAdapter(
        endpoint_url=settings.sqs_endpoint_url,
        queue_url=settings.sqs_queue_url_static_fast,
        region=settings.default_region_aws,
    )
    if settings.sqs_queue_url_static_fast
    else None
)

_adapter_sqs_dynamic_fast_instance: Optional[SQSAioBotoAdapter] = (
    SQSAioBotoAdapter(
        endpoint_url=settings.sqs_endpoint_url,
        queue_url=settings.sqs_queue_url_dynamic_fast,
        region=settings.default_region_aws,
    )
    if settings.sqs_queue_url_dynamic_fast
    else None
)

_db_manager_instance = DatabaseConnectionManager(settings=settings)
_postgres_repo_instance = PostgresDomainPolicyRepository(pool=None)
_domain_policy_service_instance = DomainPolicyService(
    repository=_postgres_repo_instance
)
_run_repository_instance = PostgresRunRepository(pool=None)
_run_tracking_service_instance = RunTrackingService(
    repository=_run_repository_instance,
    redis_host=settings.redis_host,
    redis_port=settings.redis_port,
    redis_password=settings.redis_password,
    redis_db=settings.redis_db,
)
_k8s_monitor_client_instance = K8sMonitorClient(namespace=settings.k8s_namespace)
_monitor_service_instance = MonitorService(
    run_repository=_run_repository_instance,
    domain_policy_service=_domain_policy_service_instance,
    db_manager=_db_manager_instance,
    k8s_client=_k8s_monitor_client_instance,
    sqs_adapters={
        "static": _adapter_sqs_instance,
        "dynamic": _adapter_sqs_dinamic_instance,
        "static_fast": _adapter_sqs_static_fast_instance,
        "dynamic_fast": _adapter_sqs_dynamic_fast_instance,
    },
    redis_host=settings.redis_host,
    redis_port=settings.redis_port,
    redis_password=settings.redis_password,
    redis_db=settings.redis_db,
    cache_ttl_seconds=settings.monitor_cache_ttl_seconds,
    proxy_budget_gb=settings.proxy_budget_gb,
    run_tracking_service=_run_tracking_service_instance,
)


# Proveedores de Infraestructura
def get_task_producer() -> TaskProducer:
    return _adapter_sqs_instance


def get_task_producer_dynamic() -> TaskProducer:
    return _adapter_sqs_dinamic_instance


def get_task_producer_static_fast() -> Optional[TaskProducer]:
    return _adapter_sqs_static_fast_instance


def get_task_producer_dynamic_fast() -> Optional[TaskProducer]:
    return _adapter_sqs_dynamic_fast_instance


def get_db_connection_manager() -> DatabaseConnectionManager:
    return _db_manager_instance


def get_domain_policy_repository() -> PostgresDomainPolicyRepository:
    return _postgres_repo_instance


def get_domain_policy_service() -> DomainPolicyService:
    return _domain_policy_service_instance


def get_run_repository() -> PostgresRunRepository:
    return _run_repository_instance


def get_run_tracking_service() -> RunTrackingService:
    return _run_tracking_service_instance


def get_monitor_service() -> MonitorService:
    return _monitor_service_instance


# Proveedor de Lógica de Negocio (Orquestador)
def get_scraping_orchestrator(
    producer_static: Annotated[TaskProducer, Depends(get_task_producer)],
    producer_dynamic: Annotated[TaskProducer, Depends(get_task_producer_dynamic)],
    domain_policy_service: Annotated[DomainPolicyService, Depends(get_domain_policy_service)],
    producer_static_fast: Annotated[Optional[TaskProducer], Depends(get_task_producer_static_fast)],
    producer_dynamic_fast: Annotated[Optional[TaskProducer], Depends(get_task_producer_dynamic_fast)],
) -> ScrapingOrchestrator:
    return ScrapingOrchestrator(
        adapter_static=producer_static,
        adapter_dynamic=producer_dynamic,
        domain_policy_service=domain_policy_service,
        adapter_static_fast=producer_static_fast,
        adapter_dynamic_fast=producer_dynamic_fast,
    )
