"""The online version: many visitors at once, each with a private space.

The dashboard was written for one person on their own computer. So each visitor gets
their own copy of it, with its own folder, database and list of jobs. Nothing is
shared, so no page has to remember to check who owns what.

A visitor is recognised by a long random cookie. With sign-in set up, the cookie leads
to a person, so someone sees the same space on their phone and laptop. The spaces are remembered in memory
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
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import isolated, limits
from .app import STATIC, add_pages, create_app
from .jobs import JobRunner, TooBusy
from .limits import MB, Limiter, Sizes, address_of, refuse
from .security import guard_requests
from .sign_in import START_SECONDS, Person, SignIn, SignInError

# "__Host-" makes the browser insist that this exact site set it, over HTTPS.
COOKIE = "__Host-dedupelens"
START_COOKIE = "__Host-dedupelens-start"  # Only while someone is signing in.
SESSION_SECONDS = 24 * 60 * 60
MAX_SESSIONS = 10_000
TOKEN = re.compile(r"[\w-]{43}", re.ASCII)
KEEP_SECONDS = 60 * 60  # After the last request.
SWEEP_SECONDS = 60
MAX_VISITORS = 100
MAX_OTHER_BYTES = 64 * 1024  # For requests that are not uploads.
SMALLEST_CHARGE = MB  # So thousands of tiny uploads also reach the limit.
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
        sizes: Sizes | None = None,
    ) -> None:
        self._sizes = sizes or Sizes()
        self._root = Path(root).resolve()
        self._host_names = host_names
        self._clock = clock
        self._pool = ThreadPoolExecutor(WORKERS)
        self._lock = threading.Lock()
        self._spaces: dict[str, Space] = {}
        self._leaving: list[Space] = []  # No longer reachable, but not yet deleted.

    def enter(self, key: str) -> Space:
        """Find or make a visitor's space. Call leave() afterwards."""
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
            if space.used_bytes + size > self._sizes.visitor:
                limit = self._sizes.visitor // MB
                raise Full(f"That is over your {limit} MB. Delete your files first.", 413)
            everyone = [*self._spaces.values(), *self._leaving]
            if sum(other.used_bytes for other in everyone) + size > self._sizes.total:
                raise Full("DedupeLens is full right now. Please try again later.")
            space.used_bytes += size

    def forget(self, key: str) -> bool:
        """Delete a visitor's space. False means it must wait for a running job."""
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
        isolated.stop_all()
        self._pool.shutdown(wait=True, cancel_futures=True)
        self.clear()

    def _new_space(self) -> Space:
        # A new random name each time, so a deleted space is never reused.
        folder = self._root / secrets.token_hex(16)
        folder.mkdir(parents=True)
        jobs = JobRunner(self._pool, max_running=1)
        app = create_app(
            folder,
            [],
            jobs,
            self._host_names,
            online=True,
            task_memory=self._sizes.task,
        )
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


class Sessions:
    """Remembers who has signed in. A restart signs everyone out."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._people: dict[str, tuple[Person, float]] = {}

    def add(self, person: Person) -> str:
        token = secrets.token_urlsafe(32)
        with self._lock:
            while len(self._people) >= MAX_SESSIONS:
                del self._people[next(iter(self._people))]  # The oldest one.
            self._people[_hash(token)] = (person, time.monotonic())
        return token

    def find(self, token: str | None) -> Person | None:
        if token is None:
            return None
        with self._lock:
            person, since = self._people.get(_hash(token), (None, 0.0))
            if person and time.monotonic() - since > SESSION_SECONDS:
                del self._people[_hash(token)]
                return None
        return person

    def remove(self, token: str | None) -> None:
        if token is not None:
            with self._lock:
                self._people.pop(_hash(token), None)


def create_online_app(
    folder: Path,
    host_names: list[str],
    sign_in: SignIn | None = None,
    proxies: int = 0,
    sizes: Sizes | None = None,
) -> FastAPI:
    """Without "sign_in", every browser is a separate guest. That is for testing.

    "proxies" is how many of the host's own servers stand between visitors and us.
    """
    limiter = Limiter()
    sizes = sizes or Sizes()
    visitors = Visitors(folder, host_names, sizes=sizes)
    sessions = Sessions()

    def find_visitor(request: Request) -> str | None:
        """Return the key of the visitor's space."""
        token = _token(request)
        if sign_in is None:
            return token and f"guest:{_hash(token)}"
        person = sessions.find(token)
        return person and f"person:{person.id}"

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

    # Added last, so it runs first, before any upload is read.
    @app.middleware("http")
    async def limit_requests(request: Request, call_next) -> Response:
        address = address_of(request.scope, proxies)
        wait = limiter.wait_time("request", address, *limits.REQUESTS)
        if not wait and request.url.path == "/sign-in":
            wait = limiter.wait_time("sign-in", address, *limits.SIGN_INS)
        if not wait and _is_check(request):
            wait = limiter.wait_time("check", address, *limits.CHECKS_PER_ADDRESS)
            visitor = find_visitor(request)
            if visitor and not wait:
                wait = limiter.wait_time("check", visitor, *limits.CHECKS)
        if wait:
            return refuse(wait)
        most = sizes.upload if request.url.path == "/api/uploads" else MAX_OTHER_BYTES
        if _size(request) > most:
            limit = f"{most // MB} MB" if most >= MB else f"{most // 1024} KB"
            return JSONResponse({"detail": f"Too large. The limit is {limit}."}, 413)
        return await call_next(request)

    @app.get("/", include_in_schema=False)
    def dashboard(request: Request) -> FileResponse:
        response = FileResponse(STATIC / "index.html")
        if sign_in is None:
            token = _token(request) or secrets.token_urlsafe(32)
            _set_cookie(response, COOKIE, token, SESSION_SECONDS)
        return response

    add_pages(app)

    @app.get("/api/about")
    def about(request: Request) -> dict:
        person = sessions.find(_token(request))
        return {
            "online": True,
            "sign_in": sign_in is not None,
            "person": person and {"name": person.name, "email": person.email},
            "upload_mb": sizes.upload // MB,
        }

    if sign_in is not None:
        _add_sign_in(app, sign_in, sessions)

    @app.delete("/api/my-files")
    def delete_my_files(request: Request) -> dict:
        visitor = find_visitor(request)
        return {"deleted": visitors.forget(visitor) if visitor else True}

    async def send_to_own_space(scope, receive, send) -> None:
        if scope["type"] != "http":
            return
        request = Request(scope)
        visitor = find_visitor(request)
        if visitor is None:
            message = "Your visit has ended. Reload the page to start again."
            await JSONResponse({"detail": message}, 401)(scope, receive, send)
            return
        try:
            space = visitors.enter(visitor)
        except Full as error:
            await _refuse(error)(scope, receive, send)
            return
        try:
            if request.method == "POST" and request.url.path in ("/api/uploads", "/api/samples"):
                visitors.charge(space, _size(request))
            await space.app(scope, receive, send)
        except Full as error:
            await _refuse(error)(scope, receive, send)
        finally:
            visitors.leave(space)

    app.mount("/", send_to_own_space)  # Everything not listed above.
    return app


def _size(request: Request) -> int:
    size = request.headers.get("content-length", "0")
    return int(size) if size.isascii() and size.isdigit() else 0


def _is_check(request: Request) -> bool:
    """Uploading and comparing are the expensive requests."""
    path = request.url.path
    return request.method == "POST" and (
        path in ("/api/uploads", "/api/samples") or path.endswith("/similar")
    )


def _add_sign_in(app: FastAPI, sign_in: SignIn, sessions: Sessions) -> None:
    def back(result: str = "") -> RedirectResponse:
        response = RedirectResponse(f"/?sign-in={result}" if result else "/", 303)
        _set_cookie(response, START_COOKIE, "", 0)
        return response

    @app.get("/sign-in", include_in_schema=False)
    def start(request: Request) -> Response:
        # Cookies belong to one address, so "localhost" must become "127.0.0.1".
        ours = urlsplit(sign_in.our_address).netloc
        if request.headers["host"] != ours:
            return RedirectResponse(f"{sign_in.our_address}/sign-in", 303)
        try:
            address, state = sign_in.start()
        except SignInError as error:
            logger.warning("Sign-in could not start. %s", error)
            return back("failed")
        response = RedirectResponse(address, 303)
        _set_cookie(response, START_COOKIE, state, START_SECONDS)
        return response

    @app.get("/sign-in/callback", include_in_schema=False)
    def finish(
        request: Request, code: str = "", state: str = "", error: str = ""
    ) -> Response:
        if error == "access_denied":
            return back("cancelled")
        try:
            person = sign_in.finish(code, state, request.cookies.get(START_COOKIE, ""))
        except SignInError as problem:
            logger.warning("Sign-in failed. %s", problem)
            return back("failed")
        response = back()
        # Always a new cookie, so one that an attacker planted earlier is useless.
        _set_cookie(response, COOKIE, sessions.add(person), SESSION_SECONDS)
        return response

    @app.post("/api/sign-out")
    def sign_out(request: Request, response: Response) -> dict:
        sessions.remove(_token(request))
        _set_cookie(response, COOKIE, "", 0)
        try:
            return {"address": sign_in.sign_out_address()}
        except SignInError:
            return {"address": "/"}


def _set_cookie(response: Response, name: str, value: str, seconds: int) -> None:
    response.set_cookie(
        name,
        value,
        max_age=seconds,
        path="/",
        secure=True,
        httponly=True,
        # Not "strict", or someone arriving from a link would look like a stranger.
        samesite="lax",
    )


def _hash(token: str) -> str:
    """Only hashes are kept, so a leak of our memory would not reveal the cookies."""
    return hashlib.sha256(token.encode()).hexdigest()


def _token(request: Request) -> str | None:
    token = request.cookies.get(COOKIE, "")
    return token if TOKEN.fullmatch(token) else None


def _refuse(error: Full) -> Response:
    return JSONResponse({"detail": str(error)}, error.status)
