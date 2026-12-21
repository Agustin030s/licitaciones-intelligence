"""Worker como proceso separado: `python -m backend.worker.worker`.

Mismo código que los workers in-process de la API (services/run_executor.py), en su
propio proceso: en el compose es el servicio `worker`, y se escala aparte de la API
(con WORKER_CONCURRENCY=0 en la API, todo lo ejecutan estos procesos).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import sys

from backend.core.config import Settings, get_settings
from backend.core.logging_setup import configure_logging
from backend.core.observability import init_observability
from backend.services.run_executor import WorkerPool, recover_runs
from backend.services.runtime import open_runtime

logger = logging.getLogger(__name__)


async def run_worker(settings: Settings | None = None, stop: asyncio.Event | None = None) -> None:
    """Arranca el runtime y el pool; corre hasta SIGINT/SIGTERM (o hasta `stop`, en los tests)."""
    settings = settings or get_settings()
    observabilidad = await init_observability(settings)
    try:
        async with open_runtime(settings) as rt:
            rt.observability = observabilidad
            await recover_runs(rt)
            pool = WorkerPool(rt, max(1, settings.worker_concurrency), prefix=f"worker-{os.getpid()}")
            pool.start()
            parar = stop or asyncio.Event()
            for senal in (signal.SIGINT, signal.SIGTERM):
                # Windows no tiene add_signal_handler: Ctrl+C llega como KeyboardInterrupt.
                with contextlib.suppress(NotImplementedError, RuntimeError):
                    asyncio.get_running_loop().add_signal_handler(senal, parar.set)
            try:
                await parar.wait()
            finally:
                logger.info("Apagando el worker (espera hasta %.0f s a los runs en curso)", settings.shutdown_grace_s)
                await pool.stop(settings.shutdown_grace_s)
    finally:
        observabilidad.shutdown()


def main() -> int:
    settings = get_settings()
    configure_logging(settings.log_level, json_output=settings.log_json)
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(run_worker(settings))
    return 0


if __name__ == "__main__":
    sys.exit(main())
