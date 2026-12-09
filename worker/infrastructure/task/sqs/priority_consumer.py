"""Consumidor compuesto SQS con prioridad estricta (fast_batch antes que batch)."""

from typing import List

from shared.logging import Logger
from shared.models import ScrapingTask
from ..base import BaseConsumer
from .adapter import SQSAioBotoAdapter

log = Logger("Priority SQS Consumer")


class PrioritySQSConsumer(BaseConsumer[ScrapingTask]):
    """
    Encapsula dos colas SQS (prioritaria y estándar) detrás de la interfaz BaseConsumer.
    Garantiza que las tareas fast_batch se drenen siempre primero aprovechando el mismo
    pool de concurrencia de workers sin duplicar contenedores.
    """

    def __init__(
        self,
        priority_consumer: SQSAioBotoAdapter,
        batch_consumer: SQSAioBotoAdapter,
        max_consecutive_priority_polls: int = 0,
    ):
        """
        Args:
            priority_consumer: Adaptador SQS de cola rápida (short-polling WaitTimeSeconds=0).
            batch_consumer: Adaptador SQS de cola estándar batch.
            max_consecutive_priority_polls: 0 aplica prioridad estricta; >0 cede un turno
                a batch tras N ciclos seguidos consumiendo prioridad (anti-starvation).
        """
        self.priority_consumer = priority_consumer
        self.batch_consumer = batch_consumer
        self.max_consecutive_priority_polls = max_consecutive_priority_polls
        self._consecutive_priority_polls = 0

    def _is_priority_task(self, task: ScrapingTask) -> bool:
        origin_queue = (task.context or {}).get("_sqs_queue_url")
        return origin_queue == self.priority_consumer.queue_url

    async def fetch(self, batch_size: int = 10) -> List[ScrapingTask]:
        """Consulta primero la cola prioritaria y, solo si está vacía, la cola estándar."""
        if (
            self.max_consecutive_priority_polls > 0
            and self._consecutive_priority_polls >= self.max_consecutive_priority_polls
        ):
            self._consecutive_priority_polls = 0
            batch_tasks = await self.batch_consumer.fetch(batch_size=batch_size)
            if batch_tasks:
                return batch_tasks

        priority_tasks = await self.priority_consumer.fetch(batch_size=batch_size)
        if priority_tasks:
            self._consecutive_priority_polls += 1
            return priority_tasks

        self._consecutive_priority_polls = 0
        return await self.batch_consumer.fetch(batch_size=batch_size)

    async def acknowledge(self, task: ScrapingTask) -> None:
        """Enruta el ACK individual a la cola SQS exacta de la que salió la tarea."""
        if self._is_priority_task(task):
            await self.priority_consumer.acknowledge(task)
        else:
            await self.batch_consumer.acknowledge(task)

    async def acknowledge_batch(self, tasks: List[ScrapingTask]) -> None:
        """Agrupa y confirma las tareas en lotes separados según su cola SQS de origen."""
        if not tasks:
            return

        priority_tasks = [t for t in tasks if self._is_priority_task(t)]
        batch_tasks = [t for t in tasks if not self._is_priority_task(t)]

        if priority_tasks:
            await self.priority_consumer.acknowledge_batch(priority_tasks)
        if batch_tasks:
            await self.batch_consumer.acknowledge_batch(batch_tasks)

    async def heartbeat(self, task: ScrapingTask, visibility_timeout: int = 60) -> None:
        """Actualiza el VisibilityTimeout en la cola SQS de origen de la tarea."""
        if self._is_priority_task(task):
            await self.priority_consumer.heartbeat(task, visibility_timeout=visibility_timeout)
        else:
            await self.batch_consumer.heartbeat(task, visibility_timeout=visibility_timeout)

    async def close(self) -> None:
        """Cierra limpiamente ambos adaptadores SQS."""
        await self.priority_consumer.close()
        await self.batch_consumer.close()
