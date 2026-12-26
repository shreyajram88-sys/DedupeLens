"""The slow tasks. They take and return plain JSON data, so they can also run in a
separate process, as they do in the online version (see isolated.py)."""

from pathlib import Path
from typing import Any

from ..resolver import CleanupError
from ..samples import build_files
from ..scanner import ScanError
from ..service import Service
from ..similarity import SimilarPair
from ..similarity.extract import LOCKED
from .security import resolve_allowed

MAX_PAIRS_SHOWN = 200


def run(name: str, data_dir: Path, **options: Any) -> dict:
    return TASKS[name](data_dir, **options)


def scan(data_dir: Path, folder: str) -> dict:
    with Service(data_dir, recover=False) as service:
        try:
            scan_id, _ = service.scan(folder)
        except NotADirectoryError as error:
            raise CleanupError(str(error)) from None
    return {"scan_id": scan_id}


def write_samples(data_dir: Path, folder: str) -> dict:
    """Write the made-up sample files, then scan them."""
    for name, data in build_files().items():
        path = Path(folder) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return scan(data_dir, folder)


def compare(
    data_dir: Path,
    scan_id: int,
    meaning: bool = False,
    passwords: tuple[str, ...] = (),
    read_scans: bool = False,
    allowed: tuple[str, ...] = (),
) -> dict:
    """Find near-duplicates. "allowed" lists the folders that photos may be read from."""
    with Service(data_dir, recover=False) as service:
        root = Path(service.get_scan(scan_id).root_path)
        result = service.find_similar(scan_id, meaning, passwords, read_scans)
        may_open = [*map(Path, allowed), service.uploads_dir]
        skipped = [describe_error(service, error, root) for error in result.skipped]
    return {
        **describe_pairs(result.pairs, root, may_open),
        "skipped": skipped,
        "locked": sum(error.message == LOCKED for error in result.skipped),
    }


TASKS = {"scan": scan, "samples": write_samples, "compare": compare}


# --- Turning results into JSON -----------------------------------------------


def describe_error(service: Service, error: ScanError, root: Path) -> dict[str, str]:
    path = Path(error.path)
    # Where uploads are kept means nothing to the user, and online it is private.
    if service.is_upload(path) and path != root:
        path = path.relative_to(root)
    return {"path": str(path), "message": error.message}


def _photo_details(path: str, may_open: list[Path]) -> str:
    from ..similarity.photos import describe_photo

    try:
        return describe_photo(resolve_allowed(path, may_open))
    except Exception:  # The details are a bonus, so leave them out if anything fails.
        return ""


def describe_pairs(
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
