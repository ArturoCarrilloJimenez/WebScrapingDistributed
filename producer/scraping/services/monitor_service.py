"""Servicio centralizado de telemetría y observabilidad del ecosistema WebScrapingDistributed."""

import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import redis.asyncio as aioredis

from config.settings import settings
from infrastructure.database.connection import DatabaseConnectionManager
from infrastructure.database.run_repository import RunRepositoryInterface
from infrastructure.k8s.monitor_client import K8sMonitorClient
from infrastructure.task.sqs.adapter import SQSAioBotoAdapter
from scraping.services.domain_policy_service import DomainPolicyService
from scraping.services.run_tracking_service import RunTrackingService
from shared import RunStateResponse
from shared.logging import Logger

logger = Logger("MonitorService")

PROXY_BYTES_TOTAL_KEY = "metrics:traffic:proxy:bytes:total"
PROXY_REQUESTS_TOTAL_KEY = "metrics:traffic:proxy:requests:total"
DIRECT_BYTES_TOTAL_KEY = "metrics:traffic:direct:bytes:total"
DIRECT_REQUESTS_TOTAL_KEY = "metrics:traffic:direct:requests:total"
PROXY_BYTES_DAILY_HASH = "metrics:traffic:proxy:bytes:daily"
PROXY_REQUESTS_DAILY_HASH = "metrics:traffic:proxy:requests:daily"
PROXY_BYTES_BY_DOMAIN_HASH = "metrics:traffic:proxy:bytes:by_domain"
PROXY_BYTES_BY_JOB_HASH = "metrics:traffic:proxy:bytes:by_job"
DIRECT_BYTES_BY_DOMAIN_HASH = "metrics:traffic:direct:bytes:by_domain"

BYTES_PER_MB = 1024.0 * 1024.0
BYTES_PER_GB = 1024.0 * 1024.0 * 1024.0


class MonitorService:
    """Agrega estado de PostgreSQL, Redis, SQS y Kubernetes con caché TTL para proteger cuotas."""

    def __init__(
        self,
        *,
        run_repository: RunRepositoryInterface,
        domain_policy_service: DomainPolicyService,
        db_manager: DatabaseConnectionManager,
        k8s_client: K8sMonitorClient,
        sqs_adapters: Dict[str, Optional[SQSAioBotoAdapter]],
        redis_host: str = settings.redis_host,
        redis_port: int = settings.redis_port,
        redis_password: Optional[str] = settings.redis_password,
        redis_db: int = settings.redis_db,
        cache_ttl_seconds: float = settings.monitor_cache_ttl_seconds,
        proxy_budget_gb: float = settings.proxy_budget_gb,
        redis_client: Optional[aioredis.Redis] = None,
        run_tracking_service: Optional[RunTrackingService] = None,
    ):
        self._run_repo = run_repository
        self._domain_service = domain_policy_service
        self._db_manager = db_manager
        self._k8s_client = k8s_client
        self._sqs_adapters = sqs_adapters
        self._redis_host = redis_host
        self._redis_port = redis_port
        self._redis_password = redis_password or None
        self._redis_db = redis_db
        self._cache_ttl = max(cache_ttl_seconds, 0.0)
        self._proxy_budget_gb = max(proxy_budget_gb, 0.01)
        self._redis_client = redis_client
        self._owns_redis = redis_client is None
        self._run_tracking_service = run_tracking_service
        self._cache: Dict[str, tuple[float, Any]] = {}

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
            self._owns_redis = True
        return self._redis_client

    def _get_cached(self, key: str, force_refresh: bool = False) -> Optional[Any]:
        if force_refresh or self._cache_ttl <= 0:
            return None
        entry = self._cache.get(key)
        if entry is None:
            return None
        ts, value = entry
        if (time.monotonic() - ts) <= self._cache_ttl:
            return value
        return None

    def _set_cached(self, key: str, value: Any) -> Any:
        self._cache[key] = (time.monotonic(), value)
        return value

    async def get_cluster(self, force_refresh: bool = False) -> Dict[str, Any]:
        """Devuelve estado de Deployments, Pods y Nodos K3s con caché TTL."""
        cached = self._get_cached("cluster", force_refresh)
        if cached is not None:
            return cached
        snapshot = await self._k8s_client.get_cluster_snapshot()
        return self._set_cached("cluster", snapshot)

    async def get_queues(self, force_refresh: bool = False) -> Dict[str, Any]:
        """Consulta el estado de las colas SQS configuradas (visibles, en vuelo y diferidos)."""
        cached = self._get_cached("queues", force_refresh)
        if cached is not None:
            return cached

        queues: List[Dict[str, Any]] = []
        total_visible = 0
        total_in_flight = 0
        total_delayed = 0

        for name, adapter in self._sqs_adapters.items():
            if adapter is None:
                queues.append(
                    {
                        "name": name,
                        "configured": False,
                        "available": False,
                        "visible": 0,
                        "in_flight": 0,
                        "delayed": 0,
                    }
                )
                continue

            metrics = await adapter.get_queue_metrics()
            total_visible += int(metrics.get("visible", 0))
            total_in_flight += int(metrics.get("in_flight", 0))
            total_delayed += int(metrics.get("delayed", 0))
            queues.append({"name": name, "configured": True, **metrics})

        result = {
            "queues": queues,
            "totals": {
                "visible": total_visible,
                "in_flight": total_in_flight,
                "delayed": total_delayed,
            },
        }
        return self._set_cached("queues", result)

    async def get_proxy_usage(self, force_refresh: bool = False) -> Dict[str, Any]:
        """Lee de Redis el consumo acumulado de proxy residencial vs tráfico directo (0€)."""
        cached = self._get_cached("proxy_usage", force_refresh)
        if cached is not None:
            return cached

        try:
            r = self._get_redis()
            async with r.pipeline(transaction=False) as pipe:
                pipe.get(PROXY_BYTES_TOTAL_KEY)
                pipe.get(PROXY_REQUESTS_TOTAL_KEY)
                pipe.get(DIRECT_BYTES_TOTAL_KEY)
                pipe.get(DIRECT_REQUESTS_TOTAL_KEY)
                pipe.hgetall(PROXY_BYTES_DAILY_HASH)
                pipe.hgetall(PROXY_REQUESTS_DAILY_HASH)
                pipe.hgetall(PROXY_BYTES_BY_DOMAIN_HASH)
                pipe.hgetall(PROXY_BYTES_BY_JOB_HASH)
                pipe.hgetall(DIRECT_BYTES_BY_DOMAIN_HASH)
                results = await pipe.execute()

            proxy_bytes = int(results[0] or 0)
            proxy_reqs = int(results[1] or 0)
            direct_bytes = int(results[2] or 0)
            direct_reqs = int(results[3] or 0)
            daily_bytes_raw: Dict[str, str] = results[4] or {}
            daily_reqs_raw: Dict[str, str] = results[5] or {}
            by_domain_raw: Dict[str, str] = results[6] or {}
            by_job_raw: Dict[str, str] = results[7] or {}
            direct_domain_raw: Dict[str, str] = results[8] or {}

            proxy_gb = round(proxy_bytes / BYTES_PER_GB, 4)
            budget_percent = round(min((proxy_gb / self._proxy_budget_gb) * 100.0, 100.0), 2)

            daily = [
                {
                    "date": day,
                    "bytes": int(b_val),
                    "mb": round(int(b_val) / BYTES_PER_MB, 3),
                    "requests": int(daily_reqs_raw.get(day, 0)),
                }
                for day, b_val in sorted(daily_bytes_raw.items())
            ][-30:]

            by_domain = sorted(
                [
                    {
                        "domain": dom,
                        "bytes": int(b_val),
                        "mb": round(int(b_val) / BYTES_PER_MB, 3),
                    }
                    for dom, b_val in by_domain_raw.items()
                ],
                key=lambda x: x["bytes"],
                reverse=True,
            )[:25]

            by_job = sorted(
                [
                    {
                        "job_id": jid,
                        "bytes": int(b_val),
                        "mb": round(int(b_val) / BYTES_PER_MB, 3),
                    }
                    for jid, b_val in by_job_raw.items()
                ],
                key=lambda x: x["bytes"],
                reverse=True,
            )[:25]

            direct_by_domain = sorted(
                [
                    {
                        "domain": dom,
                        "bytes": int(b_val),
                        "mb": round(int(b_val) / BYTES_PER_MB, 3),
                    }
                    for dom, b_val in direct_domain_raw.items()
                ],
                key=lambda x: x["bytes"],
                reverse=True,
            )[:25]

            data = {
                "available": True,
                "budget_gb": self._proxy_budget_gb,
                "proxy_bytes_total": proxy_bytes,
                "proxy_mb_total": round(proxy_bytes / BYTES_PER_MB, 3),
                "proxy_gb_total": proxy_gb,
                "budget_used_percent": budget_percent,
                "remaining_gb": round(max(self._proxy_budget_gb - proxy_gb, 0.0), 4),
                "proxy_requests_total": proxy_reqs,
                "direct_bytes_total": direct_bytes,
                "direct_mb_total": round(direct_bytes / BYTES_PER_MB, 3),
                "direct_requests_total": direct_reqs,
                "daily": daily,
                "by_domain": by_domain,
                "by_job": by_job,
                "direct_by_domain": direct_by_domain,
            }
        except Exception as exc:
            logger.debug(f"No se pudo leer consumo de proxy desde Redis: {exc}")
            data = {
                "available": False,
                "error": str(exc),
                "budget_gb": self._proxy_budget_gb,
                "proxy_bytes_total": 0,
                "proxy_mb_total": 0.0,
                "proxy_gb_total": 0.0,
                "budget_used_percent": 0.0,
                "remaining_gb": self._proxy_budget_gb,
                "proxy_requests_total": 0,
                "direct_bytes_total": 0,
                "direct_mb_total": 0.0,
                "direct_requests_total": 0,
                "daily": [],
                "by_domain": [],
                "by_job": [],
                "direct_by_domain": [],
            }

        return self._set_cached("proxy_usage", data)

    async def get_redis_robots_domains(self, limit: int = 100) -> List[str]:
        """Escanea dominios con robots.txt actualmente cacheados en Redis."""
        domains: List[str] = []
        try:
            r = self._get_redis()
            async for key in r.scan_iter(match="robots:*", count=100):
                domains.append(str(key).replace("robots:", "", 1))
                if len(domains) >= limit:
                    break
            domains.sort()
        except Exception as exc:
            logger.debug(f"No se pudieron listar claves robots:* en Redis: {exc}")
        return domains

    async def _sync_runs_with_redis(self, runs: List[RunStateResponse]) -> List[RunStateResponse]:
        """Fusiona runs no terminales con sus contadores vivos en Redis."""
        if self._run_tracking_service is None:
            return runs
        synced: List[RunStateResponse] = []
        for run in runs:
            if run.is_terminal:
                synced.append(run)
            else:
                synced.append(await self._run_tracking_service.sync_run_with_redis(run))
        return synced

    async def get_runs(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        status: Optional[str] = None,
        job_id: Optional[str] = None,
        execution_mode: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Lista runs paginados y filtrables desde PostgreSQL fusionados con Redis en vivo."""
        runs, total = await self._run_repo.list_recent_runs(
            limit=limit,
            offset=offset,
            status=status,
            job_id=job_id,
            execution_mode=execution_mode,
        )
        runs = await self._sync_runs_with_redis(runs)
        return {
            "total": total,
            "limit": limit,
            "offset": offset,
            "runs": [r.model_dump(mode="json") for r in runs],
        }

    async def get_summary(self, force_refresh: bool = False) -> Dict[str, Any]:
        """Devuelve un resumen completo para la vista Overview y polling rápido."""
        cached = self._get_cached("summary", force_refresh)
        if cached is not None:
            return cached

        if self._run_tracking_service is not None:
            recent_runs, _ = await self._run_repo.list_recent_runs(limit=50, offset=0)
            await self._sync_runs_with_redis(recent_runs)

        runs_stats = await self._run_repo.get_runs_summary_stats()
        cluster = await self.get_cluster(force_refresh=force_refresh)
        queues = await self.get_queues(force_refresh=force_refresh)
        proxy_usage = await self.get_proxy_usage(force_refresh=force_refresh)
        policies = self._domain_service.list_policies()

        redis_ok = False
        try:
            redis_ok = bool(await self._get_redis().ping())
        except Exception:
            redis_ok = False

        # Conteo rápido de workers activos
        deps = {d["name"]: d for d in cluster.get("deployments", [])}
        static_dep = deps.get("worker-static", {})
        dynamic_dep = deps.get("worker-dynamic", {})

        summary = {
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "health": {
                "postgres": self._db_manager.pool is not None,
                "redis": redis_ok,
                "k8s_api": cluster.get("available", False),
                "sqs": any(q.get("available") for q in queues.get("queues", [])),
            },
            "runs": runs_stats,
            "workers": {
                "static_ready": static_dep.get("ready", 0),
                "static_desired": static_dep.get("desired", 0),
                "dynamic_ready": dynamic_dep.get("ready", 0),
                "dynamic_desired": dynamic_dep.get("desired", 0),
            },
            "queues": queues.get("totals", {}),
            "proxy": {
                "budget_gb": proxy_usage.get("budget_gb", self._proxy_budget_gb),
                "proxy_gb_total": proxy_usage.get("proxy_gb_total", 0.0),
                "proxy_mb_total": proxy_usage.get("proxy_mb_total", 0.0),
                "budget_used_percent": proxy_usage.get("budget_used_percent", 0.0),
                "remaining_gb": proxy_usage.get("remaining_gb", self._proxy_budget_gb),
                "proxy_requests_total": proxy_usage.get("proxy_requests_total", 0),
                "direct_requests_total": proxy_usage.get("direct_requests_total", 0),
            },
            "nodes": cluster.get("nodes", []),
            "domain_policies_count": len(policies),
        }
        return self._set_cached("summary", summary)

    async def close(self) -> None:
        if self._owns_redis and self._redis_client is not None:
            try:
                await self._redis_client.aclose()
            except Exception:
                pass
            self._redis_client = None
