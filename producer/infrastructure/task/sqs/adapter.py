from shared.logging import Logger
from shared import BatchResponse, ErrorsBatchResponse, SummaryBatchResponse
import aioboto3
from shared import ScrapingTask
from typing import List
from botocore.config import Config
from ..base import TaskProducer
from config.settings import settings

log = Logger("SQS Adapter")


class SQSAioBotoAdapter(TaskProducer):
    def __init__(self, endpoint_url: str, queue_url: str, region: str = "us-east-1"):
        self.endpoint_url = endpoint_url
        self.queue_url = queue_url
        self.region = region
        self.session = aioboto3.Session()
        self._client = None
        # SQS limita a 10 tareas por lote
        self.NUM_MAX_TASKS = min(settings.num_max_tasks, 10)

    async def _get_client(self):
        if self._client is None:
            config = Config(
                max_pool_connections=250,  # Sintonización para millones de peticiones
                retries={'max_attempts': 3, 'mode': 'standard'}
            )
            # Creamos el cliente una sola vez para reutilizar conexiones
            self._client = await self.session.client(
                "sqs",
                region_name=self.region,
                endpoint_url=self.endpoint_url,
                aws_access_key_id=settings.aws_access_key_id,
                aws_secret_access_key=settings.aws_secret_access_key,
                config=config
            ).__aenter__()
        return self._client

    async def send_batch(self, tasks: List[ScrapingTask]) -> BatchResponse:
        if len(tasks) > self.NUM_MAX_TASKS:
            raise ValueError(
                f"Lote demasiado grande: {len(tasks)} > {self.NUM_MAX_TASKS}"
            )

        task_map = {t.task_id: t for t in tasks}
        errors_report = []
        try:
            client = await self._get_client()

            # Crear tareas concurrentes
            entries = [
                {"Id": t.task_id, "MessageBody": t.model_dump_json()} for t in tasks
            ]
            response = await client.send_message_batch(
                QueueUrl=self.queue_url, Entries=entries
            )

            for fail in response.get("Failed", []):
                # Recuperamos la tarea original usando el ID que SQS nos devuelve
                original_task = task_map.get(fail["Id"])

                if original_task:
                    errors_report.append(
                        ErrorsBatchResponse(
                            task_id=original_task.task_id,
                            url=original_task.url,
                            reason=f"[{fail.get('Code')}] {fail.get('Message')}",
                            # Si es SenderFault (error del cliente/formato), no es reintentable
                            retryable=not fail.get("SenderFault", False),
                        )
                    )
        except Exception as e:
            log.error(
                "SQS send_batch failed",
                {
                    "error_type": type(e).__name__,
                    "batch_size": len(tasks),
                    "batch_id": tasks[0].batch_id,
                },
            )
            errors_report = [
                ErrorsBatchResponse(
                    task_id=t.task_id,
                    url=t.url,
                    reason=f"[Internal Error: {type(e).__name__}] {str(e)}",
                    retryable=True,
                )
                for t in tasks
            ]

        return BatchResponse(
            batch_id=tasks[0].batch_id,
            summary=SummaryBatchResponse(
                total=len(tasks),
                processed=len(tasks) - len(errors_report),
                failed=len(errors_report),
            ),
            errors=errors_report,
        )

    async def get_queue_metrics(self) -> dict:
        """Consulta en SQS el número aproximado de mensajes visibles, en vuelo y diferidos."""
        try:
            client = await self._get_client()
            response = await client.get_queue_attributes(
                QueueUrl=self.queue_url,
                AttributeNames=[
                    "ApproximateNumberOfMessages",
                    "ApproximateNumberOfMessagesNotVisible",
                    "ApproximateNumberOfMessagesDelayed",
                ],
            )
            attrs = response.get("Attributes", {})
            return {
                "available": True,
                "queue_url": self.queue_url,
                "visible": int(attrs.get("ApproximateNumberOfMessages", 0)),
                "in_flight": int(attrs.get("ApproximateNumberOfMessagesNotVisible", 0)),
                "delayed": int(attrs.get("ApproximateNumberOfMessagesDelayed", 0)),
            }
        except Exception as exc:
            return {
                "available": False,
                "queue_url": self.queue_url,
                "visible": 0,
                "in_flight": 0,
                "delayed": 0,
                "error": str(exc),
            }

    async def close(self) -> None:
        if self._client:
            await self._client.__aexit__(None, None, None)
