"""Tests unitarios para TrafficMetricsService (tracking proxy vs directo en Redis)."""

from unittest.mock import AsyncMock, MagicMock
import pytest

from scraping.services.traffic_metrics import (
    DIRECT_BYTES_BY_DOMAIN_HASH,
    DIRECT_BYTES_TOTAL_KEY,
    DIRECT_REQUESTS_TOTAL_KEY,
    PROXY_BYTES_BY_DOMAIN_HASH,
    PROXY_BYTES_BY_JOB_HASH,
    PROXY_BYTES_DAILY_HASH,
    PROXY_BYTES_TOTAL_KEY,
    PROXY_REQUESTS_DAILY_HASH,
    PROXY_REQUESTS_TOTAL_KEY,
    TrafficMetricsService,
)

pytestmark = pytest.mark.asyncio


class _FakePipeline:
    def __init__(self):
        self.ops = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        return None

    def incrby(self, key: str, amount: int):
        self.ops.append(("incrby", key, amount))

    def hincrby(self, name: str, key: str, amount: int):
        self.ops.append(("hincrby", name, key, amount))

    async def execute(self):
        return [1] * len(self.ops)


async def test_record_proxy_response_updates_proxy_counters():
    pipe = _FakePipeline()
    redis_mock = MagicMock()
    redis_mock.pipeline.return_value = pipe

    svc = TrafficMetricsService(redis_client=redis_mock)
    await svc.record_response(
        domain="Example.COM",
        job_id="job-01",
        bytes_count=4096,
        used_proxy=True,
    )

    assert ("incrby", PROXY_BYTES_TOTAL_KEY, 4096) in pipe.ops
    assert ("incrby", PROXY_REQUESTS_TOTAL_KEY, 1) in pipe.ops
    assert ("hincrby", PROXY_BYTES_BY_DOMAIN_HASH, "example.com", 4096) in pipe.ops
    assert ("hincrby", PROXY_BYTES_BY_JOB_HASH, "job-01", 4096) in pipe.ops
    assert any(op[0] == "hincrby" and op[1] == PROXY_BYTES_DAILY_HASH and op[3] == 4096 for op in pipe.ops)
    assert any(op[0] == "hincrby" and op[1] == PROXY_REQUESTS_DAILY_HASH and op[3] == 1 for op in pipe.ops)


async def test_record_direct_response_updates_direct_counters():
    pipe = _FakePipeline()
    redis_mock = MagicMock()
    redis_mock.pipeline.return_value = pipe

    svc = TrafficMetricsService(redis_client=redis_mock)
    await svc.record_response(
        domain="www.sec.gov",
        job_id="sec-8k",
        bytes_count=2048,
        used_proxy=False,
    )

    assert ("incrby", DIRECT_BYTES_TOTAL_KEY, 2048) in pipe.ops
    assert ("incrby", DIRECT_REQUESTS_TOTAL_KEY, 1) in pipe.ops
    assert ("hincrby", DIRECT_BYTES_BY_DOMAIN_HASH, "www.sec.gov", 2048) in pipe.ops
    assert not any(op[1] == PROXY_BYTES_TOTAL_KEY for op in pipe.ops)


async def test_record_response_swallows_redis_errors():
    redis_mock = MagicMock()
    redis_mock.pipeline.side_effect = ConnectionError("Redis unreachable")

    svc = TrafficMetricsService(redis_client=redis_mock)
    # No debe lanzar excepción
    await svc.record_response(
        domain="example.com",
        job_id="job-01",
        bytes_count=100,
        used_proxy=True,
    )
