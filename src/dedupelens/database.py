"""All SQL lives here. Other modules call these methods instead."""

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from .scanner import ScanError, ScanResult
from .similarity import SimilarPair

SCHEMA = """
CREATE TABLE IF NOT EXISTS scans (
    id INTEGER PRIMARY KEY,
    root_path TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    status TEXT NOT NULL,               -- complete / incomplete
    files_scanned INTEGER NOT NULL,
    total_bytes INTEGER NOT NULL,
    duplicate_count INTEGER NOT NULL,
    reclaimable_bytes INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY,
    scan_id INTEGER NOT NULL REFERENCES scans(id),
    path TEXT NOT NULL,
    size_bytes INTEGER,
    modified_ns INTEGER,
    sha256 TEXT,                        -- only set for files with a duplicate
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_files_match ON files(scan_id, size_bytes, sha256);

CREATE TABLE IF NOT EXISTS similar_pairs (
    id INTEGER PRIMARY KEY,
    scan_id INTEGER NOT NULL REFERENCES scans(id),
    kind TEXT NOT NULL,                 -- document / row / photo / related
    left_ref TEXT NOT NULL,
    right_ref TEXT NOT NULL,
    score REAL NOT NULL,
    method TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_similar_score ON similar_pairs(scan_id, score);

CREATE TABLE IF NOT EXISTS actions (
    id INTEGER PRIMARY KEY,
    scan_id INTEGER NOT NULL REFERENCES scans(id),
    file_id INTEGER NOT NULL REFERENCES files(id),
    kept_file_id INTEGER NOT NULL REFERENCES files(id),
    action TEXT NOT NULL,               -- quarantine / delete / hardlink / symlink
    original_path TEXT NOT NULL,
    quarantine_path TEXT,               -- for links, the temporary name used
    size_bytes INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    status TEXT NOT NULL,               -- see below
    message TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_actions_status ON actions(scan_id, status);
"""

# An action's status is one of:
#   pending                 started, but not finished
#   quarantined             moved, and can be restored
#   linked                  replaced by a link, and can be undone
#   deleted, purged         gone for good, directly or by emptying the quarantine
#   restored                undone
#   skipped, failed         nothing changed
GONE = "('pending', 'quarantined', 'linked', 'deleted', 'purged')"
FREES_SPACE = "('linked', 'deleted', 'purged')"


@dataclass(frozen=True)
class ScanSummary:
    id: int
    root_path: str
    started_at: str
    status: str
    files_scanned: int
    total_bytes: int
    duplicate_count: int
    reclaimable_bytes: int
    similar_count: int


@dataclass(frozen=True)
class StoredFile:
    id: int
    path: Path
    size_bytes: int
    modified_ns: int
    sha256: str


@dataclass(frozen=True)
class Action:
    id: int
    action: str
    original_path: Path
    kept_path: Path
    quarantine_path: Path
    size_bytes: int
    sha256: str
    status: str


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class Database:
    def __init__(self, path: Path):
        self._connection = sqlite3.connect(path)
        self._connection.row_factory = sqlite3.Row  # Read columns by name.
        self._connection.execute("PRAGMA foreign_keys = ON")  # Off by default.
        self._connection.executescript(SCHEMA)

    def close(self) -> None:
        self._connection.close()

    # "with self._connection" is a transaction: save everything or nothing.
    # Every "?" is filled in by SQLite, so a strange file name can't become SQL.

    def save_scan(self, result: ScanResult, started_at: str) -> int:
        hashes = {
            file.path: group.sha256
            for group in result.duplicate_groups
            for file in group.files
        }
        with self._connection:
            scan_id = self._connection.execute(
                """INSERT INTO scans (root_path, started_at, finished_at, status,
                       files_scanned, total_bytes, duplicate_count, reclaimable_bytes)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    str(result.root),
                    started_at,
                    utc_now(),
                    "incomplete" if result.errors else "complete",
                    len(result.files),
                    result.total_bytes,
                    result.duplicate_count,
                    result.reclaimable_bytes,
                ),
            ).lastrowid
            self._connection.executemany(
                """INSERT INTO files (scan_id, path, size_bytes, modified_ns, sha256)
                   VALUES (?, ?, ?, ?, ?)""",
                [
                    (scan_id, str(f.path), f.size_bytes, f.modified_ns, hashes.get(f.path))
                    for f in result.files
                ],
            )
            self._connection.executemany(
                "INSERT INTO files (scan_id, path, error) VALUES (?, ?, ?)",
                [(scan_id, _storable(e.path), e.message) for e in result.errors],
            )
        return scan_id

    def list_scans(self) -> list[ScanSummary]:
        return self._scans("ORDER BY id DESC")

    def get_scan(self, scan_id: int) -> ScanSummary | None:
        return next(iter(self._scans("WHERE id = ?", scan_id)), None)

    def _scans(self, ending: str, *values: int) -> list[ScanSummary]:
        # "ending" is always fixed text from this file, never user input.
        rows = self._connection.execute(
            f"""SELECT id, root_path, started_at, status, files_scanned, total_bytes,
                       duplicate_count, reclaimable_bytes,
                       (SELECT COUNT(*) FROM similar_pairs
                        WHERE scan_id = scans.id AND kind != 'related')
                           AS similar_count
                FROM scans {ending}""",
            values,
        )
        return [ScanSummary(**row) for row in rows]

    def scan_errors(self, scan_id: int) -> list[ScanError]:
        rows = self._connection.execute(
            "SELECT path, error FROM files WHERE scan_id = ? AND error IS NOT NULL",
            (scan_id,),
        )
        return [ScanError(Path(row["path"]), row["error"]) for row in rows]

    def duplicate_files(self, scan_id: int) -> list[StoredFile]:
        """Return a scan's duplicates, except files already moved away."""
        rows = self._connection.execute(
            f"""SELECT id, path, size_bytes, modified_ns, sha256 FROM files
               WHERE scan_id = ? AND sha256 IS NOT NULL
                 AND id NOT IN (SELECT file_id FROM actions
                                WHERE scan_id = ? AND status IN {GONE})
               ORDER BY id""",
            (scan_id, scan_id),
        )
        return [StoredFile(**{**row, "path": Path(row["path"])}) for row in rows]

    def paths_to_compare(self, scan_id: int) -> list[Path]:
        """Return a scan's readable files, with one path per set of exact copies."""
        rows = self._connection.execute(
            f"""SELECT path, size_bytes, sha256 FROM files
               WHERE scan_id = ? AND error IS NULL AND size_bytes > 0
                 AND id NOT IN (SELECT file_id FROM actions
                                WHERE scan_id = ? AND status IN {GONE})
               ORDER BY path""",
            (scan_id, scan_id),
        )
        paths = []
        seen: set[tuple[int, str]] = set()
        for row in rows:
            content = (row["size_bytes"], row["sha256"])
            if row["sha256"] and content in seen:
                continue
            seen.add(content)
            paths.append(Path(row["path"]))
        return paths

    def similar_pairs(self, scan_id: int) -> list[SimilarPair]:
        rows = self._connection.execute(
            """SELECT kind, left_ref AS left, right_ref AS right, score, method
               FROM similar_pairs WHERE scan_id = ? ORDER BY id""",
            (scan_id,),
        )
        return [SimilarPair(**row) for row in rows]

    def replace_similar_pairs(self, scan_id: int, pairs: list[SimilarPair]) -> None:
        with self._connection:
            self._connection.execute(
                "DELETE FROM similar_pairs WHERE scan_id = ?", (scan_id,)
            )
            self._connection.executemany(
                """INSERT INTO similar_pairs
                       (scan_id, kind, left_ref, right_ref, score, method)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                [(scan_id, p.kind, p.left, p.right, p.score, p.method) for p in pairs],
            )

    def start_action(
        self, scan_id: int, action: str, file: StoredFile, kept: StoredFile, folder: Path
    ) -> Action:
        """Record what is about to happen, so a crash leaves a trace."""
        with self._connection:
            action_id = self._connection.execute(
                """INSERT INTO actions (scan_id, file_id, kept_file_id, action,
                       original_path, size_bytes, sha256, status, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)""",
                (
                    scan_id,
                    file.id,
                    kept.id,
                    action,
                    str(file.path),
                    file.size_bytes,
                    file.sha256,
                    utc_now(),
                ),
            ).lastrowid
            if action == "quarantine":
                # The ID makes the name unique. Trimming avoids Windows' path limit.
                target = folder / f"{action_id}_{file.path.name[-80:]}"
            else:
                target = file.path.with_name(f".dedupelens-{action_id}.tmp")
            self._connection.execute(
                "UPDATE actions SET quarantine_path = ? WHERE id = ?",
                (str(target), action_id),
            )
        return self.get_action(action_id)

    def finish_action(self, action_id: int, status: str, message: str = "") -> None:
        with self._connection:
            self._connection.execute(
                "UPDATE actions SET status = ?, message = ? WHERE id = ?",
                (status, message, action_id),
            )

    def actions_with_status(self, *statuses: str) -> list[Action]:
        marks = ", ".join("?" * len(statuses))
        return self._actions(f"a.status IN ({marks})", *statuses)

    def get_action(self, action_id: int) -> Action | None:
        return next(iter(self._actions("a.id = ?", action_id)), None)

    def freed_bytes(self) -> int:
        """Return the space freed by every finished cleanup so far."""
        query = f"SELECT COALESCE(SUM(size_bytes), 0) FROM actions WHERE status IN {FREES_SPACE}"
        return self._connection.execute(query).fetchone()[0]

    def paths_with_content(self, sha256: str) -> list[Path]:
        """Return every place where any scan has seen this content."""
        rows = self._connection.execute(
            "SELECT DISTINCT path FROM files WHERE sha256 = ?", (sha256,)
        )
        return [Path(row["path"]) for row in rows]

    def _actions(self, condition: str, *values: str | int) -> list[Action]:
        # "condition" is always fixed text from this file, never user input.
        rows = self._connection.execute(
            f"""SELECT a.id, a.action, a.original_path, kept.path AS kept_path,
                       a.quarantine_path, a.size_bytes, a.sha256, a.status
                FROM actions a JOIN files kept ON kept.id = a.kept_file_id
                WHERE {condition} ORDER BY a.id""",
            values,
        )
        paths = ("original_path", "kept_path", "quarantine_path")
        return [
            Action(**{**row, **{name: Path(row[name]) for name in paths}}) for row in rows
        ]


def _storable(path: Path) -> str:
    """Escape characters that SQLite cannot store as text."""
    return str(path).encode("utf-8", "backslashreplace").decode("utf-8")
