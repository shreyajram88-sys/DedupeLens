import tracemalloc

from dedupelens.hashing import sha256_file


def test_matches_the_published_sha256_value_for_abc(tmp_path):
    path = tmp_path / "abc.txt"
    path.write_bytes(b"abc")

    # Published test value, so we are not checking hashlib against itself.
    assert sha256_file(path) == (
        "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    )


def test_every_chunk_of_a_large_file_affects_the_hash(tmp_path):
    original = tmp_path / "original.bin"
    changed = tmp_path / "changed.bin"
    original.write_bytes(b"a" * 300_000)
    changed.write_bytes(b"a" * 299_999 + b"b")

    assert sha256_file(original) != sha256_file(changed)


def test_large_file_is_not_loaded_into_memory(tmp_path):
    path = tmp_path / "large.bin"
    with path.open("wb") as file:
        file.truncate(20 * 1024 * 1024)

    tracemalloc.start()
    try:
        sha256_file(path)
        _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert peak_bytes < 1024 * 1024
