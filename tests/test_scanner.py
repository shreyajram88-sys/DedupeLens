import os
import sys

import pytest

from dedupelens import scanner


def names(group):
    return [file.path.name for file in group.files]


def test_finds_renamed_duplicates_in_different_folders(tmp_path):
    (tmp_path / "nested").mkdir()
    (tmp_path / "report.txt").write_bytes(b"same content")
    (tmp_path / "nested" / "final.txt").write_bytes(b"same content")
    (tmp_path / "other.txt").write_bytes(b"unrelated")

    result = scanner.scan_folder(tmp_path)

    assert len(result.files) == 3
    assert len(result.duplicate_groups) == 1
    assert sorted(names(result.duplicate_groups[0])) == ["final.txt", "report.txt"]


def test_same_size_files_with_one_changed_byte_are_not_duplicates(tmp_path):
    (tmp_path / "a.txt").write_bytes(b"version 1")
    (tmp_path / "b.txt").write_bytes(b"version 2")

    assert scanner.scan_folder(tmp_path).duplicate_groups == []


def test_reclaimable_space_keeps_one_copy_per_group(tmp_path):
    for name in ("a", "b", "c"):
        (tmp_path / name).write_bytes(b"x" * 10)
    for name in ("d", "e"):
        (tmp_path / name).write_bytes(b"y" * 7)

    result = scanner.scan_folder(tmp_path)

    assert result.total_bytes == 44
    assert result.duplicate_count == 3
    assert result.reclaimable_bytes == 27  # (2 x 10) + (1 x 7)


def test_empty_files_are_reported_separately(tmp_path):
    (tmp_path / "one.txt").touch()
    (tmp_path / "two.txt").touch()

    result = scanner.scan_folder(tmp_path)

    assert result.duplicate_groups == []
    assert [file.path.name for file in result.empty_files] == ["one.txt", "two.txt"]


def test_only_files_that_share_a_size_are_hashed(tmp_path, monkeypatch):
    (tmp_path / "a").write_bytes(b"12")
    (tmp_path / "b").write_bytes(b"34")
    (tmp_path / "unique_size").write_bytes(b"12345")
    hashed = []
    real_hash = scanner.sha256_file

    def recording_hash(path):
        hashed.append(path.name)
        return real_hash(path)

    monkeypatch.setattr(scanner, "sha256_file", recording_hash)
    scanner.scan_folder(tmp_path)

    assert sorted(hashed) == ["a", "b"]


def test_unreadable_file_is_reported_and_scan_continues(tmp_path, monkeypatch):
    for name in ("a", "b", "locked"):
        (tmp_path / name).write_bytes(b"same")
    real_hash = scanner.sha256_file

    def hash_with_locked_file(path):
        if path.name == "locked":
            raise PermissionError(13, "Permission denied", str(path))
        return real_hash(path)

    monkeypatch.setattr(scanner, "sha256_file", hash_with_locked_file)
    result = scanner.scan_folder(tmp_path)

    assert [error.path.name for error in result.errors] == ["locked"]
    assert names(result.duplicate_groups[0]) == ["a", "b"]


def test_unreadable_folder_is_reported_and_scan_continues(tmp_path, monkeypatch):
    (tmp_path / "private").mkdir()
    (tmp_path / "public.txt").write_bytes(b"hello")
    real_scandir = os.scandir

    def scandir_with_private_folder(path):
        if os.path.basename(path) == "private":
            raise PermissionError(13, "Permission denied", str(path))
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", scandir_with_private_folder)
    result = scanner.scan_folder(tmp_path)

    assert [error.path.name for error in result.errors] == ["private"]
    assert [file.path.name for file in result.files] == ["public.txt"]


def test_hard_links_do_not_count_as_wasted_space(tmp_path):
    (tmp_path / "original").write_bytes(b"shared")
    os.link(tmp_path / "original", tmp_path / "hard_link")

    result = scanner.scan_folder(tmp_path)

    assert result.duplicate_groups == []
    assert result.reclaimable_bytes == 0
    assert result.total_bytes == 6


def test_symbolic_links_are_not_scanned(tmp_path):
    (tmp_path / "original").write_bytes(b"content")
    try:
        (tmp_path / "link").symlink_to(tmp_path / "original")
    except OSError:
        pytest.skip("Windows needs Developer Mode or admin rights for symlinks")

    result = scanner.scan_folder(tmp_path)

    assert [file.path.name for file in result.files] == ["original"]


@pytest.mark.skipif(sys.platform != "win32", reason="junctions are Windows-only")
def test_windows_junction_cannot_lead_outside_the_scan_folder(tmp_path):
    import _winapi

    root = tmp_path / "root"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (outside / "secret.txt").write_bytes(b"secret")
    _winapi.CreateJunction(str(outside), str(root / "junction"))

    assert scanner.scan_folder(root).files == []


@pytest.mark.parametrize("name", ["missing", "file.txt"])
def test_rejects_a_path_that_is_not_a_folder(tmp_path, name):
    (tmp_path / "file.txt").write_bytes(b"x")

    with pytest.raises(NotADirectoryError):
        scanner.scan_folder(tmp_path / name)
