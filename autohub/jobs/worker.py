"""Dedicated scheduler process: ``python -m autohub.jobs.worker``.

Runs the monthly pipeline schedule and nothing else, so ingestion and its paid
Gemini / SerpApi calls happen in exactly one place rather than in every web
replica. The pipeline's advisory lock still guards against an overlapping run
(for example one started from the admin API).
"""

from __future__ import annotations

import logging
import signal
import threading

from autohub.core.logging import configure_logging
from autohub.jobs.scheduler import start_scheduler, stop_scheduler

logger = logging.getLogger("autohub.worker")


def main() -> None:
    configure_logging()
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    start_scheduler()
    logger.info("worker_started")
    try:
        stop.wait()
    finally:
        stop_scheduler()
        logger.info("worker_stopped")


if __name__ == "__main__":
    main()
