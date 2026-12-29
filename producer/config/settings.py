from typing import Optional
from pydantic_settings import BaseSettings, SettingsConfigDict



class Settings(BaseSettings):
    num_max_tasks: int = 10
    producer_port: int = 8000
    producer_host: str = "localhost"
    debug_mode: bool = True
    default_region_aws: str = "us-east-1"
    sqs_endpoint_url: str = "http://localhost:9324"  # URL del endpoint de SQS local
    sqs_queue_url: str = "http://localhost:9324/000000000000/my-queue"  # URL de la cola SQS local
    sqs_queue_url_dynamic: str = "http://localhost:9324/000000000000/my-queue-dynamic"  # URL de la cola SQS local
    sqs_queue_url_static_fast: Optional[str] = None  # Cola prioritaria para fast_batch estatico
    sqs_queue_url_dynamic_fast: Optional[str] = None  # Cola prioritaria para fast_batch dinamico
    aws_access_key_id: str = "test"  # Clave de acceso de AWS (puede ser cualquier valor para pruebas locales)
    aws_secret_access_key: str = "test"  # Clave secreta de acceso de AWS (puede ser cualquier valor para pruebas locales)

    # Base de Datos PostgreSQL (Gobernanza de Dominios y Registro de Ejecuciones)
    postgres_host: str = "localhost"
    postgres_port: int = 5432
    postgres_user: str = "postgres"
    postgres_password: str = "postgres"
    postgres_db: str = "webscraping_db"

    # Redis (Contadores atomicos en caliente y cola de disparo de compactacion rapida)
    redis_host: str = "localhost"
    redis_port: int = 6379
    redis_password: Optional[str] = None
    redis_db: int = 0

    # Metadatos de Data Lake S3/MinIO para trazabilidad en GET /runs/{run_id}
    raw_s3_bucket_name: str = "scraping-data-lake"
    s3_prefix_raw_data: str = "raw-data"
    target_s3_bucket_name: str = "scraping-data-lake"
    s3_prefix_compacted_data: str = "compacted-data"

    # Configuracion Fast-Batch (SLA y Watchdog)
    fast_batch_default_deadline_seconds: int = 300
    fast_batch_watchdog_interval_seconds: float = 10.0

    # Dashboard NiceGUI y Monitorizacion
    dashboard_enabled: bool = True
    monitor_cache_ttl_seconds: float = 5.0
    proxy_budget_gb: float = 5.0
    k8s_namespace: str = "web-scraping-distributed"


    # Se usa model_config con SettingsConfigDict
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",  # Opcional: ignora variables extra en el .env
    )


# Creamos la instancia aquí
settings = Settings()
