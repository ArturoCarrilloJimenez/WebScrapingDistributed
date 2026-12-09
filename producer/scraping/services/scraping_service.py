from datetime import datetime
from scraping.models import TaskModel
from shared.logging import Logger
from typing import List, Optional
from shared import SummaryBatchResponse, ScrapingTask, BatchResponse, ExecutionMode
from scraping.models import BulkTaskRequest
from infrastructure.task.base import TaskProducer
from scraping.services.domain_policy_service import DomainPolicyService


import asyncio
from uuid import uuid4

log = Logger("Scraping Tasks Orchestrator")


class ScrapingOrchestrator:
    def __init__(
        self,
        adapter_static: TaskProducer,
        adapter_dynamic: TaskProducer,
        domain_policy_service: Optional[DomainPolicyService] = None,
        adapter_static_fast: Optional[TaskProducer] = None,
        adapter_dynamic_fast: Optional[TaskProducer] = None,
    ):
        self.adapter_static = adapter_static
        self.adapter_dynamic = adapter_dynamic
        self.adapter_static_fast = adapter_static_fast or adapter_static
        self.adapter_dynamic_fast = adapter_dynamic_fast or adapter_dynamic
        self.domain_policy_service = domain_policy_service or DomainPolicyService()
        
        # Solo 20 lotes (200 URLs) volando simultáneamente para no saturar la red
        self._semaphore = asyncio.Semaphore(20)

    async def create_tasks_from_request(
        self,
        request: BulkTaskRequest,
        run_id: Optional[str] = None,
        deadline_at: Optional[datetime] = None,
    ) -> BatchResponse:
        unique_tasks = list({str(t.url): t for t in request.tasks}.values())
        effective_run_id = run_id or request.run_id or f"run-{uuid4().hex[:12]}"

        return await self._process_in_parallel(
            unique_tasks,
            request,
            run_id=effective_run_id,
            deadline_at=deadline_at,
        )

    def _map_to_task(
        self,
        batch_id: str,
        task: TaskModel,
        request: BulkTaskRequest,
        run_id: Optional[str] = None,
        deadline_at: Optional[datetime] = None,
    ) -> ScrapingTask:
        # Resolver política de dominio
        policy = self.domain_policy_service.get_policy(str(task.url))
        
        use_proxy = policy.default_use_proxy
        respect_robots_txt = (
            task.respect_robots_txt
            if task.respect_robots_txt is not None
            else policy.default_respect_robots_txt
        )
        rate_limit_per_second = policy.default_rate_limit

        # Combinar cabeceras: prioridad absoluta a las cabeceras enviadas en la tarea
        effective_headers = None
        if policy.default_headers or task.headers:
            effective_headers = {
                **(policy.default_headers or {}),
                **(task.headers or {}),
            }

        # Combinar contexto: valores globales como base, el contexto de la tarea tiene prioridad
        context = {**(request.context or {}), **(task.context or {})}

        # En fast_batch acotamos los reintentos por defecto para proteger el SLA
        effective_max_retries = (
            min(task.max_retries, 2)
            if request.execution_mode == ExecutionMode.FAST_BATCH
            else task.max_retries
        )

        return ScrapingTask(
            job_id=request.job_id,
            run_id=run_id,
            execution_mode=request.execution_mode,
            deadline_at=deadline_at,
            batch_id=batch_id,
            url=str(task.url),
            parser_type=task.parser_type,
            parser_config=task.parser_config,
            priority=task.priority,
            max_depth=task.max_depth,
            max_retries=effective_max_retries,
            context=context,
            headers=effective_headers,
            use_proxy=use_proxy,
            respect_robots_txt=respect_robots_txt,
            rate_limit_per_second=rate_limit_per_second,
        )



    async def _process_in_parallel(
        self,
        tasks: List[TaskModel],
        request: BulkTaskRequest,
        run_id: Optional[str] = None,
        deadline_at: Optional[datetime] = None,
    ) -> BatchResponse:
        from shared.models import ParserType

        is_fast = request.execution_mode == ExecutionMode.FAST_BATCH
        log.info(
            f"Iniciamos el procesaminto de tareas | job_id={request.job_id} | run_id={run_id} | mode={request.execution_mode.value}"
        )

        static_tasks = [t for t in tasks if t.parser_type != ParserType.DINAMIC_PLAYWRIGHT]
        dynamic_tasks = [t for t in tasks if t.parser_type == ParserType.DINAMIC_PLAYWRIGHT]

        queue = asyncio.Queue(maxsize=100)

        # Mapea las tareas
        async def mapper():
            static_chunks = [static_tasks[i : i + 10] for i in range(0, len(static_tasks), 10)]
            for chunk in static_chunks:
                batch_id = str(uuid4())
                mapped_tasks = [
                    self._map_to_task(batch_id, task, request, run_id=run_id, deadline_at=deadline_at)
                    for task in chunk
                ]
                await queue.put((mapped_tasks, "static"))
                log.info(f"Mapeamos el lote estático con id {batch_id}")

            dynamic_chunks = [dynamic_tasks[i : i + 10] for i in range(0, len(dynamic_tasks), 10)]
            for chunk in dynamic_chunks:
                batch_id = str(uuid4())
                mapped_tasks = [
                    self._map_to_task(batch_id, task, request, run_id=run_id, deadline_at=deadline_at)
                    for task in chunk
                ]
                await queue.put((mapped_tasks, "dynamic"))
                log.info(f"Mapeamos el lote dinámico con id {batch_id}")

            await queue.put(None)  # Señal de fin

        # Envia las tareas
        async def sender():
            results = []
            target_static = self.adapter_static_fast if is_fast else self.adapter_static
            target_dynamic = self.adapter_dynamic_fast if is_fast else self.adapter_dynamic

            while True:
                item = await queue.get()
                if item is None:
                    break

                batch, task_type = item

                # Aquí usamos el semáforo para controlar la concurrencia de RED
                async with self._semaphore:
                    if task_type == "dynamic":
                        res = await target_dynamic.send_batch(batch)
                    else:
                        res = await target_static.send_batch(batch)
                    results.append(res)
                    log.info(f"Enviamos el lote {task_type} ({request.execution_mode.value}) {batch[0].batch_id}")
                queue.task_done()
            return results

        results = await asyncio.gather(
            mapper(), sender()
        )  # Realizamos el procesaminto en parelelo

        merged_report = self._merge_reports(results[1], request.job_id, len(tasks))

        log.info("Obtenemos la respuesta", merged_report)

        return merged_report

    def _merge_reports(
        self, reports: List[BatchResponse], job_id: str, total: int
    ) -> BatchResponse:
        final_processed = sum(r.summary.processed for r in reports)
        final_failed = sum(r.summary.failed for r in reports)
        all_errors = [error for r in reports for error in r.errors]

        return BatchResponse(
            batch_id=job_id,
            summary=SummaryBatchResponse(
                total=total, processed=final_processed, failed=final_failed
            ),
            errors=all_errors,
        )
