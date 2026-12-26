"""Checks on everything the browser sends. Nothing from a request is trusted."""

import re
from pathlib import Path

from fastapi import Request
from fastapi.responses import JSONResponse, Response

MAX_UPLOAD_BYTES = 100 * 1024 * 1024
MAX_OTHER_BYTES = 5 * 1024 * 1024
# The dashboard may only load its own files, and no site may show it in a frame.
CONTENT_SECURITY_POLICY = (
    "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
)
# Windows treats these names as devices, even with an extension.
RESERVED_NAMES = re.compile(r"(con|prn|aux|nul|com\d|lpt\d)(\.|$)", re.IGNORECASE)


class FolderNotAllowed(Exception):
    pass


def resolve_allowed(folder: str, allowed: list[Path]) -> Path:
    """Return the real path, if it is inside one of the allowed folders."""
    refused = FolderNotAllowed("That folder is outside the ones DedupeLens may open")
    # Just looking at a \\server\share path can send your Windows login to it.
    if folder.replace("\\", "/").startswith("//") or not Path(folder).is_absolute():
        raise refused
    try:
        # resolve() removes ".." and follows links, so tricks show up here.
        path = Path(folder).resolve()
    except (OSError, ValueError):
        raise refused from None
    if "\0" in folder or not any(path.is_relative_to(root) for root in allowed):
        raise refused
    return path


def safe_file_name(name: str | None) -> str:
    """Turn a name from the browser into a plain file name with no folder part."""
    name = (name or "").replace("\\", "/").split("/")[-1]
    name = re.sub(r"[^\w .()\-]", "_", name).strip(" .")
    if not name:
        return "file"
    if RESERVED_NAMES.match(name):
        name = f"_{name}"
    path = Path(name)
    return path.stem[:80] + path.suffix[:20]


async def guard_requests(request: Request, call_next) -> Response:
    """Runs before and after every request."""
    refusal = _reason_to_refuse(request)
    if refusal:
        status, message = refusal
        response: Response = JSONResponse({"detail": message}, status)
    else:
        response = await call_next(request)

    if request.url.path != "/docs":  # The built-in API page loads outside scripts.
        response.headers["Content-Security-Policy"] = CONTENT_SECURITY_POLICY
    response.headers["X-Content-Type-Options"] = "nosniff"
    # Other websites may not show our pictures, such as photo previews.
    response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Cache-Control"] = "no-cache"
    return response


def _reason_to_refuse(request: Request) -> tuple[int, str] | None:
    if request.method in ("GET", "HEAD"):
        return None
    # Browsers don't let other websites add custom headers to a request without
    # asking us first, and we never agree. So this must be our own page.
    if request.headers.get("X-DedupeLens") != "1":
        return 403, "This request did not come from the DedupeLens page"
    if "transfer-encoding" in request.headers:
        return 411, "The size of the request must be stated"
    is_upload = request.url.path == "/api/uploads"
    limit = MAX_UPLOAD_BYTES if is_upload else MAX_OTHER_BYTES
    if int(request.headers.get("content-length", 0)) > limit:
        return 413, f"Too large. The limit is {limit // (1024 * 1024)} MB"
    return None
