"""Limit how often one person or internet address can ask for things."""

import ipaddress
import math
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from fastapi.responses import JSONResponse

# How many are allowed, and in how many seconds. An address can be a whole school or
# office, so these are far above what one person needs.
REQUESTS = (1200, 60)
SIGN_INS = (60, 10 * 60)
CHECKS = (60, 60 * 60)  # Uploads, sample files and comparisons, for one person.
CHECKS_PER_ADDRESS = (300, 60 * 60)
MAX_REMEMBERED = 50_000
MB = 1024 * 1024


@dataclass(frozen=True)
class Sizes:
    """How many bytes the online version may use."""

    upload: int = 100 * MB  # One upload.
    visitor: int = 200 * MB  # Everything one visitor has here.
    total: int = 2048 * MB  # Everything from everyone.
    task: int = 1024 * MB  # Memory for each process that reads files. Linux only.

    @classmethod
    def for_memory(cls, megabytes: int) -> "Sizes":
        """For a host such as Google Cloud Run, which has no disk.

        Files are kept in memory there. If the total ran out, the host would stop the
        whole app, so the shares below must fit even when all are used up at once.
        """
        if megabytes < 1024:
            raise ValueError("DedupeLens needs at least 1024 MB of memory")
        total = megabytes * 15 // 100
        return cls(
            upload=30 * MB,  # Cloud Run refuses requests over 32 MB.
            visitor=min(total, 100) * MB,
            total=total * MB,
            task=megabytes * 25 // 100 * MB,
        )


class Limiter:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._seen: dict[tuple[str, str], tuple[float, int]] = {}

    def __len__(self) -> int:
        return len(self._seen)

    def wait_time(self, rule: str, who: str, most: int, seconds: float) -> int:
        """Count one request. Returns 0, or how many seconds to wait if refused."""
        now = self._clock()
        with self._lock:
            ends, count = self._seen.get((rule, who), (0.0, 0))
            if now >= ends:
                self._seen.pop((rule, who), None)  # So it moves to the end, as the newest.
                ends, count = now + seconds, 0
            if count >= most:
                return max(math.ceil(ends - now), 1)
            self._seen[rule, who] = (ends, count + 1)
            while len(self._seen) > MAX_REMEMBERED:
                del self._seen[next(iter(self._seen))]  # The oldest one.
            return 0


def refuse(seconds: int) -> JSONResponse:
    wait = f"{seconds} seconds" if seconds < 90 else f"{round(seconds / 60)} minutes"
    return JSONResponse(
        {"detail": f"That is a lot of requests. Please try again in {wait}."},
        429,
        {"Retry-After": str(seconds)},
    )


def address_of(scope: dict[str, Any], proxies: int) -> str:
    """Return the visitor's internet address.

    A host puts its own server, a proxy, in front of ours. The proxy adds the visitor's
    address to the end of X-Forwarded-For. A visitor can send that header too, so only
    the entries that our own proxies added can be believed.
    """
    client = scope.get("client")
    address = client[0] if client else "unknown"
    if proxies:
        values = [v.decode("latin-1") for k, v in scope["headers"] if k == b"x-forwarded-for"]
        entries = [entry.strip() for entry in ",".join(values).split(",")]
        if len(entries) >= proxies and _is_address(entries[-proxies]):
            address = entries[-proxies]
    if _is_address(address) and ":" in address:
        # One home gets billions of IPv6 addresses, which all share the first half.
        return str(ipaddress.ip_network((address, 64), strict=False))
    return address


def _is_address(text: str) -> bool:
    try:
        ipaddress.ip_address(text)
    except ValueError:
        return False
    return True
