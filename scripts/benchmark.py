"""Measure scan speed, accuracy and memory on generated files.

Files are read straight after being written, so the operating system may still
have them in memory. A first scan of an old folder will usually be slower.
"""

import argparse
import random
import statistics
import tempfile
import time
import tracemalloc
from pathlib import Path

from dedupelens.hashing import sha256_file
from dedupelens.scanner import scan_folder

MB = 1024 * 1024
RUNS = 3


def create_files(folder: Path, count: int) -> int:
    """Create files where 30% are copies. Returns the number of copies."""
    rng = random.Random(42)
    copies = count * 3 // 10
    originals = count - copies
    for number in range(originals):
        subfolder = folder / f"{number % 100:02}"
        subfolder.mkdir(exist_ok=True)
        content = rng.randbytes(rng.randint(1_000, 200_000))
        (subfolder / f"file_{number}.bin").write_bytes(content)
        if number < copies:
            (subfolder / f"copy_{number}.bin").write_bytes(content)
    return copies


def median_seconds(task) -> float:
    times = []
    for _ in range(RUNS):
        started = time.perf_counter()
        task()
        times.append(time.perf_counter() - started)
    return statistics.median(times)


def benchmark_folder(folder: Path, count: int) -> None:
    planted = create_files(folder, count)
    scan_folder(folder)  # Warm up, so both methods start from the same state.

    def hash_every_file() -> None:
        for path in folder.rglob("*"):
            if path.is_file():
                sha256_file(path)

    result = scan_folder(folder)
    scan_time = median_seconds(lambda: scan_folder(folder))
    naive_time = median_seconds(hash_every_file)

    hashed = sum(len(group.files) for group in result.duplicate_groups)
    print(f"Files:                {len(result.files):,} ({result.total_bytes / MB:,.0f} MB)")
    print(f"Copies planted/found: {planted:,} / {result.duplicate_count:,}")
    print(f"Files in groups:      {hashed:,}")
    print(f"DedupeLens scan:      {scan_time:.2f} s")
    print(f"Hashing every file:   {naive_time:.2f} s")


def benchmark_memory(folder: Path, size_mb: int) -> None:
    path = folder / "large.bin"
    block = random.Random(42).randbytes(MB)
    with path.open("wb") as file:
        for _ in range(size_mb):
            file.write(block)

    seconds = median_seconds(lambda: sha256_file(path))
    tracemalloc.start()
    sha256_file(path)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    print(f"One {size_mb:,} MB file:     {seconds:.2f} s ({size_mb / seconds:,.0f} MB/s)")
    print(f"Peak Python memory:   {peak / 1024:.0f} KB")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--files", type=int, default=10_000)
    parser.add_argument("--large-mb", type=int, default=1_024)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as temporary:
        benchmark_folder(Path(temporary), args.files)
    with tempfile.TemporaryDirectory() as temporary:
        benchmark_memory(Path(temporary), args.large_mb)


if __name__ == "__main__":
    main()
