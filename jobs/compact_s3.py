import argparse
import asyncio
import datetime
import json
import os
import signal
import uuid

import aioboto3
import asyncpg
from botocore.config import Config
import pyarrow as pa
import pyarrow.parquet as pq
import redis.asyncio as aioredis
from shared import (
    DEFAULT_RUN_REDIS_TTL_SECONDS,
    FAST_COMPACTION_QUEUE_KEY,
    RunStatus,
    parse_fast_compaction_payload,
    run_error_counts_key,
    run_failed_tasks_key,
    run_state_key,
)
from shared.logging import Logger

from config.settings import settings
from interfaces.compact_s3 import ListOfJobs, ParseResult, S3BatchFile

log = Logger("Compactar S3")

# Umbrales y límites de compactación
MIN_BYTES_FOR_COMPACTION = 300 * 1024 * 1024  # 300 MB
MIN_INACTIVITY_SECONDS = 60 * 7                # minutos de inactividad mínimo para considerar un job inactivo
CHUNK_WRITE_SIZE = 20_000                    # Número de registros por lote intermedio en RAM antes de escribir a disco
CHUNK_WRITE_BYTES = 32 * 1024 * 1024         # 32 MB en RAM por lote intermedio (protege pods de 256Mi ante anexos grandes)
MAX_FILE_SIZE_BYTES = 250 * 1024 * 1024      # 250 MB. Cuando el archivo en disco supera esta cota, se cierra y sube
TOLERANCIA_COLA_BYTES = 50 * 1024 * 1024     # 50 MB. Si la cola remanente es menor a este tamaño, se absorbe en el archivo actual

# Directorio temporal local en el workspace
JOBS_ROOT = os.path.dirname(os.path.abspath(__file__))
TMP_DIR = os.path.join(JOBS_ROOT, "tmp")
os.makedirs(TMP_DIR, exist_ok=True)


def _get_client(
    endpoint_url: str | None = None,
    region: str | None = None,
    access_key: str | None = None,
    secret_key: str | None = None
):
    """
    Fábrica asíncrona de clientes S3 desacoplada para admitir almacenamiento multinivel (MinIO vs AWS S3 / Cloudflare R2).
    """
    # Si se invoca sin argumentos (fallback legacy/tests), usamos el origen crudo por defecto
    if endpoint_url is None and access_key is None:
        endpoint_url = settings.raw_s3_endpoint_url
        region = region or settings.raw_s3_region
        access_key = settings.raw_s3_access_key_id
        secret_key = settings.raw_s3_secret_access_key

    config = Config(
        max_pool_connections=50,
        retries={'max_attempts': 5, 'mode': 'standard'},
        s3={'addressing_style': 'path'}
    )
    session = aioboto3.Session(
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        region_name=region
    )
    try:
        return session.client(
            "s3",
            region_name=region,
            endpoint_url=endpoint_url,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            config=config
        )
    except Exception as e:
        log.error(f"Fallo crítico al inicializar la sesión S3 ({endpoint_url}): {e}")
        raise


def _map_keys(response: dict) -> S3BatchFile:
    return S3BatchFile(
        key=response['Key'],
        size=response['Size'],
        last_modified=response['LastModified']
    )


async def _is_batch_compacted(client, key: str, bucket_name: str | None = None) -> bool:
    """
    Consulta si el objeto S3 crudo ya tiene la etiqueta compacted=true.
    """
    bucket = bucket_name or settings.raw_s3_bucket_name
    try:
        tagging = await client.get_object_tagging(
            Bucket=bucket,
            Key=key
        )
        tag_set = tagging.get('TagSet', [])
        return any(tag.get('Key') == 'compacted' and tag.get('Value') == 'true' for tag in tag_set)
    except Exception:
        return False


async def tag_batches_as_compacted(client, batches: list[S3BatchFile], bucket_name: str | None = None) -> None:
    """
    Aplica la etiqueta compacted=true en S3 a los lotes crudos procesados.
    """
    bucket = bucket_name or settings.raw_s3_bucket_name
    for batch in batches:
        try:
            await client.put_object_tagging(
                Bucket=bucket,
                Key=batch.key,
                Tagging={'TagSet': [{'Key': 'compacted', 'Value': 'true'}]}
            )
        except Exception as e:
            log.error(f"Error al aplicar etiqueta S3 a {batch.key}: {e}")


async def get_list_of_jobs(client, bucket_name: str | None = None) -> list[str]:
    bucket = bucket_name or settings.raw_s3_bucket_name
    try:
        paginator = client.get_paginator('list_objects_v2')
        log.info(
            f"Iniciando listado de objetos en el bucket: {bucket}")

        all_prefixes = []
        async for page in paginator.paginate(
            Bucket=bucket,
            Prefix=settings.s3_prefix_raw_data + "/",
            Delimiter="/"
        ):
            for prefix in page.get('CommonPrefixes', []):
                all_prefixes.append(prefix['Prefix'])

        log.info(f"Se han encontrado {len(all_prefixes)} carpetas de Jobs.")
        return all_prefixes
    except Exception as e:
        log.error(f"Error crítico al obtener la lista de Jobs en S3 ({bucket}): {e}")
        raise


def _ensure_utc_dt(dt: datetime.datetime) -> datetime.datetime:
    """Asegura que un datetime incluya zona horaria UTC."""
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=datetime.timezone.utc)


def _is_recent_fast_run_key(
    key: str,
    last_mod: datetime.datetime,
    now_utc: datetime.datetime,
    ignore_active_fast_runs: bool,
) -> bool:
    """Ignora archivos de runs fast_batch recientes durante el CronJob batch estándar."""
    if not ignore_active_fast_runs or "/run_id=" not in key:
        return False
    age_seconds = (now_utc - _ensure_utc_dt(last_mod)).total_seconds()
    return age_seconds < settings.fast_compactor_orphan_grace_seconds


async def _should_skip_batch_key(
    client,
    bucket: str,
    job_prefix: str,
    batch: dict,
    now_utc: datetime.datetime,
    ignore_active_fast_runs: bool,
) -> bool:
    """Determina si un objeto S3 crudo debe omitirse al listar lotes pendientes."""
    key = batch['Key']
    if key == job_prefix:
        return True
    if _is_recent_fast_run_key(key, batch['LastModified'], now_utc, ignore_active_fast_runs):
        return True
    return await _is_batch_compacted(client, key, bucket_name=bucket)


async def get_list_of_batches(
    client,
    job_prefix: str,
    semaphore: asyncio.Semaphore,
    bucket_name: str | None = None,
    ignore_active_fast_runs: bool = True,
) -> ListOfJobs:
    bucket = bucket_name or settings.raw_s3_bucket_name

    async with semaphore:
        try:
            paginator = client.get_paginator('list_objects_v2')
            total_tasks = 0
            total_bytes = 0
            task_dates = []
            uncompacted_batches = []
            now_utc = datetime.datetime.now(datetime.timezone.utc)

            async for page in paginator.paginate(Bucket=bucket, Prefix=job_prefix):
                for batch in page.get('Contents', []):
                    should_skip = await _should_skip_batch_key(
                        client, bucket, job_prefix, batch, now_utc, ignore_active_fast_runs
                    )
                    if should_skip:
                        continue

                    total_tasks += 1
                    total_bytes += batch['Size']
                    task_dates.append(batch['LastModified'])

                    mapped = _map_keys(batch)
                    mapped.is_compacted = False
                    uncompacted_batches.append(mapped)

            last_modified = _ensure_utc_dt(max(task_dates)) if task_dates else now_utc

            return ListOfJobs(
                prefix=job_prefix,
                total_tasks=total_tasks,
                total_bytes=total_bytes,
                last_modified=last_modified,
                inactive_time=now_utc - last_modified,
                batches=uncompacted_batches,
            )

        except Exception as e:
            log.error(
                f"Error crítico al procesar metadatos del Job {job_prefix} en {bucket}: {e}"
            )
            raise


def _write_chunk_to_file(writer: pq.ParquetWriter, schema: pa.Schema, buffer_data: dict) -> None:
    """
    Convierte el búfer de RAM en una tabla PyArrow y la escribe al disco local.
    """
    table = pa.Table.from_pydict(buffer_data, schema=schema)
    writer.write_table(table)


async def _upload_compacted_file(
    client,
    local_path: str,
    job_id: str,
    part_idx: int,
    first_date: datetime.datetime,
    bucket_name: str | None = None
) -> str:
    """
    Sube el archivo Parquet local al almacenamiento analítico de forma asíncrona
    y retorna la clave S3 resultante.
    """
    bucket = bucket_name or settings.target_s3_bucket_name
    s3_key = (
        f"{settings.s3_prefix_compacted_data}/"
        f"job_id={job_id}/year={first_date.year}/month={first_date.month}/"
        f"day={first_date.day}/part-{part_idx:04d}-{uuid.uuid4().hex[:6]}.parquet"
    )
    log.info(f"Subiendo archivo Parquet compactado Parte {part_idx} a {bucket}: {s3_key}")
    
    await client.upload_file(
        Filename=local_path,
        Bucket=bucket,
        Key=s3_key
    )
    return s3_key


async def clear_job(client, job: ListOfJobs, bucket_name: str | None = None) -> None:
    """
    Purga los archivos crudos de un Job en la Landing Zone (MinIO/S3) para liberar espacio.
    """
    if not job or not job.batches:
        return
    bucket = bucket_name or settings.raw_s3_bucket_name
    try:
        log.info(
            f"Iniciando purga de la Landing Zone para el Job: {job.prefix} en bucket [{bucket}]")
        objects_to_delete = [{'Key': batch.key} for batch in job.batches]

        for i in range(0, len(objects_to_delete), 1000):
            chunk = objects_to_delete[i:i+1000]
            await client.delete_objects(
                Bucket=bucket,
                Delete={'Objects': chunk}
            )
        log.info(
            f"Todos los archivos ({len(objects_to_delete)}) del Job {job.prefix} fueron eliminados de [{bucket}].")
    except Exception as e:
        log.error(
            f"Error crítico en la purga del Job: {job.prefix} en [{bucket}] | Error: {e}")


async def purge_expired_raw_data(client, bucket_name: str | None = None) -> int:
    """
    Examina la Landing Zone y elimina objetos crudos cuya fecha de modificación
    supere los días de retención configurados (raw_data_retention_days).
    """
    bucket = bucket_name or settings.raw_s3_bucket_name
    try:
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        retention_threshold = now_utc - datetime.timedelta(
            days=settings.raw_data_retention_days
        )
        log.info(
            f"Iniciando inspección de retención (TTL {settings.raw_data_retention_days} días) en Landing Zone [{bucket}]. "
            f"Purgando objetos crudos anteriores a: {retention_threshold.isoformat()}"
        )

        paginator = client.get_paginator('list_objects_v2')
        expired_keys = []

        async for page in paginator.paginate(
            Bucket=bucket,
            Prefix=settings.s3_prefix_raw_data + "/"
        ):
            contents = page.get('Contents', [])
            for obj in contents:
                last_mod = obj['LastModified']
                if last_mod.tzinfo is None:
                    last_mod = last_mod.replace(tzinfo=datetime.timezone.utc)
                if last_mod < retention_threshold:
                    expired_keys.append({'Key': obj['Key']})

        if not expired_keys:
            log.info(
                f"No se encontraron objetos caducados en la Landing Zone [{bucket}].")
            return 0

        log.info(
            f"Se encontraron {len(expired_keys)} objeto(s) caducados. Procediendo a purgar...")
        total_deleted = 0

        for i in range(0, len(expired_keys), 1000):
            chunk = expired_keys[i:i + 1000]
            await client.delete_objects(
                Bucket=bucket,
                Delete={'Objects': chunk}
            )
            total_deleted += len(chunk)

        log.info(
            f"Purga de retención completada. Total de objetos raw eliminados: {total_deleted}")
        return total_deleted
    except Exception as e:
        log.error(
            f"Error crítico durante la purga de retención de datos raw en [{bucket}]: {e}")
        raise


def _is_job_eligible(job: ListOfJobs) -> bool:
    """
    Evalúa si un job cumple con las condiciones mínimas para ser compactado
    (supera el umbral de tamaño de bytes crudos o lleva inactivo más del tiempo establecido).
    """
    return job.total_bytes >= MIN_BYTES_FOR_COMPACTION or job.inactive_time.total_seconds() >= MIN_INACTIVITY_SECONDS


def _get_compaction_schema() -> pa.Schema:
    """
    Retorna el esquema de PyArrow para la tabla del Data Lake compactado.
    """
    return pa.schema([
        pa.field("task_id", pa.string()),
        pa.field("batch_id", pa.string()),
        pa.field("url", pa.string()),
        pa.field("date", pa.timestamp("us")),
        # Contexto completo de negocio y trazabilidad upstream (ej. metadatos SEC)
        pa.field("context", pa.string()),
        pa.field("parser_type", pa.string()),
        pa.field("retry_count", pa.int32()),
        # Resiliencia analítica absoluta ante esquemas polimórficos
        pa.field("data", pa.string())
    ])


class JobCompactor:
    """
    Clase de estado que encapsula la compactación incremental de registros 
    para reducir la complejidad cognitiva de la función principal.
    Admite almacenamiento multinivel (source_client para lectura y target_client para subida).
    """
    def __init__(
        self,
        source_client,
        target_client,
        job: ListOfJobs,
        schema: pa.Schema,
        job_id: str,
        target_bucket: str | None = None
    ):
        self.source_client = source_client
        self.target_client = target_client
        self.job = job
        self.schema = schema
        self.job_id = job_id
        self.target_bucket = target_bucket or settings.target_s3_bucket_name
        
        self.part_counter = 0
        self.rows_in_current_file = 0
        self.rows_in_chunk = 0
        self.bytes_in_chunk = 0
        self.total_rows_written = 0
        self.uploaded_keys: list[str] = []
        self.current_chunk_buffer = {field.name: [] for field in schema}
        self.local_file_path = os.path.join(
            TMP_DIR, f"compact_{job_id}_{uuid.uuid4().hex[:6]}_{self.part_counter}.parquet"
        )
        self.writer = None
        self.first_date = None

    def initialize_writer_if_needed(self, parse_result: ParseResult) -> None:
        if self.writer is None:
            self.writer = pq.ParquetWriter(self.local_file_path, schema=self.schema, compression='zstd')
            first_date = parse_result.task.created_at
            if first_date.tzinfo is None:
                first_date = first_date.replace(tzinfo=datetime.timezone.utc)
            self.first_date = first_date

    def append_record(self, parse_result: ParseResult) -> None:
        task_id_val = parse_result.task.task_id
        url_val = str(parse_result.task.url)
        context_json = json.dumps(parse_result.task.context or {}, default=str)
        data_json = json.dumps(parse_result.data, default=str)

        self.current_chunk_buffer["task_id"].append(task_id_val)
        self.current_chunk_buffer["batch_id"].append(parse_result.task.batch_id or "")
        self.current_chunk_buffer["url"].append(url_val)
        self.current_chunk_buffer["date"].append(parse_result.task.created_at)
        self.current_chunk_buffer["context"].append(context_json)
        parser_type_val = getattr(
            parse_result.task.parser_type,
            "value",
            str(parse_result.task.parser_type)
        )
        self.current_chunk_buffer["parser_type"].append(str(parser_type_val))
        self.current_chunk_buffer["retry_count"].append(
            int(parse_result.task.retry_count or 0)
        )
        self.current_chunk_buffer["data"].append(data_json)
        self.rows_in_chunk += 1
        self.rows_in_current_file += 1
        self.bytes_in_chunk += (
            len(task_id_val)
            + len(url_val)
            + len(context_json.encode("utf-8"))
            + len(data_json.encode("utf-8"))
        )

    def should_flush_chunk(self) -> bool:
        """Indica si el lote intermedio en RAM superó el límite de filas o bytes."""
        return (
            self.rows_in_chunk >= CHUNK_WRITE_SIZE
            or self.bytes_in_chunk >= CHUNK_WRITE_BYTES
        )

    async def flush_current_chunk(self) -> None:
        if self.rows_in_chunk > 0:
            await asyncio.to_thread(_write_chunk_to_file, self.writer, self.schema, self.current_chunk_buffer)
            self.current_chunk_buffer = {field.name: [] for field in self.schema}
            self.rows_in_chunk = 0
            self.bytes_in_chunk = 0

    async def check_and_perform_split(self, b_idx: int) -> None:
        if not os.path.exists(self.local_file_path):
            return
        if os.path.getsize(self.local_file_path) < MAX_FILE_SIZE_BYTES:
            return

        batches_restantes = self.job.batches[b_idx + 1:]
        bytes_remanentes_s3 = sum(b.size for b in batches_restantes)

        if bytes_remanentes_s3 > TOLERANCIA_COLA_BYTES:
            await self.close_and_upload_current_file()
            self.part_counter += 1
            self.rows_in_current_file = 0
            self.local_file_path = os.path.join(TMP_DIR, f"compact_{self.job_id}_{self.part_counter}.parquet")

    async def close_and_upload_current_file(self) -> None:
        if self.writer is not None:
            self.writer.close()
            self.writer = None
        if self.rows_in_current_file > 0:
            uploaded_key = await _upload_compacted_file(
                self.target_client,
                self.local_file_path,
                self.job_id,
                self.part_counter,
                self.first_date,
                bucket_name=self.target_bucket
            )
            self.uploaded_keys.append(uploaded_key)
            self.total_rows_written += self.rows_in_current_file
            if os.path.exists(self.local_file_path):
                os.remove(self.local_file_path)
            self.part_counter += 1
            self.rows_in_current_file = 0

    def clean_local_file(self) -> None:
        if self.writer is not None:
            try:
                self.writer.close()
            except Exception:
                pass
        if os.path.exists(self.local_file_path):
            try:
                os.remove(self.local_file_path)
            except Exception:
                pass


async def process_job(
    source_client,
    target_client,
    job: ListOfJobs,
    compaction_semaphore: asyncio.Semaphore,
    raw_bucket: str | None = None,
    target_bucket: str | None = None
) -> ListOfJobs | None:
    source_b = raw_bucket or settings.raw_s3_bucket_name
    target_b = target_bucket or settings.target_s3_bucket_name

    async with compaction_semaphore:
        if not _is_job_eligible(job):
            log.info(
                f"Ignorando Job {job.prefix} | No cumple umbrales mínimos de tamaño o inactividad."
            )
            return None

        job_id = job.prefix.rstrip("/").split("/")[-1].split("=")[-1]
        schema = _get_compaction_schema()
        compactor = JobCompactor(source_client, target_client, job, schema, job_id, target_bucket=target_b)

        try:
            log.info(
                f"Iniciando compactación incremental en disco de Job: {job.prefix} (Origen: {source_b} -> Destino: {target_b})"
            )

            for b_idx, batch in enumerate(job.batches):
                response = await source_client.get_object(Bucket=source_b, Key=batch.key)
                stream = response['Body']
                try:
                    async for line in stream.iter_lines():
                        if not line:
                            continue

                        line_data = json.loads(line.decode('utf-8'))
                        parse_result = ParseResult.model_validate(line_data)

                        compactor.initialize_writer_if_needed(parse_result)
                        compactor.append_record(parse_result)

                        if compactor.should_flush_chunk():
                            await compactor.flush_current_chunk()
                            await compactor.check_and_perform_split(b_idx)
                finally:
                    stream.close()

            # Guardar registros remanentes finales y subir Parquet al destino
            await compactor.flush_current_chunk()
            await compactor.close_and_upload_current_file()

            if compactor.part_counter == 0:
                log.info(f"Job {job_id} no contenía registros analíticos válidos.")
                compactor.clean_local_file()
                return None

            # Estrategia de gestión post-compactación sin bloque 'else' (ahorra complejidad)
            if settings.delete_raw_after_compaction:
                await clear_job(source_client, job, bucket_name=source_b)
                log.info(f"Purga Delete-on-Success completada para Job [{job_id}] en [{source_b}]. Disco local liberado.")
                log.info(f"Job {job_id} consolidado globalmente con éxito en {compactor.part_counter} parte(s) Parquet ZSTD.")
                return job

            await tag_batches_as_compacted(source_client, job.batches, bucket_name=source_b)
            log.info(f"Lotes de Job [{job_id}] etiquetados con compacted=true en [{source_b}].")
            log.info(f"Job {job_id} consolidado globalmente con éxito en {compactor.part_counter} parte(s) Parquet ZSTD.")
            return job

        except Exception as e:
            log.error(f"Fallo crítico al compactar Job: {job.prefix} | Error: {e}")
            compactor.clean_local_file()
            raise


async def main():
    log.info("Iniciando micro-orquestador de compactación S3 Multinivel...")
    raw_key_len = len(settings.raw_s3_access_key_id) if settings.raw_s3_access_key_id else 0
    target_key_len = len(settings.target_s3_access_key_id) if settings.target_s3_access_key_id else 0
    log.info(
        f"Almacenamiento Landing (Raw): Endpoint={settings.raw_s3_endpoint_url} | "
        f"Region={settings.raw_s3_region} | KeyLength={raw_key_len} | Bucket={settings.raw_s3_bucket_name}"
    )
    log.info(
        f"Almacenamiento Analytical (Target): Endpoint={settings.target_s3_endpoint_url} | "
        f"Region={settings.target_s3_region} | KeyLength={target_key_len} | Bucket={settings.target_s3_bucket_name}"
    )
    raw_ctx = _get_client(
        endpoint_url=settings.raw_s3_endpoint_url,
        region=settings.raw_s3_region,
        access_key=settings.raw_s3_access_key_id,
        secret_key=settings.raw_s3_secret_access_key
    )
    target_ctx = _get_client(
        endpoint_url=settings.target_s3_endpoint_url,
        region=settings.target_s3_region,
        access_key=settings.target_s3_access_key_id,
        secret_key=settings.target_s3_secret_access_key
    )

    async with raw_ctx as raw_client, target_ctx as target_client:
        try:
            # Fase 1: Descubrimiento de Carpetas Virtuales en Landing Zone
            job_prefixes = await get_list_of_jobs(raw_client, bucket_name=settings.raw_s3_bucket_name)
            if job_prefixes:
                # Fase 2: Análisis Concurrente de Metadatos (I/O Bound)
                metadata_semaphore = asyncio.Semaphore(20)
                metadata_tasks = [
                    get_list_of_batches(raw_client, prefix, metadata_semaphore, bucket_name=settings.raw_s3_bucket_name)
                    for prefix in job_prefixes
                ]

                analyzed_jobs: list[ListOfJobs] = await asyncio.gather(*metadata_tasks, return_exceptions=False)
                log.info(
                    f"Análisis finalizado. {len(analyzed_jobs)} Jobs validados en Landing Zone.")

                # Fase 3: Procesamiento de Compactación Concurrente (MinIO -> AWS S3)
                compaction_semaphore = asyncio.Semaphore(3)
                compaction_tasks = [
                    process_job(
                        raw_client,
                        target_client,
                        job,
                        compaction_semaphore,
                        raw_bucket=settings.raw_s3_bucket_name,
                        target_bucket=settings.target_s3_bucket_name
                    )
                    for job in analyzed_jobs
                ]

                raw_results = await asyncio.gather(*compaction_tasks, return_exceptions=False)

                jobs_successfully_compacted = [
                    job for job in raw_results if job is not None]
                log.info(
                    f"Proceso analítico finalizado. {len(jobs_successfully_compacted)} jobs consolidados en Parquet ZSTD.")
            else:
                log.info("No se encontraron particiones de datos en la Landing Zone.")

            # Fase 4: Purga de Retención TTL en Landing Zone
            log.info("Iniciando fase de gestión de retención y expiración TTL...")
            await purge_expired_raw_data(raw_client, bucket_name=settings.raw_s3_bucket_name)
            log.info("Proceso global de compactación y retención finalizado con éxito.")

        except Exception as e:
            log.error(
                f"Error catastrófico en el proceso de compactación global: {str(e)}")
            raise


async def _stream_batches_into_compactor(
    source_client,
    source_bucket: str,
    compactor: JobCompactor,
    batches: list[S3BatchFile],
) -> None:
    """Lee en streaming los JSONL de un lote y los vuelca al JobCompactor incremental."""
    for b_idx, batch in enumerate(batches):
        response = await source_client.get_object(Bucket=source_bucket, Key=batch.key)
        stream = response['Body']
        try:
            async for line in stream.iter_lines():
                if not line:
                    continue
                parse_result = ParseResult.model_validate(json.loads(line.decode('utf-8')))
                compactor.initialize_writer_if_needed(parse_result)
                compactor.append_record(parse_result)
                if compactor.should_flush_chunk():
                    await compactor.flush_current_chunk()
                    await compactor.check_and_perform_split(b_idx)
        finally:
            stream.close()


async def compact_single_run(
    source_client,
    target_client,
    job_id: str,
    run_id: str | None = None,
    *,
    force: bool = True,
    raw_bucket: str | None = None,
    target_bucket: str | None = None,
) -> dict:
    """
    Compacta de forma inmediata y selectiva un único run_id (o job_id si run_id es None)
    sin esperar a los umbrales batch de 300 MB o 7 minutos de inactividad.
    Escribe la salida Parquet ZSTD en la misma partición Hive estándar de job_id.
    """
    source_b = raw_bucket or settings.raw_s3_bucket_name
    target_b = target_bucket or settings.target_s3_bucket_name
    prefix = (
        f"{settings.s3_prefix_raw_data}/job_id={job_id}/run_id={run_id}/"
        if run_id
        else f"{settings.s3_prefix_raw_data}/job_id={job_id}/"
    )

    job_meta = await get_list_of_batches(
        source_client,
        prefix,
        asyncio.Semaphore(5),
        bucket_name=source_b,
        ignore_active_fast_runs=False,
    )
    empty_summary = {"job_id": job_id, "run_id": run_id, "parquet_files": [], "total_rows": 0}
    if not job_meta.batches or (not force and not _is_job_eligible(job_meta)):
        return empty_summary

    compactor = JobCompactor(
        source_client, target_client, job_meta, _get_compaction_schema(), job_id, target_bucket=target_b
    )
    try:
        log.info(
            f"Compactación rápida (force={force}) iniciada para job_id={job_id}, run_id={run_id} "
            f"({len(job_meta.batches)} archivos crudos)."
        )
        await _stream_batches_into_compactor(source_client, source_b, compactor, job_meta.batches)
        await compactor.flush_current_chunk()
        await compactor.close_and_upload_current_file()

        if compactor.part_counter == 0:
            compactor.clean_local_file()
            return empty_summary

        if settings.delete_raw_after_compaction:
            await clear_job(source_client, job_meta, bucket_name=source_b)
        else:
            await tag_batches_as_compacted(source_client, job_meta.batches, bucket_name=source_b)

        log.info(
            f"Compactación rápida completada para job_id={job_id}, run_id={run_id}: "
            f"{compactor.total_rows_written} filas en {len(compactor.uploaded_keys)} archivo(s) Parquet ZSTD."
        )
        return {
            "job_id": job_id,
            "run_id": run_id,
            "parquet_files": compactor.uploaded_keys,
            "total_rows": compactor.total_rows_written,
        }
    except Exception as e:
        log.error(f"Error en compact_single_run (job_id={job_id}, run_id={run_id}): {e}")
        compactor.clean_local_file()
        raise


def _resolve_final_run_status(partial: bool, failed_error: str | None) -> RunStatus:
    """Determina el estado terminal de un run fast_batch tras la compactación."""
    if failed_error:
        return RunStatus.FAILED
    return RunStatus.PARTIAL_READY if partial else RunStatus.READY


def _parse_failed_details_list(raw_failed_list: list[str] | None) -> list[dict]:
    """Deserializa las entradas JSON de tareas fallidas almacenadas en Redis."""
    details: list[dict] = []
    for raw_item in raw_failed_list or []:
        try:
            details.append(json.loads(raw_item))
        except Exception:
            continue
    return details


async def _update_redis_and_collect_metrics(
    redis_client: aioredis.Redis | None,
    run_id: str,
    final_status: RunStatus,
    now: datetime.datetime,
    parquet_files: list[str],
    total_rows: int,
) -> dict:
    """Actualiza el hash de Redis con los resultados finales y devuelve métricas consolidadas."""
    metrics = {
        "succeeded": total_rows,
        "failed": 0,
        "started_at": None,
        "scraping_completed_at": None,
        "error_summary": {},
        "failed_details": [],
    }
    if redis_client is None:
        return metrics

    try:
        state_key = run_state_key(run_id)
        pipe = redis_client.pipeline()
        pipe.hset(
            state_key,
            mapping={
                "status": final_status.value,
                "compacted_at": now.isoformat(),
                "parquet_files": json.dumps(parquet_files),
                "total_rows_compacted": str(total_rows),
            },
        )
        pipe.expire(state_key, DEFAULT_RUN_REDIS_TTL_SECONDS)
        pipe.hgetall(state_key)
        pipe.hgetall(run_error_counts_key(run_id))
        pipe.lrange(run_failed_tasks_key(run_id), 0, -1)
        _, _, raw_state, raw_err_counts, raw_failed_list = await pipe.execute()

        if raw_state:
            metrics["succeeded"] = int(raw_state.get("succeeded", total_rows) or total_rows)
            metrics["failed"] = int(raw_state.get("failed", 0) or 0)
            if raw_state.get("started_at"):
                metrics["started_at"] = datetime.datetime.fromisoformat(raw_state["started_at"])
            if raw_state.get("scraping_completed_at"):
                metrics["scraping_completed_at"] = datetime.datetime.fromisoformat(
                    raw_state["scraping_completed_at"]
                )
        if raw_err_counts:
            metrics["error_summary"] = {str(k): int(v) for k, v in raw_err_counts.items()}
        metrics["failed_details"] = _parse_failed_details_list(raw_failed_list)
    except Exception as e:
        log.warning(f"No se pudo actualizar estado final en Redis para run '{run_id}': {e}")

    return metrics


async def _update_postgres_run_final_state(
    pg_pool: asyncpg.Pool | None,
    run_id: str,
    final_status: RunStatus,
    metrics: dict,
    now: datetime.datetime,
    parquet_files: list[str],
    total_rows: int,
) -> None:
    """Persiste el estado terminal y las rutas Parquet del run en PostgreSQL."""
    if pg_pool is None:
        return

    query = """
    UPDATE scraping_runs
    SET status = $2,
        succeeded_tasks = GREATEST($3, succeeded_tasks),
        failed_tasks = GREATEST($4, failed_tasks),
        started_at = COALESCE($5, started_at),
        scraping_completed_at = COALESCE($6, scraping_completed_at),
        compacted_at = $7,
        parquet_files = $8::jsonb,
        total_rows_compacted = $9,
        error_summary = CASE WHEN $10::jsonb <> '{}'::jsonb THEN $10::jsonb ELSE error_summary END,
        failed_tasks_details = CASE WHEN $11::jsonb <> '[]'::jsonb THEN $11::jsonb ELSE failed_tasks_details END,
        updated_at = NOW()
    WHERE run_id = $1;
    """
    try:
        async with pg_pool.acquire() as conn:
            await conn.execute(
                query,
                run_id,
                final_status.value,
                metrics["succeeded"],
                metrics["failed"],
                metrics["started_at"],
                metrics["scraping_completed_at"],
                now,
                json.dumps(parquet_files),
                total_rows,
                json.dumps(metrics["error_summary"]),
                json.dumps(metrics["failed_details"]),
            )
    except Exception as e:
        log.error(f"No se pudo actualizar scraping_runs en PostgreSQL para run '{run_id}': {e}")


async def _finalize_fast_run_state(
    *,
    run_id: str,
    job_id: str,
    partial: bool,
    parquet_files: list[str],
    total_rows: int,
    redis_client: aioredis.Redis | None = None,
    pg_pool: asyncpg.Pool | None = None,
    failed_error: str | None = None,
) -> RunStatus:
    """
    Actualiza el estado final del run en Redis y PostgreSQL (READY / PARTIAL_READY / FAILED)
    con los archivos Parquet generados y contadores definitivos.
    """
    now = datetime.datetime.now(datetime.timezone.utc)
    final_status = _resolve_final_run_status(partial, failed_error)
    metrics = await _update_redis_and_collect_metrics(
        redis_client, run_id, final_status, now, parquet_files, total_rows
    )
    await _update_postgres_run_final_state(
        pg_pool, run_id, final_status, metrics, now, parquet_files, total_rows
    )
    log.info(
        f"Run '{run_id}' (job='{job_id}') finalizado con estado [{final_status.value}] "
        f"| parquet_files={len(parquet_files)} | rows={total_rows}."
    )
    return final_status


async def _connect_fast_daemon_pg_pool() -> asyncpg.Pool | None:
    """Inicializa el pool PostgreSQL para el Fast Compactor de forma tolerante a fallos."""
    try:
        pool = await asyncpg.create_pool(
            host=settings.postgres_host,
            port=settings.postgres_port,
            user=settings.postgres_user,
            password=settings.postgres_password,
            database=settings.postgres_db,
            min_size=1,
            max_size=4,
            command_timeout=10,
        )
        log.info("Fast Compactor conectado a PostgreSQL.")
        return pool
    except Exception as e:
        log.warning(f"Fast Compactor sin conexión inicial a PostgreSQL (solo actualizará Redis): {e}")
        return None


async def _process_fast_daemon_item(
    raw_client,
    target_client,
    redis_client: aioredis.Redis,
    pg_pool: asyncpg.Pool | None,
    raw_payload: str | bytes,
) -> None:
    """Procesa un único mensaje de compactación rápida extraído de Redis."""
    msg = parse_fast_compaction_payload(raw_payload)
    run_id = msg["run_id"]
    job_id = msg["job_id"]
    partial = msg["partial"]

    if partial and settings.fast_compactor_partial_flush_grace_seconds > 0:
        await asyncio.sleep(settings.fast_compactor_partial_flush_grace_seconds)

    try:
        summary = await compact_single_run(
            raw_client,
            target_client,
            job_id=job_id,
            run_id=run_id,
            force=True,
            raw_bucket=settings.raw_s3_bucket_name,
            target_bucket=settings.target_s3_bucket_name,
        )
        await _finalize_fast_run_state(
            run_id=run_id,
            job_id=job_id,
            partial=partial,
            parquet_files=summary["parquet_files"],
            total_rows=summary["total_rows"],
            redis_client=redis_client,
            pg_pool=pg_pool,
        )
    except Exception as compact_err:
        log.error(f"Fallo compactando run fast_batch '{run_id}' (job='{job_id}'): {compact_err}")
        await _finalize_fast_run_state(
            run_id=run_id,
            job_id=job_id,
            partial=partial,
            parquet_files=[],
            total_rows=0,
            redis_client=redis_client,
            pg_pool=pg_pool,
            failed_error=str(compact_err),
        )


def _register_stop_signals(stop_event: asyncio.Event) -> None:
    """Registra manejadores SIGINT/SIGTERM para parada ordenada del daemon."""
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass


async def run_fast_daemon() -> None:
    """
    Modo demonio ligero (gestionado por KEDA desde 0 réplicas) que escucha
    compaction:fast:queue en Redis y compacta cada run fast_batch al instante.
    """
    log.info("Iniciando Fast Compactor Daemon (escuchando Redis compaction:fast:queue)...")
    stop_event = asyncio.Event()
    _register_stop_signals(stop_event)

    redis_client = aioredis.Redis(
        host=settings.redis_host,
        port=settings.redis_port,
        password=settings.redis_password or None,
        db=settings.redis_db,
        decode_responses=True,
    )
    pg_pool = await _connect_fast_daemon_pg_pool()

    raw_ctx = _get_client(
        endpoint_url=settings.raw_s3_endpoint_url,
        region=settings.raw_s3_region,
        access_key=settings.raw_s3_access_key_id,
        secret_key=settings.raw_s3_secret_access_key,
    )
    target_ctx = _get_client(
        endpoint_url=settings.target_s3_endpoint_url,
        region=settings.target_s3_region,
        access_key=settings.target_s3_access_key_id,
        secret_key=settings.target_s3_secret_access_key,
    )

    try:
        async with raw_ctx as raw_client, target_ctx as target_client:
            while not stop_event.is_set():
                try:
                    item = await redis_client.blpop(
                        FAST_COMPACTION_QUEUE_KEY,
                        timeout=settings.fast_compactor_blpop_timeout,
                    )
                    if not item:
                        continue
                    await _process_fast_daemon_item(
                        raw_client, target_client, redis_client, pg_pool, item[1]
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as loop_err:
                    log.error(f"Error en bucle de Fast Compactor Daemon: {loop_err}")
                    await asyncio.sleep(2.0)
    finally:
        await redis_client.aclose()
        if pg_pool is not None:
            await pg_pool.close()
        log.info("Fast Compactor Daemon detenido limpiamente.")


async def run_single_job_cli(job_id: str, run_id: str | None, force: bool) -> None:
    """Ejecuta compactación puntual para un job_id / run_id desde CLI."""
    raw_ctx = _get_client(
        endpoint_url=settings.raw_s3_endpoint_url,
        region=settings.raw_s3_region,
        access_key=settings.raw_s3_access_key_id,
        secret_key=settings.raw_s3_secret_access_key,
    )
    target_ctx = _get_client(
        endpoint_url=settings.target_s3_endpoint_url,
        region=settings.target_s3_region,
        access_key=settings.target_s3_access_key_id,
        secret_key=settings.target_s3_secret_access_key,
    )
    async with raw_ctx as raw_client, target_ctx as target_client:
        await compact_single_run(
            raw_client,
            target_client,
            job_id=job_id,
            run_id=run_id,
            force=force,
            raw_bucket=settings.raw_s3_bucket_name,
            target_bucket=settings.target_s3_bucket_name,
        )


def _parse_cli_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Compactador S3 Data Lake (Batch y Fast-Batch)")
    parser.add_argument(
        "--fast-daemon",
        action="store_true",
        help="Ejecuta el listener reactivo sobre Redis compaction:fast:queue para runs fast_batch.",
    )
    parser.add_argument(
        "--job-id",
        type=str,
        default=None,
        help="Compacta únicamente el job_id especificado.",
    )
    parser.add_argument(
        "--run-id",
        type=str,
        default=None,
        help="Opcional junto a --job-id: compacta únicamente el prefijo run_id=... especificado.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Omite los umbrales batch de tamaño (300 MB) e inactividad (7 min).",
    )
    return parser.parse_args()


if __name__ == "__main__":
    cli_args = _parse_cli_args()
    if cli_args.fast_daemon:
        asyncio.run(run_fast_daemon())
    elif cli_args.job_id:
        asyncio.run(run_single_job_cli(cli_args.job_id, cli_args.run_id, cli_args.force))
    else:
        asyncio.run(main())
