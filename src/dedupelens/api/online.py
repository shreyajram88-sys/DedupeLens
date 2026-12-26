"""The online version: many visitors at once, each with a private space.

The dashboard was written for one person on their own computer. So each visitor gets
their own copy of it, with its own folder, database and list of jobs. Nothing is
shared, so no page has to remember to check who owns what.

A visitor is recognised by a long random cookie. The spaces are remembered in memory
only, so this must run as a single process.
"""

import asyncio
import hashlib
import logging
import re
import secrets
import shutil
import threading
import time
from collections.abc import AsyncIterator, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .app import STATIC, add_pages, create_app
from .jobs import JobRunner, TooBusy
from .security import guard_requests

# "__Host-" makes the browser insist that this exact site set it, over HTTPS.
COOKIE = "__Host-dedupelens"
TOKEN = re.compile(r"[\w-]{43}", re.ASCII)
KEEP_SECONDS = 60 * 60  # After the last request.
SWEEP_SECONDS = 60
MAX_VISITORS = 100
MAX_VISITOR_BYTES = 200 * 1024 * 1024
MAX_TOTAL_BYTES = 2 * 1024 * 1024 * 1024
SMALLEST_CHARGE = 1024 * 1024  # So thousands of tiny uploads also reach the limit.
WORKERS = 2

__all__ = ["COOKIE", "Full", "TooBusy", "Visitors", "create_online_app"]
logger = logging.getLogger(__name__)


class Full(Exception):
    def __init__(self, message: str, status: int = 503):
        super().__init__(message)
        self.status = status


@dataclass
class Space:
    folder: Path
    app: FastAPI
    jobs: JobRunner
    last_used: float
    used_bytes: int = 0
    requests: int = 0  # Being answered right now.

    @property
    def in_use(self) -> bool:
        return self.requests > 0 or self.jobs.busy


class Visitors:
    def __init__(
        self,
        root: Path,
        host_names: list[str],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._root = Path(root).resolve()
        self._host_names = host_names
        self._clock = clock
        self._pool = ThreadPoolExecutor(WORKERS)
        self._lock = threading.Lock()
        self._spaces: dict[str, Space] = {}
        self._leaving: list[Space] = []  # No longer reachable, but not yet deleted.

    def enter(self, token: str) -> Space:
        """Find or make a visitor's space. Call leave() afterwards."""
        # Only a hash is kept, so a leak of our memory would not reveal the cookies.
        key = hashlib.sha256(token.encode()).hexdigest()
        with self._lock:
            space = self._spaces.get(key)
            if space is None:
                self._make_room()
                space = self._spaces[key] = self._new_space()
            space.requests += 1
            space.last_used = self._clock()
            return space

    def leave(self, space: Space) -> None:
        with self._lock:
            space.requests -= 1
            space.last_used = self._clock()

    def charge(self, space: Space, size: int) -> None:
        """Count an upload before it is accepted, so the disk cannot fill up."""
        size = max(size, SMALLEST_CHARGE)
        with self._lock:
            if space.used_bytes + size > MAX_VISITOR_BYTES:
                limit = MAX_VISITOR_BYTES // (1024 * 1024)
                raise Full(f"That is over your {limit} MB. Delete your files first.", 413)
            everyone = [*self._spaces.values(), *self._leaving]
            if sum(other.used_bytes for other in everyone) + size > MAX_TOTAL_BYTES:
                raise Full("DedupeLens is full right now. Please try again later.")
            space.used_bytes += size

    def forget(self, token: str) -> bool:
        """Delete a visitor's space. False means it must wait for a running job."""
        key = hashlib.sha256(token.encode()).hexdigest()
        with self._lock:
            space = self._spaces.pop(key, None)
            if space is None:
                return True
            self._leaving.append(space)
        self._delete_leaving()
        with self._lock:
            return space not in self._leaving

    def sweep(self) -> None:
        """Delete the spaces that nobody has used for a while."""
        with self._lock:
            oldest_allowed = self._clock() - KEEP_SECONDS
            for key, space in list(self._spaces.items()):
                if space.last_used < oldest_allowed and not space.in_use:
                    self._leaving.append(self._spaces.pop(key))
        self._delete_leaving()

    def clear(self) -> None:
        """Delete everything left by an earlier run."""
        shutil.rmtree(self._root, ignore_errors=True)

    def close(self) -> None:
        self._pool.shutdown(wait=True, cancel_futures=True)
        self.clear()

    def _new_space(self) -> Space:
        # A new random name each time, so a deleted space is never reused.
        folder = self._root / secrets.token_hex(16)
        folder.mkdir(parents=True)
        jobs = JobRunner(self._pool, max_running=1)
        app = create_app(folder, [], jobs, self._host_names, online=True)
        return Space(folder, app, jobs, self._clock())

    def _make_room(self) -> None:
        if len(self._spaces) < MAX_VISITORS:
            return
        # Someone who has uploaded nothing loses nothing.
        idle = [
            (space.last_used, key)
            for key, space in self._spaces.items()
            if not space.used_bytes and not space.in_use
        ]
        if not idle:
            raise Full("Too many people are using DedupeLens. Please try again later.")
        self._leaving.append(self._spaces.pop(min(idle)[1]))

    def _delete_leaving(self) -> None:
        with self._lock:
            ready = [space for space in self._leaving if not space.in_use]
        for space in ready:
            shutil.rmtree(space.folder, ignore_errors=True)
        with self._lock:
            # Any that could not be deleted stay listed, and are tried again.
            self._leaving = [s for s in self._leaving if s not in ready or s.folder.exists()]


def create_online_app(folder: Path, host_names: list[str]) -> FastAPI:
    visitors = Visitors(folder, host_names)

    async def sweep_regularly() -> None:
        while True:
            await asyncio.sleep(SWEEP_SECONDS)
            try:
                await asyncio.to_thread(visitors.sweep)
            except Exception:  # Keep going, or files would never be deleted again.
                logger.exception("Could not delete old files")

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        visitors.clear()
        sweeper = asyncio.create_task(sweep_regularly())
        yield
        sweeper.cancel()
        await asyncio.to_thread(visitors.close)

    app = FastAPI(title="DedupeLens", lifespan=lifespan, openapi_url=None)
    app.middleware("http")(guard_requests)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=host_names)

    @app.get("/", include_in_schema=False)
    def dashboard(request: Request) -> FileResponse:
        response = FileResponse(STATIC / "index.html")
        response.set_cookie(
            COOKIE,
            _token(request) or secrets.token_urlsafe(32),
            max_age=24 * 60 * 60,
            path="/",
            secure=True,
            httponly=True,
            # Not "strict", or someone arriving from a link would get a new space.
            samesite="lax",
        )
        return response

    add_pages(app)

    @app.delete("/api/my-files")
    def delete_my_files(request: Request) -> dict:
        token = _token(request)
        return {"deleted": visitors.forget(token) if token else True}

    async def send_to_own_space(scope, receive, send) -> None:
        if scope["type"] != "http":
            return
        request = Request(scope)
        token = _token(request)
        if token is None:
            message = "Your visit has ended. Reload the page to start again."
            await JSONResponse({"detail": message}, 401)(scope, receive, send)
            return
        try:
            space = visitors.enter(token)
        except Full as error:
            await _refuse(error)(scope, receive, send)
            return
        try:
            if request.method == "POST" and request.url.path in ("/api/uploads", "/api/samples"):
                visitors.charge(space, int(request.headers.get("content-length", 0)))
            await space.app(scope, receive, send)
        except Full as error:
            await _refuse(error)(scope, receive, send)
        finally:
            visitors.leave(space)

    app.mount("/", send_to_own_space)  # Everything not listed above.
    return app


def _token(request: Request) -> str | None:
    token = request.cookies.get(COOKIE, "")
    return token if TOKEN.fullmatch(token) else None


def _refuse(error: Full) -> Response:
    return JSONResponse({"detail": str(error)}, error.status)
