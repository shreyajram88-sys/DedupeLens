"""Run a slow task in a separate process that can be stopped.

The online version reads files from strangers. A damaged or harmful one could loop
forever, use all the memory, or crash Python. In its own process it can only spoil its
own result. A thread would not do, because Python cannot stop a thread.
"""

import json
import logging
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

from ..resolver import CleanupError
from . import tasks

TIME_LIMIT = 120  # Seconds.
MEMORY_LIMIT = 1024 * 1024 * 1024  # Linux only.
# "-I" stops Python from loading code out of the current folder.
COMMAND = [sys.executable, "-I", "-m", "dedupelens.api.isolated"]

logger = logging.getLogger(__name__)
running: set[subprocess.Popen] = set()
_lock = threading.Lock()


def run(name: str, data_dir: Path, memory: int | None = None, **options: Any) -> dict:
    """Do the same as tasks.run(), but in another process."""
    request = {
        "name": name,
        "data_dir": str(data_dir),
        "options": options,
        "memory": memory or MEMORY_LIMIT,
    }
    process = subprocess.Popen(
        COMMAND,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        env=environment(),
    )
    with _lock:
        running.add(process)
    try:
        # Sent as input, because other programs can see a process's arguments.
        output, _ = process.communicate(json.dumps(request).encode(), TIME_LIMIT)
    except subprocess.TimeoutExpired:
        raise CleanupError("That took too long, so it was stopped. Try fewer files.") from None
    finally:
        process.kill()  # Does nothing if it has already ended.
        process.communicate()
        with _lock:
            running.discard(process)
    try:
        answer = json.loads(output)
    except ValueError:
        logger.warning("The %s task crashed with code %s", name, process.returncode)
        raise CleanupError("These files could not be read. Try fewer files.") from None
    if "error" in answer:
        raise CleanupError(answer["error"])
    return answer["result"]


def stop_all() -> None:
    with _lock:
        for process in running:
            process.kill()


def environment() -> dict[str, str]:
    """Everything except our secrets, and one processor core per task."""
    kept = {k: v for k, v in os.environ.items() if not k.startswith("DEDUPELENS_SIGN_IN")}
    return {**kept, "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"}


def _limit_memory(size: int) -> None:
    try:
        import resource
    except ImportError:  # Windows.
        return
    resource.setrlimit(resource.RLIMIT_DATA, (size, size))


def main() -> None:
    request = json.load(sys.stdin.buffer)
    # Anything a library prints must not get mixed up with the answer.
    answers, sys.stdout = sys.stdout, sys.stderr
    _limit_memory(request["memory"])
    try:
        result = tasks.run(request["name"], Path(request["data_dir"]), **request["options"])
        answer = {"result": result}
    except CleanupError as error:
        answer = {"error": str(error)}
    json.dump(answer, answers)
    answers.flush()


if __name__ == "__main__":
    main()
