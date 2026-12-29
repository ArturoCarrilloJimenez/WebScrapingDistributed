import asyncio

from config.settings import ProxyMode, settings
from infrastructure.task.sqs.adapter import SQSAioBotoAdapter
from infrastructure.task.sqs.priority_consumer import PrioritySQSConsumer
from infrastructure.task.base import BaseConsumer
from infrastructure.network.client import SecureNetworkClient
from infrastructure.network.proxy import StaticPoolProxyProvider, BackconnectProxyProvider
from infrastructure.storage.base import BaseStorageRepository
from infrastructure.storage.s3.adapter import S3StorageRepository
from infrastructure.cache import BaseCacheAdapter, RedisCacheAdapter
from scraping.services.storage_buffer import JobBufferService
from scraping.services.run_reporter import WorkerRunReporter
from scraping.services.traffic_metrics import TrafficMetricsService
from scraping.security import HoneypotGuard, DomainRateLimiter, RobotsCacheService
from scraping.parsers.extractor import UniversalDOMExtractor
from scraping.parsers.factory import ParserFactory
from scraping.controller import WorkerController


# Instancias Únicas (Singletons de Infraestructura)
def _build_task_consumer() -> BaseConsumer:
    if settings.sqs_priority_queue_url:
        priority_adapter = SQSAioBotoAdapter(
            endpoint_url=settings.sqs_endpoint_url,
            queue_url=settings.sqs_priority_queue_url,
            region=settings.sqs_region,
            wait_time_seconds=0,
        )
        batch_adapter = SQSAioBotoAdapter(
            endpoint_url=settings.sqs_endpoint_url,
            queue_url=settings.sqs_queue_url,
            region=settings.sqs_region,
            wait_time_seconds=settings.sqs_batch_wait_time_seconds,
        )
        return PrioritySQSConsumer(
            priority_consumer=priority_adapter,
            batch_consumer=batch_adapter,
            max_consecutive_priority_polls=settings.sqs_max_consecutive_priority_polls,
        )
    return SQSAioBotoAdapter(
        endpoint_url=settings.sqs_endpoint_url,
        queue_url=settings.sqs_queue_url,
        region=settings.sqs_region,
    )


_adapter_sqs_instance: BaseConsumer = _build_task_consumer()

_adapter_s3_instance = S3StorageRepository(
    endpoint_url=settings.raw_s3_endpoint_url,
    bucket_name=settings.raw_s3_bucket_name,
    prefix_raw_data=settings.s3_prefix_raw_data,
    region=settings.raw_s3_region
)

_cache_adapter_instance = RedisCacheAdapter(
    host=settings.redis_host,
    port=settings.redis_port,
    password=settings.redis_password,
    db=settings.redis_db,
)

_job_buffer_service_instance = None
_rate_limiter_instance = None
_robots_service_instance = None
_run_reporter_instance = None
_traffic_metrics_instance = None


def get_traffic_metrics() -> TrafficMetricsService:
    global _traffic_metrics_instance
    if _traffic_metrics_instance is None:
        _traffic_metrics_instance = TrafficMetricsService(
            redis_host=settings.redis_host,
            redis_port=settings.redis_port,
            redis_password=settings.redis_password,
            redis_db=settings.redis_db,
        )
    return _traffic_metrics_instance


def get_run_reporter() -> WorkerRunReporter:
    global _run_reporter_instance
    if _run_reporter_instance is None:
        _run_reporter_instance = WorkerRunReporter(
            redis_host=settings.redis_host,
            redis_port=settings.redis_port,
            redis_password=settings.redis_password,
            redis_db=settings.redis_db,
        )
    return _run_reporter_instance


def get_task_consumer() -> BaseConsumer:
    return _adapter_sqs_instance


def get_storage_repository() -> BaseStorageRepository:
    return _adapter_s3_instance


def get_cache_adapter() -> BaseCacheAdapter:
    return _cache_adapter_instance


def get_secure_network_client() -> SecureNetworkClient:
    if not settings.proxy_enabled:
        return SecureNetworkClient(
            proxy_provider=None,
            max_pool_size=settings.proxy_max_pool_size,
            idle_timeout=settings.proxy_idle_timeout,
            max_requests_per_session=settings.proxy_max_requests_per_session,
            min_requests_per_session=settings.proxy_min_requests_per_session
        )

    # Configuramos el proveedor de proxies según el modo seleccionado en la configuración
    if settings.proxy_mode == ProxyMode.STATIC_POOL:
        raw_list = settings.proxy_static_list or ""
        proxy_urls = [url.strip() for url in raw_list.split(",") if url.strip()]
        provider = StaticPoolProxyProvider(
            proxy_urls=proxy_urls,
            check_interval=settings.proxy_static_check_interval,
            idle_threshold=settings.proxy_static_idle_threshold
        )
    else:
        provider = BackconnectProxyProvider(settings.proxy_url or None)

    return SecureNetworkClient(
        proxy_provider=provider,
        max_pool_size=settings.proxy_max_pool_size,
        idle_timeout=settings.proxy_idle_timeout,
        max_requests_per_session=settings.proxy_max_requests_per_session,
        min_requests_per_session=settings.proxy_min_requests_per_session
    )


_honeypot_guard_instance = HoneypotGuard()
_dom_extractor_instance = UniversalDOMExtractor(honeypot_guard=_honeypot_guard_instance)


def get_honeypot_guard() -> HoneypotGuard:
    return _honeypot_guard_instance


def get_dom_extractor() -> UniversalDOMExtractor:
    return _dom_extractor_instance


def get_domain_rate_limiter() -> DomainRateLimiter:
    global _rate_limiter_instance
    if _rate_limiter_instance is None:
        _rate_limiter_instance = DomainRateLimiter(cache_adapter=get_cache_adapter())
    return _rate_limiter_instance


def get_robots_cache_service() -> RobotsCacheService:
    global _robots_service_instance
    if _robots_service_instance is None:
        _robots_service_instance = RobotsCacheService(
            cache_adapter=get_cache_adapter(),
            network_client=get_secure_network_client(),
        )
    return _robots_service_instance


def get_parser_factory() -> ParserFactory:
    # La factoría se alimenta del cliente centralizado de red, extractor y gobernanza de subconsultas
    network_client = get_secure_network_client()
    extractor = get_dom_extractor()
    return ParserFactory(
        network_client=network_client,
        extractor=extractor,
        rate_limiter=get_domain_rate_limiter(),
        robots_service=get_robots_cache_service(),
        traffic_metrics=get_traffic_metrics(),
    )


def get_worker_controller(max_concurrency: int = settings.worker_num_max_concurrent_tasks) -> WorkerController:
    # Resolvemos limpiamente el grafo de dependencias del sistema
    consumer = get_task_consumer()
    parser_factory = get_parser_factory()
    rate_limiter = get_domain_rate_limiter()
    robots_service = get_robots_cache_service()
    run_reporter = get_run_reporter()

    controller = WorkerController(
        consumer=consumer,
        parser_factory=parser_factory,
        max_concurrency=max_concurrency,
        rate_limiter=rate_limiter,
        robots_service=robots_service,
        run_reporter=run_reporter,
    )

    controller.buffer_service = get_job_buffer_service(controller.ack_queue)
    return controller


def get_job_buffer_service(ack_queue: asyncio.Queue) -> JobBufferService:
    global _job_buffer_service_instance
    if _job_buffer_service_instance is None:
        _job_buffer_service_instance = JobBufferService(
            repository=get_storage_repository(),
            ack_queue=ack_queue,
            max_bytes=3 * 1024 * 1024,
            max_seconds=60.0,
            fast_max_seconds=settings.fast_batch_buffer_max_seconds,
            fast_max_records=settings.fast_batch_buffer_max_records,
            run_reporter=get_run_reporter(),
        )
    return _job_buffer_service_instance
