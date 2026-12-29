import asyncio
from contextlib import asynccontextmanager, suppress

from fastapi import APIRouter, FastAPI
from dependencies.dependencies import (
    get_task_producer,
    get_task_producer_dynamic,
    get_task_producer_static_fast,
    get_task_producer_dynamic_fast,
    get_db_connection_manager,
    get_domain_policy_repository,
    get_domain_policy_service,
    get_run_repository,
    get_run_tracking_service,
    get_monitor_service,
)
from scraping.controller import routesScrapingTasks
from scraping.domain_controller import domain_router
from scraping.monitor_controller import monitor_router
from config.settings import settings
from shared.logging import Logger

logger = Logger(__name__)


async def _background_db_health_and_sync(interval_seconds: float = 30.0):
    """
    Corrutina de fondo que asegura la auto-reconexion a PostgreSQL si arranca tarde
    o tras caidas temporales, y mantiene la memoria RAM L1 sincronizada periodicamente.
    """
    db_manager = get_db_connection_manager()
    repo = get_domain_policy_repository()
    run_repo = get_run_repository()
    service = get_domain_policy_service()

    while True:
        try:
            await asyncio.sleep(interval_seconds)
            if db_manager.pool is None:
                pool = await db_manager.connect(max_retries=1)
                if pool:
                    repo.set_pool(pool)
                    run_repo.set_pool(pool)
                    await run_repo.ensure_schema()
                    await service.sync_from_db()
                    logger.info("Auto-reconexion exitosa a PostgreSQL. Politicas y scraping_runs sincronizados.")
            else:
                # Sincronizacion periodica para capturar inserciones directas en BD
                await service.sync_from_db()
        except Exception as e:
            logger.debug("Error en ciclo de background sync con PostgreSQL: %s", e)


async def _background_deadline_watchdog(interval_seconds: float = 10.0):
    """
    Vigila ejecuciones fast_batch vencidas por deadline_at y dispara su cierre parcial
    atómico (COMPACTING_PARTIAL) para proteger el SLA de orquestadores como Airflow.
    """
    run_tracker = get_run_tracking_service()
    while True:
        try:
            await asyncio.sleep(interval_seconds)
            await run_tracker.check_and_expire_deadlines()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.debug("Error en ciclo de watchdog de deadlines fast_batch: %s", e)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 1. Warm-up del cliente SQS y su pool de conexiones
    get_task_producer()

    # 2. Conectar a PostgreSQL, garantizar tabla scraping_runs y sincronizar politicas
    db_manager = get_db_connection_manager()
    pool = await db_manager.connect()
    if pool:
        get_domain_policy_repository().set_pool(pool)
        run_repo = get_run_repository()
        run_repo.set_pool(pool)
        await run_repo.ensure_schema()
        await get_domain_policy_service().sync_from_db()

    # 3. Lanzar tareas de fondo: auto-reconexion PostgreSQL + watchdog de deadlines fast_batch
    sync_task = asyncio.create_task(_background_db_health_and_sync(interval_seconds=30.0))
    watchdog_task = asyncio.create_task(
        _background_deadline_watchdog(
            interval_seconds=settings.fast_batch_watchdog_interval_seconds
        )
    )

    yield

    # 4. Cierre ordenado de conexiones y tareas de fondo al apagar la app
    for bg_task in (sync_task, watchdog_task):
        bg_task.cancel()
        with suppress(asyncio.CancelledError):
            await bg_task

    await get_monitor_service().close()
    await get_run_tracking_service().close()
    await get_task_producer().close()
    await get_task_producer_dynamic().close()
    static_fast = get_task_producer_static_fast()
    if static_fast:
        await static_fast.close()
    dynamic_fast = get_task_producer_dynamic_fast()
    if dynamic_fast:
        await dynamic_fast.close()
    await db_manager.close()


app = FastAPI(
    title="Web Scraping Distributed",
    version="1.0",
    description="API para orquestar tareas de web scraping distribuidas con gobernanza de dominios",
    lifespan=lifespan,
)

# Control de versiones - V1
api_v1_router = APIRouter(prefix="/v1")

# Rutas de la version 1
api_v1_router.include_router(routesScrapingTasks)
api_v1_router.include_router(domain_router)
api_v1_router.include_router(monitor_router)

# Importación de las rutas por version
app.include_router(api_v1_router)

if settings.dashboard_enabled:
    try:
        from dashboard import mount_dashboard

        mount_dashboard(app, mount_path="/dashboard")
    except Exception as exc:
        logger.warning(f"No se pudo montar el dashboard NiceGUI: {exc}")

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app="main:app",
        host=settings.producer_host,
        port=settings.producer_port,
        reload=settings.debug_mode,
    )
