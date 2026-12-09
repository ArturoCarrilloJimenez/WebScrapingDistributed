import os
import sys
import pytest
import pytest_asyncio
from httpx import AsyncClient, ASGITransport
from moto import mock_aws
import boto3

# Add producer directory to path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

# Import application
from main import app
from config.settings import settings

from dependencies.dependencies import get_task_producer
from infrastructure.task.sqs.adapter import SQSAioBotoAdapter

# Fix pytest-asyncio strict warning
pytestmark = pytest.mark.asyncio


@pytest.fixture(scope="session", autouse=True)
def aws_credentials():
    """Mocked AWS Credentials for moto."""
    os.environ["AWS_ACCESS_KEY_ID"] = "testing"
    os.environ["AWS_SECRET_ACCESS_KEY"] = "testing"
    os.environ["AWS_SECURITY_TOKEN"] = "testing"
    os.environ["AWS_SESSION_TOKEN"] = "testing"
    os.environ["AWS_DEFAULT_REGION"] = "us-east-1"
    os.environ["SQS_QUEUE_URL"] = (
        "https://sqs.us-east-1.amazonaws.com/123456789012/test-queue"
    )


@pytest.fixture
def sqs_mock():
    """Start moto mock for SQS and create static, dynamic, and fast-priority test queues."""
    with mock_aws():
        client = boto3.client("sqs", region_name="us-east-1")
        queue_static = client.create_queue(QueueName="test-queue")
        queue_dynamic = client.create_queue(QueueName="test-queue-dynamic")
        queue_static_fast = client.create_queue(QueueName="test-queue-static-fast")
        queue_dynamic_fast = client.create_queue(QueueName="test-queue-dynamic-fast")

        # Update queue URLs
        settings.sqs_queue_url = queue_static["QueueUrl"]
        settings.sqs_queue_url_dynamic = queue_dynamic["QueueUrl"]
        settings.sqs_queue_url_static_fast = queue_static_fast["QueueUrl"]
        settings.sqs_queue_url_dynamic_fast = queue_dynamic_fast["QueueUrl"]

        # Override FastAPI dependencies
        from dependencies.dependencies import (
            get_task_producer,
            get_task_producer_dynamic,
            get_task_producer_static_fast,
            get_task_producer_dynamic_fast,
            get_run_tracking_service,
        )
        from infrastructure.database.run_repository import PostgresRunRepository
        from scraping.services.run_tracking_service import RunTrackingService

        adapter_static = SQSAioBotoAdapter(
            endpoint_url=None, queue_url=queue_static["QueueUrl"], region="us-east-1"
        )
        adapter_dynamic = SQSAioBotoAdapter(
            endpoint_url=None, queue_url=queue_dynamic["QueueUrl"], region="us-east-1"
        )
        adapter_static_fast = SQSAioBotoAdapter(
            endpoint_url=None, queue_url=queue_static_fast["QueueUrl"], region="us-east-1"
        )
        adapter_dynamic_fast = SQSAioBotoAdapter(
            endpoint_url=None, queue_url=queue_dynamic_fast["QueueUrl"], region="us-east-1"
        )

        # Repositorio en memoria limpio por test (sin tocar Redis/Postgres reales)
        isolated_run_repo = PostgresRunRepository(pool=None)
        isolated_run_tracker = RunTrackingService(
            repository=isolated_run_repo,
            redis_client=None,
        )
        # Desactivamos conexión real a Redis en el fixture base para evitar timeouts de red
        isolated_run_tracker._get_redis = lambda: (_ for _ in ()).throw(ConnectionError("Redis disabled in unit test"))

        app.dependency_overrides[get_task_producer] = lambda: adapter_static
        app.dependency_overrides[get_task_producer_dynamic] = lambda: adapter_dynamic
        app.dependency_overrides[get_task_producer_static_fast] = lambda: adapter_static_fast
        app.dependency_overrides[get_task_producer_dynamic_fast] = lambda: adapter_dynamic_fast
        app.dependency_overrides[get_run_tracking_service] = lambda: isolated_run_tracker

        yield client

        app.dependency_overrides.clear()


@pytest_asyncio.fixture(scope="function")
async def async_client():
    """Async HTTP client for FastAPI app."""
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as client:
        yield client
