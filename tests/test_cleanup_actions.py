"""Tests for deleting, linking, undoing and choosing which copy to keep."""

import errno
import os
import shutil
import stat
import sys
from pathlib import Path

import pytest

from dedupelens import resolver
from dedupelens.resolver import CleanupError
from dedupelens.service import Service

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only")
CONTENT = b"same content"


@pytest.fixture
def service(data_dir):
    with Service(data_dir) as opened:
        yield opened


@pytest.fixture
def root(tmp_path):
    """original.txt is the oldest of three copies, so it is kept by default."""
    folder = tmp_path / "root"
    folder.mkdir()
    for name, modified in (("original.txt", 1_000), ("b.txt", 2_000), ("c.txt", 3_000)):
        (folder / name).write_bytes(CONTENT)
        os.utime(folder / name, (modified, modified))
    return folder


def plan_for(service, root, action, **options):
    scan_id, _ = service.scan(root)
    return service.preview(scan_id, action, **options)


def names(root):
    return sorted(path.name for path in root.iterdir())


def ids_by_name(service, scan_id):
    return {
        file.path.name: file.id
        for group in service.duplicate_groups(scan_id)
        for file in group
    }


# --- Choosing what to keep ---------------------------------------------------


def test_user_can_choose_which_copy_to_keep(service, root):
    scan_id, _ = service.scan(root)
    ids = ids_by_name(service, scan_id)

    plan = service.preview(scan_id, remove={ids["original.txt"], ids["b.txt"]})
    service.clean_up(plan)

    assert {item.kept_path.name for item in plan.items} == {"c.txt"}
    assert names(root) == ["c.txt"]


def test_selecting_every_copy_is_refused(service, root):
    scan_id, _ = service.scan(root)

    with pytest.raises(CleanupError):
        service.preview(scan_id, remove=set(ids_by_name(service, scan_id).values()))


def test_file_ids_from_another_scan_are_refused(service, root):
    first, _ = service.scan(root)
    second, _ = service.scan(root)

    with pytest.raises(CleanupError):
        service.preview(second, remove={ids_by_name(service, first)["b.txt"]})


def test_unknown_action_is_refused(service, root):
    with pytest.raises(CleanupError):
        plan_for(service, root, "shred")


# --- Permanent delete --------------------------------------------------------


def test_delete_removes_duplicates_and_keeps_one(service, root):
    outcomes = service.clean_up(plan_for(service, root, "delete"))

    assert [outcome.status for outcome in outcomes] == ["deleted", "deleted"]
    assert names(root) == ["original.txt"]
    assert service.freed_bytes() == 24
    assert service.undoable() == []


def test_delete_skips_files_when_the_kept_copy_has_changed(service, root):
    plan = plan_for(service, root, "delete")
    (root / "original.txt").write_bytes(b"new content!")

    outcomes = service.clean_up(plan)

    assert {outcome.status for outcome in outcomes} == {"skipped"}
    assert names(root) == ["b.txt", "c.txt", "original.txt"]


def test_quarantine_alone_does_not_count_as_freed_space(service, root):
    service.clean_up(plan_for(service, root, "quarantine"))

    assert service.freed_bytes() == 0


# --- Emptying the quarantine -------------------------------------------------


def test_emptying_quarantine_deletes_files_for_good(service, data_dir, root):
    service.clean_up(plan_for(service, root, "quarantine"))

    outcomes = service.empty_quarantine()

    assert [outcome.status for outcome in outcomes] == ["purged", "purged"]
    assert list((data_dir / "quarantine").iterdir()) == []
    assert service.freed_bytes() == 24
    with pytest.raises(CleanupError):
        service.restore(outcomes[0].action_id)


@pytest.mark.parametrize("change", ["edited", "deleted"])
def test_emptying_quarantine_never_deletes_the_last_good_copy(service, root, change):
    service.clean_up(plan_for(service, root, "quarantine"))
    if change == "edited":
        (root / "original.txt").write_bytes(b"new content!")
    else:
        (root / "original.txt").unlink()

    outcomes = service.empty_quarantine()

    assert {outcome.status for outcome in outcomes} == {"skipped"}
    assert service.restore(outcomes[0].action_id).read_bytes() == CONTENT


# --- Links -------------------------------------------------------------------


def test_hard_link_keeps_every_name_but_stores_the_data_once(service, root):
    outcomes = service.clean_up(plan_for(service, root, "hardlink"))

    assert [outcome.status for outcome in outcomes] == ["linked", "linked"]
    assert names(root) == ["b.txt", "c.txt", "original.txt"]
    assert os.path.samefile(root / "original.txt", root / "b.txt")
    assert (root / "b.txt").read_bytes() == CONTENT
    assert service.freed_bytes() == 24


def test_undoing_a_hard_link_makes_a_separate_file_again(service, root):
    [first, _] = service.clean_up(plan_for(service, root, "hardlink"))

    restored = service.restore(first.action_id)
    restored.write_bytes(b"edited on its own")

    assert (root / "original.txt").read_bytes() == CONTENT
    assert names(root) == ["b.txt", "c.txt", "original.txt"]
    assert service.freed_bytes() == 12


def test_undoing_a_link_that_was_since_replaced_is_refused(service, root):
    [first, _] = service.clean_up(plan_for(service, root, "hardlink"))
    (root / "b.txt").unlink()
    (root / "b.txt").write_bytes(b"a completely new file")

    with pytest.raises(CleanupError):
        service.restore(first.action_id)

    assert (root / "b.txt").read_bytes() == b"a completely new file"


def test_symbolic_link_round_trip(service, root):
    outcomes = service.clean_up(plan_for(service, root, "symlink"))
    if outcomes[0].status == "failed":
        assert names(root) == ["b.txt", "c.txt", "original.txt"]
        assert not (root / "b.txt").is_symlink()
        pytest.skip("Windows needs Developer Mode or admin rights for symlinks")

    assert (root / "b.txt").is_symlink()
    service.restore(outcomes[0].action_id)
    assert not (root / "b.txt").is_symlink()
    assert (root / "b.txt").read_bytes() == CONTENT


def test_failed_link_leaves_the_duplicate_untouched(service, root, monkeypatch):
    plan = plan_for(service, root, "hardlink")

    def cannot_link(source, target):
        raise OSError(18, "Different drive")

    monkeypatch.setattr(os, "link", cannot_link)
    outcomes = service.clean_up(plan)

    assert {outcome.status for outcome in outcomes} == {"failed"}
    assert names(root) == ["b.txt", "c.txt", "original.txt"]
    assert not os.path.samefile(root / "original.txt", root / "b.txt")


@windows_only
@pytest.mark.parametrize("name", ["original.txt", "b.txt"])
def test_read_only_files_are_not_linked_and_leave_nothing_behind(service, root, name):
    plan = plan_for(service, root, "hardlink")
    os.chmod(root / name, stat.S_IREAD)

    outcomes = service.clean_up(plan)

    assert outcomes[0].status == "skipped"
    assert names(root) == ["b.txt", "c.txt", "original.txt"]
    os.chmod(root / name, stat.S_IWRITE)


# --- Crashes -----------------------------------------------------------------


class PowerCut(BaseException):
    """Stands in for the program being killed."""


def crash_after(monkeypatch, function_name):
    real = getattr(resolver, function_name)

    def run_then_crash(*args):
        real(*args)
        raise PowerCut

    monkeypatch.setattr(resolver, function_name, run_then_crash)


@pytest.mark.parametrize(
    ("action", "function", "status"),
    [("delete", "delete_file", "deleted"), ("hardlink", "replace_with_link", "linked")],
)
def test_crash_after_the_change_is_recorded_on_restart(
    data_dir, root, action, function, status
):
    with pytest.MonkeyPatch.context() as patch, Service(data_dir) as service:
        plan = plan_for(service, root, action)
        crash_after(patch, function)
        with pytest.raises(PowerCut):
            service.clean_up(plan)

    with Service(data_dir) as reopened:
        assert reopened.freed_bytes() == 12
        again = reopened.preview(plan.scan_id, action)
        assert [item.path.name for item in again.items] == ["c.txt"]


def test_crash_halfway_through_linking_is_tidied_up(data_dir, root):
    def crash(source, target):
        raise PowerCut

    with pytest.MonkeyPatch.context() as patch, Service(data_dir) as service:
        plan = plan_for(service, root, "hardlink")
        patch.setattr(os, "replace", crash)
        with pytest.raises(PowerCut):
            service.clean_up(plan)
    assert len(names(root)) == 4  # The unfinished link is still there.

    with Service(data_dir) as reopened:
        assert reopened.freed_bytes() == 0

    assert names(root) == ["b.txt", "c.txt", "original.txt"]


def test_web_requests_do_not_interfere_with_a_cleanup_in_progress(data_dir, root):
    """Only startup may treat a pending action as a crash."""
    seen = []
    real_delete = resolver.delete_file

    def look_while_deleting(path):
        with Service(data_dir, recover=False) as other:
            seen.append(len(other.history()))
        real_delete(path)

    with pytest.MonkeyPatch.context() as patch, Service(data_dir) as service:
        plan = plan_for(service, root, "delete")
        patch.setattr(resolver, "delete_file", look_while_deleting)
        statuses = [outcome.status for outcome in service.clean_up(plan)]

    assert seen == [1, 1]
    assert statuses == ["deleted", "deleted"]


# --- Uploads -----------------------------------------------------------------


def test_uploaded_files_can_be_scanned_but_other_app_data_cannot(service):
    folder = service.uploads_dir / "one"
    folder.mkdir(parents=True)
    (folder / "a.txt").write_bytes(b"x")

    _, result = service.scan(folder)

    assert len(result.files) == 1
    with pytest.raises(CleanupError):
        service.scan(service.quarantine_dir)


def test_uploads_are_only_copies_so_there_is_nothing_to_clean_up(service):
    folder = service.uploads_dir / "one"
    folder.mkdir(parents=True)
    for name in ("a.txt", "b.txt"):
        (folder / name).write_bytes(b"x")
    scan_id, _ = service.scan(folder)

    with pytest.raises(CleanupError):
        service.preview(scan_id)


def test_undo_can_be_retried_after_a_crash(data_dir, root):
    with pytest.MonkeyPatch.context() as patch, Service(data_dir) as service:
        [first, _] = service.clean_up(plan_for(service, root, "hardlink"))
        crash_after(patch, "make_separate_copy")
        with pytest.raises(PowerCut):
            service.restore(first.action_id)

    with Service(data_dir) as reopened:
        reopened.restore(first.action_id)
        assert [action.id for action in reopened.undoable()] != [first.action_id]
        assert not os.path.samefile(root / "original.txt", root / "b.txt")


def test_an_uploaded_copy_does_not_count_as_another_copy(service, root):
    """Uploads are wiped at the next start, so they must not justify a delete."""
    service.clean_up(plan_for(service, root, "quarantine"))
    upload = service.uploads_dir / "one"
    upload.mkdir(parents=True)
    for name in ("a.txt", "b.txt"):
        (upload / name).write_bytes(CONTENT)
    service.scan(upload)
    (root / "original.txt").unlink()

    outcomes = service.empty_quarantine()

    assert {outcome.status for outcome in outcomes} == {"skipped"}


def test_only_the_listed_quarantined_files_are_deleted(service, root):
    [first, second] = service.clean_up(plan_for(service, root, "quarantine"))

    service.empty_quarantine({first.action_id})

    assert [action.id for action in service.quarantined()] == [second.action_id]


# --- When the disk or another program gets in the way ------------------------


def full_disk(source, target, length=0):
    target.write(b"half")
    raise OSError(errno.ENOSPC, "No space left on device")


def test_undoing_a_hard_link_works_after_the_kept_file_is_deleted(service, root):
    [first, _] = service.clean_up(plan_for(service, root, "hardlink"))
    (root / "original.txt").unlink()

    service.restore(first.action_id)

    assert (root / "b.txt").read_bytes() == CONTENT
    assert first.action_id not in [action.id for action in service.undoable()]


def test_full_disk_while_undoing_a_link_changes_nothing(service, root, monkeypatch):
    [first, _] = service.clean_up(plan_for(service, root, "hardlink"))
    monkeypatch.setattr(shutil, "copyfileobj", full_disk)

    with pytest.raises(CleanupError, match="No space left"):
        service.restore(first.action_id)

    assert names(root) == ["b.txt", "c.txt", "original.txt"]
    assert os.path.samefile(root / "original.txt", root / "b.txt")


def test_full_disk_while_moving_between_drives_changes_nothing(
    service, data_dir, root, monkeypatch
):
    plan = plan_for(service, root, "quarantine")

    def other_drive(source, target):
        raise OSError(errno.EXDEV, "Different drive")

    monkeypatch.setattr(os, "rename", other_drive)
    monkeypatch.setattr(os, "link", other_drive)
    monkeypatch.setattr(shutil, "copyfileobj", full_disk)
    outcomes = service.clean_up(plan)

    assert {outcome.message for outcome in outcomes} == {"No space left on device"}
    assert names(root) == ["b.txt", "c.txt", "original.txt"]
    assert list((data_dir / "quarantine").iterdir()) == []


def test_failed_swap_leaves_no_temporary_file(service, root, monkeypatch):
    plan = plan_for(service, root, "hardlink")

    def file_in_use(source, target):
        raise PermissionError(errno.EACCES, "File is in use")

    monkeypatch.setattr(os, "replace", file_in_use)
    outcomes = service.clean_up(plan)

    assert {outcome.status for outcome in outcomes} == {"failed"}
    assert names(root) == ["b.txt", "c.txt", "original.txt"]


def test_quarantined_file_that_cannot_be_deleted_stays_listed(service, root, monkeypatch):
    service.clean_up(plan_for(service, root, "quarantine"))

    def file_in_use(path, missing_ok=False):
        raise PermissionError(errno.EACCES, "File is in use")

    monkeypatch.setattr(Path, "unlink", file_in_use)
    outcomes = service.empty_quarantine()

    assert {outcome.status for outcome in outcomes} == {"failed"}
    assert len(service.quarantined()) == 2


def test_restore_refuses_when_the_quarantined_copy_is_missing(service, data_dir, root):
    [first, _] = service.clean_up(plan_for(service, root, "quarantine"))
    for path in (data_dir / "quarantine").iterdir():
        path.unlink()

    with pytest.raises(CleanupError, match="missing"):
        service.restore(first.action_id)
