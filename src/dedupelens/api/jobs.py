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


class JobRunner:
    """Runs one job at a time, so two cleanups can never overlap."""

    def __init__(self) -> None:
        self._pool = ThreadPoolExecutor(max_workers=1)
        self._jobs: dict[str, Job] = {}

    def start(self, work: Callable[[], Any]) -> Job:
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
            job.error = "Something went wrong. See the terminal for details."
            job.status = "failed"
