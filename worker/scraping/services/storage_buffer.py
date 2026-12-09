import time
import asyncio
import uuid
from typing import Dict, Optional, Set
from shared.logging import Logger
from shared.models.run_state import ExecutionMode

from infrastructure.storage.base import BaseStorageRepository
from scraping.interfaces.interfaces import Buffer, ParseResult
from scraping.services.run_reporter import WorkerRunReporter

log = Logger("Storage Buffer Service")


class JobBufferService:
    def __init__(
        self,
        repository: BaseStorageRepository,
        ack_queue: asyncio.Queue,
        max_bytes: int = 3 * 1024 * 1024,  # 3 MB por defecto (modo batch)
        max_seconds: float = 60.0,         # 60 segundos por defecto (modo batch)
        worker_id: str = f"worker-{uuid.uuid4().hex[:6]}",
        fast_max_seconds: float = 2.0,     # 2 segundos máximo en modo fast_batch
        fast_max_records: int = 10,        # Flush rápido cada 10 registros en modo fast_batch
        run_reporter: Optional[WorkerRunReporter] = None,
    ):
        self.repository = repository
        self.ack_queue = ack_queue
        self.max_bytes = max_bytes
        self.max_seconds = max_seconds
        self.fast_max_seconds = fast_max_seconds
        self.fast_max_records = fast_max_records
        self.worker_id = worker_id
        self.run_reporter = run_reporter

        self._lock = asyncio.Lock()
        self._buffers: Dict[str, Buffer] = {}

        # Tarea de fondo para limpiar buffers inactivos (evita que se queden huérfanos)
        self._ticker_task = None

        self._background_tasks: Set[asyncio.Task] = set()

    @staticmethod
    def _build_buffer_key(job_id: str, run_id: Optional[str], execution_mode: ExecutionMode) -> str:
        """Agrupa buffers por (job_id, run_id) en fast_batch y por job_id en batch."""
        if execution_mode == ExecutionMode.FAST_BATCH and run_id:
            return f"{job_id}::run::{run_id}"
        return job_id

    def _buffer_time_limit(self, buffer: Buffer) -> float:
        return (
            self.fast_max_seconds
            if buffer.execution_mode == ExecutionMode.FAST_BATCH
            else self.max_seconds
        )

    async def add_record(self, result: ParseResult) -> None:
        """
        Acumula los resultados en RAM.
        Serializa a JSON de forma inmediata para calcular el tamaño real en bytes
        y amortizar el coste de CPU antes del volcado masivo.
        """
        if self._ticker_task is None:
            self._ticker_task = asyncio.create_task(self._start_ticker_loop())

        job_id = result.task.job_id
        run_id = result.task.run_id
        execution_mode = result.task.execution_mode
        buffer_key = self._build_buffer_key(job_id, run_id, execution_mode)

        try:
            # Serialización inmediata (estrategia Big Tech para evitar picos de latencia en I/O)
            json_line = result.model_dump_json(by_alias=True)
            # +1 cuenta el salto de línea '\n' fundamental para el formato JSON Lines
            record_bytes = len(json_line.encode("utf-8")) + 1
        except Exception as e:
            log.error(
                f"Error crítico de serialización para la tarea [{result.task.task_id}] del Job [{job_id}]: {e}"
            )
            return

        async with self._lock:
            now = time.time()

            # Inicialización perezosa (Lazy initialization) del buffer
            if buffer_key not in self._buffers:
                self._buffers[buffer_key] = Buffer(
                    first_inserted_at=now,
                    current_bytes_size=0,
                    records=[],
                    tasks=[],
                    job_id=job_id,
                    run_id=run_id,
                    execution_mode=execution_mode,
                )

            buffer = self._buffers[buffer_key]

            # Guardamos los tipos correctos mapeados con tu modelo Pydantic
            buffer.records.append(json_line)
            buffer.tasks.append(result.task)
            buffer.current_bytes_size += record_bytes

            # Evaluación determinista de límites según modo de ejecución
            time_expired = now - buffer.first_inserted_at >= self._buffer_time_limit(buffer)
            size_exceeded = buffer.current_bytes_size >= self.max_bytes
            fast_records_exceeded = (
                execution_mode == ExecutionMode.FAST_BATCH
                and len(buffer.records) >= self.fast_max_records
            )

            if size_exceeded or time_expired or fast_records_exceeded:
                if fast_records_exceeded:
                    reason = "LOTE RÁPIDO (FAST_BATCH)"
                elif size_exceeded:
                    reason = "TAMAÑO MÁXIMO"
                else:
                    reason = "TIEMPO LÍMITE EXCEDIDO"
                log.info(
                    f"Disparando Flush para Job [{job_id}] (run={run_id}) debido a: {reason}."
                )

                # Extraemos y removemos el buffer de la RAM atómicamente antes de iniciar I/O
                old_buffer = self._buffers.pop(buffer_key)

                # Desacoplamos la subida a S3 en una tarea background no bloqueante
                task = asyncio.create_task(self._flush_buffer_to_storage(job_id, old_buffer))
                self._background_tasks.add(task)
                task.add_done_callback(self._background_tasks.discard)

    async def _flush_buffer_to_storage(self, job_id: str, buffer: Buffer) -> None:
        """
        Consolida las líneas JSON y realiza la subida al Data Lake (S3).
        Garantiza consistencia At-Least-Once: Solo reporta progreso en Redis y confirma
        a SQS si el almacenamiento responde OK.
        """
        if not buffer.records:
            return

        # 1. Construcción eficiente O(N) del stream JSON Lines
        content_string = "\n".join(buffer.records) + "\n"

        # 2. Particionamiento estilo Hive: en fast_batch aislamos por run_id en Landing Zone
        timestamp = int(time.time())
        effective_job_id = buffer.job_id or job_id
        if buffer.execution_mode == ExecutionMode.FAST_BATCH and buffer.run_id:
            key = (
                f"job_id={effective_job_id}/run_id={buffer.run_id}/"
                f"part-{self.worker_id}-{timestamp}-{uuid.uuid4().hex[:6]}.jsonl"
            )
        else:
            key = f"job_id={effective_job_id}/part-{self.worker_id}-{timestamp}-{uuid.uuid4().hex[:6]}.jsonl"

        try:
            # 3. Operación de Red/Escritura contra el repositorio inyectado
            await self.repository.save(key=key, body=content_string)

            # 4. Contabilidad atómica en Redis ESTRICTAMENTE después de persistir en MinIO/S3
            if self.run_reporter is not None:
                await self.run_reporter.report_succeeded_batch(buffer.tasks)

            # 5. Confirmación segura en lote: enviamos los objetos ScrapingTask reales a la cola
            for task in buffer.tasks:
                await self.ack_queue.put(task)

            log.info(
                f"Vaciado exitoso para Job [{effective_job_id}] (run={buffer.run_id}). "
                f"{len(buffer.records)} tareas transferidas a ack_queue."
            )
        except Exception as e:
            # Si el almacenamiento falla, las tareas NO se confirman ni se reportan completadas.
            # SQS las liberará automáticamente por Visibility Timeout para que otro worker las procese.
            log.error(
                f"Fallo crítico de infraestructura al vaciar Job [{effective_job_id}] en S3. "
                f"Los mensajes se mantendrán en SQS para reintento automático. Motivo: {e}"
            )

    async def _start_ticker_loop(self):
        """Bucle supervisor asíncrono para asegurar que los Jobs de bajo flujo y fast_batch no queden en RAM."""
        while True:
            has_fast_buffer = any(
                b.execution_mode == ExecutionMode.FAST_BATCH for b in self._buffers.values()
            )
            await asyncio.sleep(1.0 if has_fast_buffer else 5.0)
            async with self._lock:
                now = time.time()
                buffers_to_flush = []

                # Identificamos qué buffers han expirado cronológicamente según su modo
                for buffer_key, buffer in self._buffers.items():
                    if buffer.records and (
                        now - buffer.first_inserted_at >= self._buffer_time_limit(buffer)
                    ):
                        buffers_to_flush.append(buffer_key)

                # Desacoplamos y vaciamos controladamente sin alterar la iteración del diccionario
                for buffer_key in buffers_to_flush:
                    old_buffer = self._buffers.pop(buffer_key)
                    log.info(
                        f"Ticker detectó inactividad por tiempo en Job [{old_buffer.job_id or buffer_key}] "
                        f"(run={old_buffer.run_id}). Forzando Flush."
                    )

                    task = asyncio.create_task(
                        self._flush_buffer_to_storage(old_buffer.job_id or buffer_key, old_buffer)
                    )
                    self._background_tasks.add(task)
                    task.add_done_callback(self._background_tasks.discard)

    async def close(self):
        """Graceful Shutdown: Mecanismo de drenado rápido para evitar pérdida de datos al apagar el contenedor"""
        log.warning("Señal de apagado interceptada. Iniciando drenado síncrono de la RAM hacia S3...")
        if self._ticker_task:
            self._ticker_task.cancel()
            await asyncio.gather(self._ticker_task, return_exceptions=True)

        async with self._lock:
            flush_tasks = []
            # Capturamos absolutamente todo lo que quede pendiente en memoria
            for buffer_key, old_buffer in self._buffers.items():
                if old_buffer.records:
                    flush_tasks.append(
                        self._flush_buffer_to_storage(old_buffer.job_id or buffer_key, old_buffer)
                    )

            if flush_tasks:
                # Bloqueamos el cierre del proceso hasta que todas las subidas terminen o fallen de forma segura
                await asyncio.gather(*flush_tasks, return_exceptions=True)

            # Esperamos a que todas las tareas en background terminen
            if self._background_tasks:
                log.info(f"Esperando a que {len(self._background_tasks)} tareas en background finalicen su subida...")
                await asyncio.gather(*self._background_tasks, return_exceptions=True)

            self._buffers.clear()

            await self.repository.close()

            log.warning("Proceso de cierre completado. Estado de memoria volátil: Limpio.")