"""Servicio ligero de telemetría de tráfico HTTP (Proxy residencial vs Directo 0€) en Redis."""

from datetime import datetime, timezone
from typing import Optional

import redis.asyncio as aioredis

from config.settings import settings
from shared.logging import Logger

log = Logger("Traffic Metrics")

PROXY_BYTES_TOTAL_KEY = "metrics:traffic:proxy:bytes:total"
PROXY_REQUESTS_TOTAL_KEY = "metrics:traffic:proxy:requests:total"
DIRECT_BYTES_TOTAL_KEY = "metrics:traffic:direct:bytes:total"
DIRECT_REQUESTS_TOTAL_KEY = "metrics:traffic:direct:requests:total"
PROXY_BYTES_DAILY_HASH = "metrics:traffic:proxy:bytes:daily"
PROXY_REQUESTS_DAILY_HASH = "metrics:traffic:proxy:requests:daily"
PROXY_BYTES_BY_DOMAIN_HASH = "metrics:traffic:proxy:bytes:by_domain"
PROXY_BYTES_BY_JOB_HASH = "metrics:traffic:proxy:bytes:by_job"
DIRECT_BYTES_BY_DOMAIN_HASH = "metrics:traffic:direct:bytes:by_domain"


class TrafficMetricsService:
    """Contabiliza bytes y peticiones HTTP en Redis con un único pipeline no bloqueante."""

    def __init__(
        self,
        redis_client: Optional[aioredis.Redis] = None,
        redis_host: str = settings.redis_host,
        redis_port: int = settings.redis_port,
        redis_password: str = settings.redis_password,
        redis_db: int = settings.redis_db,
    ):
        self._redis_client = redis_client
        self._redis_host = redis_host
        self._redis_port = redis_port
        self._redis_password = redis_password or None
        self._redis_db = redis_db
        self._owns_client = redis_client is None

    def _get_redis(self) -> aioredis.Redis:
        if self._redis_client is None:
            self._redis_client = aioredis.Redis(
                host=self._redis_host,
                port=self._redis_port,
                password=self._redis_password,
                db=self._redis_db,
                decode_responses=True,
                socket_connect_timeout=1.5,
                socket_timeout=1.5,
            )
            self._owns_client = True
        return self._redis_client

    async def record_response(
        self,
        *,
        domain: str,
        job_id: str,
        bytes_count: int,
        used_proxy: bool,
    ) -> None:
        """Registra en Redis los bytes descargados y peticiones realizadas sin bloquear ni fallar tareas."""
        safe_bytes = max(int(bytes_count), 0)
        clean_domain = (domain or "unknown").strip().lower()
        clean_job = (job_id or "unknown").strip()
        day_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")

        try:
            r = self._get_redis()
            async with r.pipeline(transaction=False) as pipe:
                if used_proxy:
                    pipe.incrby(PROXY_BYTES_TOTAL_KEY, safe_bytes)
                    pipe.incrby(PROXY_REQUESTS_TOTAL_KEY, 1)
                    pipe.hincrby(PROXY_BYTES_DAILY_HASH, day_str, safe_bytes)
                    pipe.hincrby(PROXY_REQUESTS_DAILY_HASH, day_str, 1)
                    pipe.hincrby(PROXY_BYTES_BY_DOMAIN_HASH, clean_domain, safe_bytes)
                    pipe.hincrby(PROXY_BYTES_BY_JOB_HASH, clean_job, safe_bytes)
                else:
                    pipe.incrby(DIRECT_BYTES_TOTAL_KEY, safe_bytes)
                    pipe.incrby(DIRECT_REQUESTS_TOTAL_KEY, 1)
                    pipe.hincrby(DIRECT_BYTES_BY_DOMAIN_HASH, clean_domain, safe_bytes)
                await pipe.execute()
        except Exception as exc:
            log.debug(f"No se pudo registrar telemetría de tráfico en Redis: {exc}")

    async def close(self) -> None:
        """Cierra el cliente Redis si es propiedad de esta instancia."""
        if self._owns_client and self._redis_client is not None:
            try:
                await self._redis_client.aclose()
            except Exception:
                pass
            self._redis_client = None
