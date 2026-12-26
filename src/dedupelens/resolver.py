"""Check, move, link and delete files. This is the only module that changes the user's files."""

import errno
import os
import shutil
import sys
from pathlib import Path

from .hashing import sha256_file

# Errors meaning "this drive can't do a quick move", so copy instead.
NEEDS_COPY = {errno.EXDEV, errno.EPERM, errno.ENOTSUP}


class CleanupError(Exception):
    """The request was refused to keep the user's files safe."""


class NotFoundError(CleanupError):
    """The scan or item does not exist."""


def check_still_duplicates(file: Path, kept: Path, sha256: str) -> None:
    """Refuse unless both files still exist and still have the scanned content."""
    for path in (file, kept):
        # resolve() follows links. A different answer means a link was swapped in.
        if path.resolve() != path:
            raise CleanupError(f"{path.name} is now behind a link")
        if not path.is_file():
            raise CleanupError(f"{path.name} no longer exists")
        if sha256_file(path) != sha256:
            raise CleanupError(f"{path.name} changed after the scan")
    if os.path.samefile(file, kept):
        raise CleanupError("both names now point to the same file on disk")


def delete_file(path: Path) -> None:
    os.unlink(path)


def replace_with_link(file: Path, kept: Path, temporary: Path, kind: str) -> None:
    """Swap a duplicate for a link to the kept copy.

    The link is made under a temporary name first. If that fails, for example
    because the files are on different drives, the duplicate is still there.
    """
    if sys.platform == "win32":
        for path in (file, kept):
            # Windows refuses to replace read-only files, or tidy up links to them.
            if not os.access(path, os.W_OK):
                raise CleanupError(f"{path.name} is read-only")
    if kind == "symlink":
        os.symlink(kept, temporary)
    else:
        os.link(kept, temporary)
    _swap_in(temporary, file)


def make_separate_copy(file: Path, temporary: Path) -> None:
    """Undo a link: replace it with an ordinary file that has the same content."""
    info = file.stat()
    try:
        with open(file, "rb") as reader, open(temporary, "xb") as writer:
            shutil.copyfileobj(reader, writer)
            writer.flush()
            os.fsync(writer.fileno())
        if sha256_file(temporary) != sha256_file(file):
            raise OSError("the copy did not match the original")
        os.utime(temporary, ns=(info.st_atime_ns, info.st_mtime_ns))
    except OSError:
        temporary.unlink(missing_ok=True)
        raise
    _swap_in(temporary, file)


def _swap_in(temporary: Path, file: Path) -> None:
    """Replace a file in one step, so there is never a moment without it."""
    try:
        os.replace(temporary, file)
    except OSError:
        temporary.unlink()
        raise


def move_file(source: Path, target: Path, sha256: str) -> None:
    """Move a file without ever overwriting the target."""
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        if sys.platform == "win32":
            os.rename(source, target)  # On Windows this fails if target exists.
        else:
            # rename() would overwrite here, but link() refuses to.
            os.link(source, target)
            os.unlink(source)
    except OSError as error:
        if error.errno not in NEEDS_COPY:
            raise
        _copy_then_delete(source, target, sha256)


def _copy_then_delete(source: Path, target: Path, sha256: str) -> None:
    """Move between drives. The source is deleted last, after checking the copy."""
    info = source.stat()
    # "x" creates a new file and fails if one is already there.
    with open(source, "rb") as reader, open(target, "xb") as writer:
        try:
            shutil.copyfileobj(reader, writer)
            writer.flush()
            os.fsync(writer.fileno())  # Make sure it is really on the disk.
        except OSError:
            writer.close()
            target.unlink()
            raise

    try:
        if sha256_file(target) != sha256:
            raise OSError("the copy did not match the original")
        os.utime(target, ns=(info.st_atime_ns, info.st_mtime_ns))
        source.unlink()
    except OSError:
        target.unlink()
        raise
