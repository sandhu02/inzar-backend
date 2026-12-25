"""Worker entrypoint for PostgreSQL SKIP LOCKED background job queue."""

import asyncio
import logging
import os
import signal
import socket
import time
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import setup_logging
from app.db.session import AsyncSessionLocal
from app.jobs.handlers.fanout_alerts import handle_fanout_alerts
from app.jobs.handlers.lifecycle import handle_lifecycle_sweep
from app.jobs.handlers.review_incident import handle_review_dead_letter, handle_review_incident
from app.jobs.queue import JobQueue

logger = logging.getLogger("worker")

JobHandler = Callable[[dict[str, Any], AsyncSession], Awaitable[None]]
DeadLetterHandler = Callable[[dict[str, Any], AsyncSession, str], Awaitable[None]]


class Worker:
    def __init__(
        self,
        poll_interval_seconds: float = 1.0,
        lifecycle_interval_seconds: float | None = None,
    ) -> None:
        self.poll_interval = poll_interval_seconds
        self.lifecycle_interval = (
            lifecycle_interval_seconds
            if lifecycle_interval_seconds is not None
            else float(settings.LIFECYCLE_SWEEP_INTERVAL_SECONDS)
        )
        self.running = True
        self.worker_id = f"{socket.gethostname()}-{os.getpid()}"
        self._handlers: dict[str, JobHandler] = {
            "review_incident": handle_review_incident,
            "lifecycle_sweep": handle_lifecycle_sweep,
            "fanout_alerts": handle_fanout_alerts,
        }
        # Run when a job has used all its attempts, so its subject isn't left
        # half-done (e.g. a report stuck in "checking").
        self._dead_letter_handlers: dict[str, DeadLetterHandler] = {
            "review_incident": handle_review_dead_letter,
        }
        self._next_lifecycle_check = 0.0

    def register_handler(self, job_type: str, handler: JobHandler) -> None:
        self._handlers[job_type] = handler

    def register_dead_letter_handler(self, job_type: str, handler: DeadLetterHandler) -> None:
        self._dead_letter_handlers[job_type] = handler

    def stop(self) -> None:
        logger.info(f"Stopping worker {self.worker_id} gracefully...")
        self.running = False

    async def run(self) -> None:
        logger.info(f"Starting background worker {self.worker_id}...")
        self._install_signal_handlers()

        while self.running:
            try:
                await self._schedule_lifecycle_sweep()
                processed = await self._process_next_job()
                if not processed and self.running:
                    await asyncio.sleep(self.poll_interval)
            except Exception as e:
                logger.error(f"Unexpected worker loop error: {e}", exc_info=True)
                await asyncio.sleep(self.poll_interval)

        logger.info(f"Worker {self.worker_id} shut down.")

    def _install_signal_handlers(self) -> None:
        # Must run inside the loop that asyncio.run() created; handlers added to
        # any other loop never fire.
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self.stop)
            except (NotImplementedError, RuntimeError):
                # Windows: the loop doesn't support signal handlers.
                signal.signal(sig, lambda _s, _f: self.stop())

    async def _schedule_lifecycle_sweep(self) -> None:
        """Queue a lifecycle sweep every LIFECYCLE_SWEEP_INTERVAL_SECONDS, unless
        one is already waiting (several workers may share the queue)."""
        now = time.monotonic()
        if now < self._next_lifecycle_check:
            return
        self._next_lifecycle_check = now + self.lifecycle_interval

        async with AsyncSessionLocal() as session:
            queue = JobQueue(session)
            if await queue.has_pending("lifecycle_sweep"):
                return
            await queue.enqueue(job_type="lifecycle_sweep", payload={}, max_attempts=1)
            await session.commit()

    async def _process_next_job(self) -> bool:
        async with AsyncSessionLocal() as session:
            queue = JobQueue(session)
            job = await queue.claim_job(worker_id=self.worker_id)
            if not job:
                return False

            logger.info(
                f"Claimed job {job.id} of type '{job.type}' (attempt {job.attempts}/{job.max_attempts})"
            )
            await session.commit()

            handler = self._handlers.get(job.type)
            if not handler:
                logger.error(f"No handler registered for job type '{job.type}'")
                await queue.fail_job(job.id, f"No handler registered for job type '{job.type}'")
                await session.commit()
                return True

            job_id, job_type, payload = job.id, job.type, dict(job.payload)
            try:
                await handler(payload, session)
                await queue.complete_job(job_id)
                await session.commit()
                logger.info(f"Job {job_id} completed successfully.")
            except Exception as e:
                logger.error(f"Job {job_id} failed with error: {e}")
                await session.rollback()
                new_status = await queue.fail_job(job_id, str(e))
                await session.commit()
                if new_status == "dead_letter":
                    await self._run_dead_letter_handler(job_type, payload, str(e))

            return True

    async def _run_dead_letter_handler(
        self, job_type: str, payload: dict[str, Any], error: str
    ) -> None:
        handler = self._dead_letter_handlers.get(job_type)
        if handler is None:
            return
        try:
            async with AsyncSessionLocal() as session:
                await handler(payload, session, error)
                await session.commit()
        except Exception as e:
            logger.error(f"Dead-letter handler for '{job_type}' failed: {e}", exc_info=True)


def run_worker() -> None:
    setup_logging(settings.LOG_LEVEL)
    asyncio.run(Worker().run())


if __name__ == "__main__":
    run_worker()
