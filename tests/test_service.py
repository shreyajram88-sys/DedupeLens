import errno
import os
import shutil
import sys

import pytest

from dedupelens import resolver
from dedupelens.resolver import CleanupError
from dedupelens.service import Service

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only")


@pytest.fixture
def service(data_dir):
    with Service(data_dir) as opened:
        yield opened


@pytest.fixture
def root(tmp_path):
    """A folder where original.txt is older than its duplicate, copy.txt."""
    folder = tmp_path / "root"
    folder.mkdir()
    write(folder / "original.txt", b"same content", modified=1_000)
    write(folder / "copy.txt", b"same content", modified=2_000)
    return folder


def write(path, content, modified):
    path.write_bytes(content)
    os.utime(path, (modified, modified))


def plan_for(service, root):
    scan_id, _ = service.scan(root)
    return service.preview(scan_id)


def quarantine_copy(service, root):
    [outcome] = service.clean_up(plan_for(service, root))
    assert outcome.status == "quarantined"
    return outcome


# --- History -----------------------------------------------------------------


def test_scan_history_survives_a_restart(data_dir, root):
    with Service(data_dir) as first:
        scan_id, _ = first.scan(root)

    with Service(data_dir) as second:
        [saved] = second.history()

    assert saved.id == scan_id
    assert saved.root_path == str(root)
    assert saved.status == "complete"
    assert saved.files_scanned == 2
    assert saved.duplicate_count == 1
    assert saved.total_bytes == 24
    assert saved.reclaimable_bytes == 12


def test_unknown_scan_is_rejected(service):
    with pytest.raises(CleanupError):
        service.preview(999)


# --- Preview -----------------------------------------------------------------


def test_preview_keeps_the_oldest_copy_and_changes_nothing(service, root):
    plan = plan_for(service, root)

    [item] = plan.items
    assert item.kept_path == root / "original.txt"
    assert item.path == root / "copy.txt"
    assert plan.total_bytes == 12
    assert sorted(path.name for path in root.iterdir()) == ["copy.txt", "original.txt"]


def test_preview_keeps_the_shortest_path_when_dates_match(service, tmp_path):
    write(tmp_path / "a report (1).txt", b"x", modified=1_000)
    write(tmp_path / "report.txt", b"x", modified=1_000)

    [item] = plan_for(service, tmp_path).items

    assert item.kept_path.name == "report.txt"


# --- Quarantine and restore --------------------------------------------------


def test_quarantined_file_can_be_restored_unchanged(service, root):
    outcome = quarantine_copy(service, root)
    assert not (root / "copy.txt").exists()
    assert (root / "original.txt").read_bytes() == b"same content"

    restored = service.restore(outcome.action_id)

    assert restored == root / "copy.txt"
    assert restored.read_bytes() == b"same content"
    assert restored.stat().st_mtime == 2_000
    assert service.quarantined() == []


def test_file_edited_after_the_scan_is_skipped(service, root):
    plan = plan_for(service, root)
    (root / "copy.txt").write_bytes(b"new content!")

    [outcome] = service.clean_up(plan)

    assert outcome.status == "skipped"
    assert (root / "copy.txt").read_bytes() == b"new content!"


@pytest.mark.parametrize("change", ["edited", "deleted"])
def test_duplicate_stays_if_the_kept_copy_is_no_longer_good(service, root, change):
    plan = plan_for(service, root)
    if change == "edited":
        (root / "original.txt").write_bytes(b"new content!")
    else:
        (root / "original.txt").unlink()

    [outcome] = service.clean_up(plan)

    assert outcome.status == "skipped"
    assert (root / "copy.txt").read_bytes() == b"same content"


def test_two_scans_with_different_kept_copies_cannot_remove_both(service, root):
    first_plan = plan_for(service, root)
    os.utime(root / "copy.txt", (500, 500))
    second_plan = plan_for(service, root)
    assert first_plan.items[0].kept_path != second_plan.items[0].kept_path

    service.clean_up(first_plan)
    service.clean_up(second_plan)

    assert len(list(root.iterdir())) == 1


def test_restore_never_overwrites_a_newer_file(service, root):
    outcome = quarantine_copy(service, root)
    (root / "copy.txt").write_bytes(b"newer file")

    with pytest.raises(CleanupError):
        service.restore(outcome.action_id)

    assert (root / "copy.txt").read_bytes() == b"newer file"
    assert len(service.quarantined()) == 1


def test_restore_recreates_a_deleted_folder(service, tmp_path):
    write(tmp_path / "a.txt", b"same", modified=1_000)
    (tmp_path / "nested").mkdir()
    write(tmp_path / "nested" / "b.txt", b"same", modified=2_000)
    outcome = quarantine_copy(service, tmp_path)
    (tmp_path / "nested").rmdir()

    service.restore(outcome.action_id)

    assert (tmp_path / "nested" / "b.txt").read_bytes() == b"same"


def test_damaged_quarantine_file_is_not_restored(service, data_dir, root):
    outcome = quarantine_copy(service, root)
    [stored] = [p for p in (data_dir / "quarantine").rglob("*") if p.is_file()]
    stored.write_bytes(b"damaged")

    with pytest.raises(CleanupError):
        service.restore(outcome.action_id)

    assert not (root / "copy.txt").exists()


@windows_only
def test_file_open_in_another_program_is_left_alone(service, root):
    write(root / "copy2.txt", b"same content", modified=3_000)
    plan = plan_for(service, root)

    with open(root / "copy.txt", "rb"):
        outcomes = service.clean_up(plan)

    assert {o.path.name: o.status for o in outcomes} == {
        "copy.txt": "failed",
        "copy2.txt": "quarantined",
    }
    assert (root / "copy.txt").exists()


@windows_only
def test_folder_swapped_for_a_link_after_the_scan_is_skipped(service, tmp_path):
    import _winapi

    root, outside = tmp_path / "root", tmp_path / "outside"
    (root / "nested").mkdir(parents=True)
    outside.mkdir()
    write(root / "a.txt", b"same", modified=1_000)
    write(root / "nested" / "b.txt", b"same", modified=2_000)
    write(outside / "b.txt", b"same", modified=2_000)
    plan = plan_for(service, root)
    shutil.rmtree(root / "nested")
    _winapi.CreateJunction(str(outside), str(root / "nested"))

    [outcome] = service.clean_up(plan)

    assert outcome.status == "skipped"
    assert (outside / "b.txt").exists()


# --- Different drives --------------------------------------------------------


@pytest.fixture
def different_drives(monkeypatch):
    def cannot_cross_drives(source, target):
        raise OSError(errno.EXDEV, "Different drive")

    monkeypatch.setattr(os, "rename", cannot_cross_drives)
    monkeypatch.setattr(os, "link", cannot_cross_drives)


def test_round_trip_works_between_different_drives(service, root, different_drives):
    outcome = quarantine_copy(service, root)
    assert not (root / "copy.txt").exists()

    service.restore(outcome.action_id)

    assert (root / "copy.txt").read_bytes() == b"same content"
    assert (root / "copy.txt").stat().st_mtime == 2_000


def test_bad_copy_between_drives_keeps_the_source(
    service, root, different_drives, monkeypatch
):
    plan = plan_for(service, root)

    def damaged_copy(source, target, length=0):
        target.write(b"damaged")

    monkeypatch.setattr(shutil, "copyfileobj", damaged_copy)
    [outcome] = service.clean_up(plan)

    assert outcome.status == "failed"
    assert (root / "copy.txt").read_bytes() == b"same content"
    assert service.quarantined() == []


# --- Crashes -----------------------------------------------------------------


class PowerCut(BaseException):
    """Stands in for the program being killed."""


def crash_during_move(monkeypatch, moved_first):
    real_move = resolver.move_file

    def move_then_crash(*args):
        if moved_first:
            real_move(*args)
        raise PowerCut

    monkeypatch.setattr(resolver, "move_file", move_then_crash)


def test_crash_just_after_quarantine_move_is_recoverable(data_dir, root):
    with pytest.MonkeyPatch.context() as patch, Service(data_dir) as service:
        plan = plan_for(service, root)
        crash_during_move(patch, moved_first=True)
        with pytest.raises(PowerCut):
            service.clean_up(plan)

    with Service(data_dir) as reopened:
        [action] = reopened.quarantined()
        reopened.restore(action.id)

    assert (root / "copy.txt").read_bytes() == b"same content"


def test_crash_just_before_quarantine_move_can_be_retried(data_dir, root):
    with pytest.MonkeyPatch.context() as patch, Service(data_dir) as service:
        plan = plan_for(service, root)
        crash_during_move(patch, moved_first=False)
        with pytest.raises(PowerCut):
            service.clean_up(plan)

    with Service(data_dir) as reopened:
        assert reopened.quarantined() == []
        [outcome] = reopened.clean_up(reopened.preview(plan.scan_id))

    assert outcome.status == "quarantined"


def test_crash_just_after_restore_move_is_recoverable(data_dir, root):
    with pytest.MonkeyPatch.context() as patch, Service(data_dir) as service:
        outcome = quarantine_copy(service, root)
        crash_during_move(patch, moved_first=True)
        with pytest.raises(PowerCut):
            service.restore(outcome.action_id)

    with Service(data_dir) as reopened:
        assert reopened.restore(outcome.action_id) == root / "copy.txt"
        assert reopened.quarantined() == []

    assert (root / "copy.txt").read_bytes() == b"same content"


# --- Scan boundaries ---------------------------------------------------------


def test_quarantine_is_ignored_when_it_is_inside_the_scanned_folder(tmp_path):
    write(tmp_path / "original.txt", b"same", modified=1_000)
    write(tmp_path / "copy.txt", b"same", modified=2_000)

    with Service(tmp_path / "app_data") as service:
        quarantine_copy(service, tmp_path)
        _, result = service.scan(tmp_path)

    assert [file.path.name for file in result.files] == ["original.txt"]


def test_app_data_folder_cannot_be_scanned(service, data_dir):
    with pytest.raises(CleanupError):
        service.scan(data_dir / "quarantine")


@windows_only
def test_file_name_that_is_not_valid_text_is_reported(service, tmp_path):
    (tmp_path / "bad\ud800.txt").write_bytes(b"x")
    (tmp_path / "good.txt").write_bytes(b"y")

    _, result = service.scan(tmp_path)

    assert len(result.errors) == 1
    assert [file.path.name for file in result.files] == ["good.txt"]
    assert service.history()[0].status == "incomplete"


# --- Near-duplicates ---------------------------------------------------------


@pytest.fixture
def similar_root(tmp_path):
    folder = tmp_path / "similar"
    folder.mkdir()
    text = b"The northern office opened in March and hired twelve engineers this year."
    write(folder / "a.txt", text, modified=1_000)
    write(folder / "a_copy.txt", text, modified=2_000)
    write(folder / "b.txt", text.replace(b"twelve", b"ten"), modified=3_000)
    table = b"id,name,city\n1,John Doe,London\n2,Jon Doe,London\n"
    write(folder / "people.csv", table, modified=1_000)
    return folder


def test_exact_copies_are_not_repeated_as_near_duplicates(service, similar_root):
    scan_id, _ = service.scan(similar_root)

    result = service.find_similar(scan_id, document_threshold=0.5)

    documents = [pair for pair in result.pairs if pair.kind == "document"]
    assert [(p.left, p.right) for p in documents] == [
        (str(similar_root / "a.txt"), str(similar_root / "b.txt"))
    ]


def test_running_again_replaces_the_saved_pairs(service, similar_root):
    scan_id, _ = service.scan(similar_root)
    service.find_similar(scan_id, document_threshold=0.5)
    assert service.history()[0].similar_count == 2

    service.find_similar(scan_id, document_threshold=1.0, row_threshold=1.0)

    assert service.history()[0].similar_count == 0


def test_row_contents_are_not_copied_into_the_database(service, data_dir, similar_root):
    scan_id, _ = service.scan(similar_root)
    service.find_similar(scan_id)

    assert b"Jon Doe" not in (data_dir / "dedupelens.db").read_bytes()


def test_near_duplicates_are_never_offered_for_cleanup(service, tmp_path):
    write(tmp_path / "a.txt", b"alpha beta gamma delta", modified=1_000)
    write(tmp_path / "b.txt", b"alpha beta gamma  delta", modified=2_000)
    scan_id, _ = service.scan(tmp_path)
    assert len(service.find_similar(scan_id).pairs) == 1

    assert service.preview(scan_id).items == []


def test_near_duplicate_search_rejects_an_unknown_scan(service):
    with pytest.raises(CleanupError):
        service.find_similar(999)
