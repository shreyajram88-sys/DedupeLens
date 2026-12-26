"""Run slow work in the background, so the page stays responsive."""

import logging
import secrets
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from ..resolver import CleanupError

MAX_JOBS_REMEMBERED = 100
logger = logging.getLogger(__name__)


@dataclass
class Job:
    id: str
    status: str = "running"  # running / done / failed
    result: Any = None
    error: str = ""


class TooBusy(Exception):
    pass


class JobRunner:
    """Runs one job at a time, so two cleanups can never overlap.

    The online version passes in a pool that all visitors share, and refuses a second
    job from the same visitor until the first has finished.
    """

    def __init__(
        self, pool: ThreadPoolExecutor | None = None, max_running: int | None = None
    ) -> None:
        self._pool = pool or ThreadPoolExecutor(max_workers=1)
        self._max_running = max_running
        self._jobs: dict[str, Job] = {}

    @property
    def busy(self) -> bool:
        return self._running() > 0

    def _running(self) -> int:
        return sum(job.status == "running" for job in list(self._jobs.values()))

    def start(self, work: Callable[[], Any]) -> Job:
        if self._max_running is not None and self._running() >= self._max_running:
            raise TooBusy("Please wait for the current check to finish")
        job = Job(secrets.token_urlsafe(12))
        self._jobs[job.id] = job
        while len(self._jobs) > MAX_JOBS_REMEMBERED:
            del self._jobs[next(iter(self._jobs))]  # The oldest one.
        self._pool.submit(self._run, job, work)
        return job

    def run_and_wait(self, work: Callable[[], Any]) -> Any:
        return self._pool.submit(work).result()

    def get(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id)

    def close(self) -> None:
        self._pool.shutdown(wait=True)

    def _run(self, job: Job, work: Callable[[], Any]) -> None:
        try:
            job.result = work()
            job.status = "done"
        except (CleanupError, NotADirectoryError) as error:
            job.error, job.status = str(error), "failed"
        except Exception:
            # Details go to the terminal, not to the browser.
            logger.exception("A background job failed")
            job.error = "Something went wrong. The details are in the DedupeLens log."
            job.status = "failed"
