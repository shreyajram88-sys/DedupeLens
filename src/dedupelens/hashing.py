"""Create a SHA-256 fingerprint of a file without loading it all into memory."""

import hashlib
from pathlib import Path

CHUNK_SIZE = 64 * 1024  # 64 KB


def sha256_file(path: Path) -> str:
    """Return the SHA-256 hash of a file's content as 64 hex characters."""
    digest = hashlib.sha256()
    # "rb" reads raw bytes, so this works for PDFs and images as well as text.
    with open(path, "rb") as file:
        # read() returns b"" at the end of the file, which stops the loop.
        while chunk := file.read(CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()
