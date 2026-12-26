"""Find exact duplicate files. This module only reads; it never changes files."""

import os
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from .hashing import sha256_file


@dataclass(frozen=True)
class FileRecord:
    path: Path
    size_bytes: int
    modified_ns: int  # Nanoseconds: whole numbers compare exactly.


@dataclass(frozen=True)
class ScanError:
    path: Path
    message: str


@dataclass(frozen=True)
class DuplicateGroup:
    sha256: str
    size_bytes: int
    files: list[FileRecord]

    @property
    def reclaimable_bytes(self) -> int:
        # One copy must always stay, so it is not counted as wasted space.
        return self.size_bytes * (len(self.files) - 1)


@dataclass
class ScanResult:
    root: Path
    files: list[FileRecord] = field(default_factory=list)
    hard_links: list[FileRecord] = field(default_factory=list)
    duplicate_groups: list[DuplicateGroup] = field(default_factory=list)
    errors: list[ScanError] = field(default_factory=list)

    @property
    def total_bytes(self) -> int:
        return sum(file.size_bytes for file in self.files)

    @property
    def empty_files(self) -> list[FileRecord]:
        return [file for file in self.files if file.size_bytes == 0]

    @property
    def duplicate_count(self) -> int:
        return sum(len(group.files) - 1 for group in self.duplicate_groups)

    @property
    def reclaimable_bytes(self) -> int:
        return sum(group.reclaimable_bytes for group in self.duplicate_groups)


def scan_folder(root: str | Path, exclude: Path | None = None) -> ScanResult:
    """Scan a folder and its subfolders for files with identical content.

    The "exclude" folder is skipped, so quarantined files are not found again.
    """
    root = Path(root).resolve()
    if not root.is_dir():
        raise NotADirectoryError(f"Not a folder: {root}")

    result = ScanResult(root)
    _collect_files(result, exclude)
    _find_duplicates(result)
    return result


def _collect_files(result: ScanResult, exclude: Path | None) -> None:
    """Fill in result.files, recording anything that cannot be read."""
    paths: list[Path] = []
    folders = [result.root]
    while folders:
        folder = folders.pop()
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    # Links could lead outside the chosen folder or loop forever.
                    if entry.is_symlink() or entry.is_junction():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        if Path(entry.path) != exclude:
                            folders.append(Path(entry.path))
                    elif entry.is_file(follow_symlinks=False):
                        paths.append(Path(entry.path))
        except OSError as error:
            result.errors.append(_scan_error(folder, error))

    seen_file_ids: set[tuple[int, int]] = set()
    for path in sorted(paths):  # Sorting gives the same report every time.
        try:
            str(path).encode("utf-8")
        except UnicodeEncodeError:
            # Rare broken names cannot be saved in the database.
            result.errors.append(ScanError(path, "File name is not valid text"))
            continue
        try:
            # On Windows, scandir's own stat() leaves out the file ID.
            info = os.stat(path, follow_symlinks=False)
        except OSError as error:
            result.errors.append(_scan_error(path, error))
            continue

        record = FileRecord(path, info.st_size, info.st_mtime_ns)
        file_id = (info.st_dev, info.st_ino)
        # Hard links are two names for one file on disk, so they waste no space.
        # Some file systems report ID 0, meaning "unknown".
        if info.st_ino and file_id in seen_file_ids:
            result.hard_links.append(record)
        else:
            seen_file_ids.add(file_id)
            result.files.append(record)


def _find_duplicates(result: ScanResult) -> None:
    """Group files by size first, then hash only the possible matches."""
    by_size: defaultdict[int, list[FileRecord]] = defaultdict(list)
    for file in result.files:
        if file.size_bytes > 0:
            by_size[file.size_bytes].append(file)

    for size, candidates in by_size.items():
        if len(candidates) < 2:
            continue  # No other file has this size, so it cannot be a duplicate.

        by_hash: defaultdict[str, list[FileRecord]] = defaultdict(list)
        for file in candidates:
            try:
                by_hash[sha256_file(file.path)].append(file)
            except OSError as error:
                result.errors.append(_scan_error(file.path, error))

        for sha256, matches in by_hash.items():
            if len(matches) > 1:
                result.duplicate_groups.append(DuplicateGroup(sha256, size, matches))

    # Show the biggest savings first.
    result.duplicate_groups.sort(key=lambda group: group.reclaimable_bytes, reverse=True)


def _scan_error(path: Path, error: OSError) -> ScanError:
    return ScanError(path, error.strerror or str(error))
