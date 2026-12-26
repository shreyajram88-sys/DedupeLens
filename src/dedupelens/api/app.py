"""The web API. Like the command line, it leaves the real work to Service."""

import os
import secrets
import shutil
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from ..database import ScanSummary, StoredFile
from ..metrics import deduplication_ratio
from ..resolver import CleanupError, NotFoundError
from ..samples import build_files
from ..scanner import ScanError
from ..service import CleanupPlan, Outcome, Service
from ..similarity import SimilarPair
from ..similarity.extract import LOCKED
from .jobs import Job, JobRunner, TooBusy
from .security import FolderNotAllowed, guard_requests, resolve_allowed, safe_file_name

STATIC = Path(__file__).parent / "static"
MAX_GROUPS_SHOWN = 500
MAX_PAIRS_SHOWN = 200
MAX_UPLOADED_FILES = 200
MAX_PLANS_REMEMBERED = 50
CONFIRMATION_WORD = "DELETE"
SAMPLES_PREFIX = "samples-"


class ScanRequest(BaseModel):
    folder: str


class PreviewRequest(BaseModel):
    scan_id: int
    action: str
    remove: set[int] | None = None


class SimilarRequest(BaseModel):
    meaning: bool = False
    read_scans: bool = False
    # Used once to open locked files, then forgotten.
    passwords: list[str] = Field(default=[], max_length=20, repr=False)


class ConfirmRequest(BaseModel):
    confirmation: str = ""


class EmptyRequest(ConfirmRequest):
    action_ids: set[int]


def add_pages(app: FastAPI) -> None:
    """Add the files that make up the dashboard. They are the same for everyone."""
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    # These two make the dashboard installable. A service worker controls only the
    # folder it is served from, so it cannot live under /static.
    @app.get("/manifest.webmanifest", include_in_schema=False)
    def manifest() -> FileResponse:
        return FileResponse(
            STATIC / "manifest.webmanifest", media_type="application/manifest+json"
        )

    @app.get("/sw.js", include_in_schema=False)
    def service_worker() -> FileResponse:
        return FileResponse(STATIC / "sw.js", media_type="text/javascript")


def create_app(
    data_dir: Path,
    allowed_folders: list[Path],
    jobs: JobRunner | None = None,
    host_names: list[str] | None = None,
    online: bool = False,
) -> FastAPI:
    """Make the dashboard for one person. The online version makes one per visitor."""
    data_dir = Path(data_dir).resolve()
    allowed = [Path(folder).resolve() for folder in allowed_folders]
    jobs = jobs or JobRunner()
    plans: dict[str, CleanupPlan] = {}

    def open_service() -> Service:
        return Service(data_dir, recover=False)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        with Service(data_dir) as service:  # Also recovers from an earlier crash.
            # Uploads are temporary copies, so last time's can go.
            shutil.rmtree(service.uploads_dir, ignore_errors=True)
        yield
        jobs.close()

    app = FastAPI(
        title="DedupeLens",
        lifespan=lifespan,
        redoc_url=None,
        openapi_url=None if online else "/openapi.json",
    )
    app.middleware("http")(guard_requests)
    # Added last, so it runs first.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=host_names or ["127.0.0.1", "localhost"])

    # --- Errors become clear messages with the right status code ---

    def add_error(kind: type[Exception], status: int) -> None:
        async def respond(request: Request, error: Exception) -> JSONResponse:
            return JSONResponse({"detail": str(error)}, status)

        app.add_exception_handler(kind, respond)

    add_error(CleanupError, 400)
    add_error(NotFoundError, 404)
    add_error(FolderNotAllowed, 403)
    add_error(TooBusy, 429)

    # --- Pages ---

    add_pages(app)

    @app.get("/", include_in_schema=False)
    def dashboard() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    @app.get("/api/about")
    def about() -> dict:
        return {"online": online}

    # --- Scans ---

    @app.get("/api/folders")
    def list_folders(path: str | None = None) -> dict:
        """List the folders inside a folder, so the user can pick one."""
        if path is None:
            folders = [{"name": str(root), "path": str(root)} for root in allowed]
            return {"path": None, "parent": None, "folders": folders}
        folder = _existing_folder(path, allowed)
        try:
            with os.scandir(folder) as entries:
                inside = [
                    entry.name
                    for entry in entries
                    if entry.is_dir(follow_symlinks=False)
                    and not entry.is_junction()
                    and Path(entry.path) != data_dir
                ]
        except OSError as error:
            raise HTTPException(400, f"Could not open the folder: {error.strerror}") from None
        return {
            "path": str(folder),
            "parent": None if folder in allowed else str(folder.parent),
            "folders": [
                {"name": name, "path": str(folder / name)}
                for name in sorted(inside, key=str.casefold)
            ],
        }

    @app.post("/api/scans", status_code=202)
    def start_scan(body: ScanRequest) -> Job:
        folder = _existing_folder(body.folder, allowed)
        return jobs.start(lambda: scan(folder))

    def scan(folder: Path) -> dict:
        with open_service() as service:
            scan_id, _ = service.scan(folder)
        return {"scan_id": scan_id}

    @app.post("/api/uploads", status_code=202)
    def upload(files: list[UploadFile]) -> Job:
        """Copy the files to a private folder and scan that."""
        if len(files) > MAX_UPLOADED_FILES:
            raise HTTPException(400, f"Choose up to {MAX_UPLOADED_FILES} files")
        with open_service() as service:
            folder = service.uploads_dir / secrets.token_hex(8)
        folder.mkdir(parents=True)
        for file in files:
            _save_upload(file, folder)
        return jobs.start(lambda: scan(folder))

    @app.post("/api/samples", status_code=202)
    def load_samples() -> Job:
        """Write the made-up sample files to a private folder and scan that."""
        with open_service() as service:
            folder = service.uploads_dir / f"{SAMPLES_PREFIX}{secrets.token_hex(8)}"

        def write_and_scan() -> dict:
            for name, data in build_files().items():
                path = folder / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
            return scan(folder)

        return jobs.start(write_and_scan)

    @app.get("/api/jobs/{job_id}")
    def get_job(job_id: str) -> Job:
        job = jobs.get(job_id)
        if job is None:
            raise NotFoundError("That task is no longer known")
        return job

    @app.get("/api/scans")
    def list_scans() -> dict:
        with open_service() as service:
            return {
                "scans": [_describe_scan(service, scan) for scan in service.history()],
                "freed_bytes": service.freed_bytes(),
            }

    @app.get("/api/scans/{scan_id}")
    def get_scan(scan_id: int) -> dict:
        """Return a scan's figures, less anything cleaned up since."""
        with open_service() as service:
            scan = service.get_scan(scan_id)
            groups = service.duplicate_groups(scan_id)
            left = sum(group[0].size_bytes * (len(group) - 1) for group in groups)
            unique = scan.total_bytes - scan.reclaimable_bytes
            return {
                **_describe_scan(service, scan),
                "total_bytes": unique + left,
                "unique_bytes": unique,
                "reclaimable_bytes": left,
                "duplicate_count": sum(len(group) - 1 for group in groups),
                "ratio": deduplication_ratio(unique + left, left),
                "errors": [
                    _describe_error(service, error, Path(scan.root_path))
                    for error in service.scan_errors(scan_id)
                ],
            }

    @app.get("/api/scans/{scan_id}/duplicates")
    def get_duplicates(scan_id: int) -> dict:
        """Return groups of exact copies. The first file in each is the one to keep."""
        with open_service() as service:
            root = Path(service.get_scan(scan_id).root_path)
            groups = service.duplicate_groups(scan_id)
        return {
            "total": len(groups),
            "groups": [
                {
                    "size_bytes": group[0].size_bytes,
                    "sha256": group[0].sha256,
                    "files": [_describe_file(file, root) for file in group],
                }
                for group in groups[:MAX_GROUPS_SHOWN]
            ],
        }

    # --- Near-duplicates ---

    @app.post("/api/scans/{scan_id}/similar", status_code=202)
    def start_similar(scan_id: int, body: SimilarRequest | None = None) -> Job:
        options = body or SimilarRequest()
        if online and (options.meaning or options.read_scans):
            # One long scan would keep every other visitor waiting.
            raise HTTPException(400, "That is only in the version for your own computer")

        def compare() -> dict:
            with open_service() as service:
                root = Path(service.get_scan(scan_id).root_path)
                result = service.find_similar(
                    scan_id, options.meaning, options.passwords, options.read_scans
                )
                may_open = [*allowed, service.uploads_dir]
                skipped = [_describe_error(service, e, root) for e in result.skipped]
            return {
                **_describe_pairs(result.pairs, root, may_open),
                "skipped": skipped,
                "locked": sum(error.message == LOCKED for error in result.skipped),
            }

        with open_service() as service:
            service.get_scan(scan_id)  # Give a 404 now rather than a failed job.
        return jobs.start(compare)

    @app.get("/api/scans/{scan_id}/similar")
    def get_similar(scan_id: int) -> dict:
        """Return saved pairs. Row contents are not saved, so "text" is empty."""
        with open_service() as service:
            root = Path(service.get_scan(scan_id).root_path)
            return {
                **_describe_pairs(
                    service.saved_pairs(scan_id), root, [*allowed, service.uploads_dir]
                ),
                "skipped": [],
                "locked": 0,
                "scans_ready": not online and service.scans_ready(),
                "meaning_ready": not online and service.meaning_ready(),
            }

    @app.get("/api/scans/{scan_id}/photos/{number}/{side}")
    def get_photo_preview(
        scan_id: int, number: int, side: Literal["left", "right"]
    ) -> Response:
        """Return a small copy of a photo from the saved pairs, and of nothing else."""
        from ..similarity.photos import make_thumbnail

        with open_service() as service:
            path = service.photo_path(scan_id, number, side)
            may_open = [*allowed, service.uploads_dir]
        # The file may have been swapped for a link to somewhere else since the scan.
        path = resolve_allowed(str(path), may_open)
        try:
            data = make_thumbnail(path)
        except Exception:  # Moved, deleted or damaged since the scan.
            raise NotFoundError("That photo can no longer be opened") from None
        return Response(data, media_type="image/jpeg")

    # --- Cleaning up: preview, then confirm that exact preview ---

    @app.post("/api/cleanup/preview")
    def preview_cleanup(body: PreviewRequest) -> dict:
        with open_service() as service:
            root = Path(service.get_scan(body.scan_id).root_path)
            plan = service.preview(body.scan_id, body.action, body.remove)
        plan_id = secrets.token_urlsafe(16)
        plans[plan_id] = plan
        while len(plans) > MAX_PLANS_REMEMBERED:
            del plans[next(iter(plans))]
        return {
            "plan_id": plan_id,
            "action": plan.action,
            "total_bytes": plan.total_bytes,
            "items": [
                {
                    "file": _describe_file(item.file, root)["name"],
                    "kept": _describe_file(item.kept, root)["name"],
                    "size_bytes": item.file.size_bytes,
                }
                for item in plan.items
            ],
        }

    @app.post("/api/cleanup/{plan_id}/confirm", status_code=202)
    def confirm_cleanup(plan_id: str, body: ConfirmRequest) -> Job:
        plan = plans.get(plan_id)
        if plan and plan.action == "delete":
            _require_word(body.confirmation)
        # pop() means a double click can't run the same plan twice.
        if plans.pop(plan_id, None) is None or plan is None:
            raise NotFoundError("That preview has been used or has expired")

        def clean() -> dict:
            with open_service() as service:
                return _describe_outcomes(service.clean_up(plan))

        return jobs.start(clean)

    @app.get("/api/actions")
    def list_actions() -> dict:
        """List everything that can still be undone."""
        with open_service() as service:
            return {
                "items": [
                    {
                        "id": action.id,
                        "path": str(action.original_path),
                        "kept_path": str(action.kept_path),
                        "size_bytes": action.size_bytes,
                        "status": action.status,
                    }
                    for action in service.undoable()
                ]
            }

    @app.post("/api/actions/{action_id}/restore")
    def restore(action_id: int) -> dict:
        def undo() -> dict:
            with open_service() as service:
                return {"path": str(service.restore(action_id))}

        return jobs.run_and_wait(undo)

    @app.post("/api/quarantine/empty", status_code=202)
    def empty_quarantine(body: EmptyRequest) -> Job:
        _require_word(body.confirmation)

        def empty() -> dict:
            with open_service() as service:
                return _describe_outcomes(service.empty_quarantine(body.action_ids))

        return jobs.start(empty)

    return app


def _existing_folder(folder: str, allowed: list[Path]) -> Path:
    path = resolve_allowed(folder, allowed)
    if not path.is_dir():
        raise NotFoundError("That folder does not exist")
    return path


def _require_word(text: str) -> None:
    if text != CONFIRMATION_WORD:
        raise CleanupError(f'Type "{CONFIRMATION_WORD}" to confirm')


def _save_upload(upload: UploadFile, folder: Path) -> None:
    name = Path(safe_file_name(upload.filename))
    number = 1
    while True:
        extra = f" ({number})" if number > 1 else ""
        try:
            # "x" never overwrites, so two files with one name are both kept.
            with open(folder / f"{name.stem}{extra}{name.suffix}", "xb") as target:
                shutil.copyfileobj(upload.file, target)
            return
        except FileExistsError:
            number += 1


# --- Turning results into JSON -----------------------------------------------


def _describe_scan(service: Service, scan: ScanSummary) -> dict[str, Any]:
    is_upload = service.is_upload(Path(scan.root_path))
    is_sample = is_upload and Path(scan.root_path).name.startswith(SAMPLES_PREFIX)
    folder = "Sample files" if is_sample else "Uploaded files"
    return {
        "id": scan.id,
        "folder": folder if is_upload else scan.root_path,
        "is_upload": is_upload,
        "started_at": scan.started_at,
        "status": scan.status,
        "files_scanned": scan.files_scanned,
        "duplicate_count": scan.duplicate_count,
        "reclaimable_bytes": scan.reclaimable_bytes,
        "similar_count": scan.similar_count,
    }


def _describe_error(service: Service, error: ScanError, root: Path) -> dict[str, str]:
    path = Path(error.path)
    # Where uploads are kept means nothing to the user, and online it is private.
    if service.is_upload(path) and path != root:
        path = path.relative_to(root)
    return {"path": str(path), "message": error.message}


def _describe_file(file: StoredFile, root: Path) -> dict[str, Any]:
    return {
        "id": file.id,
        "name": str(file.path.relative_to(root)),
        "modified_ms": file.modified_ns // 1_000_000,
    }


def _photo_details(path: str, may_open: list[Path]) -> str:
    from ..similarity.photos import describe_photo

    try:
        return describe_photo(resolve_allowed(path, may_open))
    except Exception:  # The details are a bonus, so leave them out if anything fails.
        return ""


def _describe_pairs(
    pairs: list[SimilarPair], root: Path, may_open: list[Path]
) -> dict[str, Any]:
    def side(reference: str, text: str) -> dict[str, Any]:
        path, marker, row = reference.rpartition("#row=")
        if not marker:
            path = reference
        return {
            "file": str(Path(path).relative_to(root)),
            "row": int(row) if marker else None,
            "text": text,
        }

    def text(pair: SimilarPair, reference: str, saved: str) -> str:
        return _photo_details(reference, may_open) if pair.kind == "photo" else saved

    def describe(chosen: list[SimilarPair]) -> list[dict[str, Any]]:
        return [
            {
                "kind": pair.kind,
                "score": pair.score,
                "left": side(pair.left, text(pair, pair.left, pair.left_text)),
                "right": side(pair.right, text(pair, pair.right, pair.right_text)),
            }
            for pair in chosen[:MAX_PAIRS_SHOWN]
        ]

    similar = [pair for pair in pairs if pair.kind in ("document", "row")]
    photos = [pair for pair in pairs if pair.kind == "photo"]
    related = [pair for pair in pairs if pair.kind == "related"]
    return {
        "total": len(similar),
        "pairs": describe(similar),
        "photos_total": len(photos),
        "photos": describe(photos),
        "related_total": len(related),
        "related": describe(related),
    }


def _describe_outcomes(outcomes: list[Outcome]) -> dict[str, Any]:
    problems = [o for o in outcomes if o.status in ("skipped", "failed")]
    return {
        "succeeded": len(outcomes) - len(problems),
        "problems": [{"path": str(o.path), "message": o.message} for o in problems],
    }
