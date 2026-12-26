"""The app's operations. The command line and the web API both use this class."""

import os
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from . import resolver
from .database import Action, Database, ScanSummary, StoredFile, utc_now
from .hashing import sha256_file
from .resolver import CleanupError, NotFoundError
from .scanner import ScanError, ScanResult, scan_folder
from .similarity import SimilarPair

if TYPE_CHECKING:
    from .similarity.files import SimilarityResult


def default_data_dir() -> Path:
    """Where the database and quarantine live. DEDUPELENS_HOME overrides it."""
    return Path(os.environ.get("DEDUPELENS_HOME") or Path.home() / ".dedupelens")


def model_dir() -> Path:
    """The AI model is shared, so the demo can use it without downloading it again."""
    return default_data_dir() / "models" / "all-MiniLM-L6-v2"


# What to do with a duplicate, and the status it ends up with.
CLEANUP_ACTIONS = {
    "quarantine": "quarantined",
    "hardlink": "linked",
    "symlink": "linked",
    "delete": "deleted",
}


@dataclass(frozen=True)
class PlanItem:
    file: StoredFile
    kept: StoredFile

    @property
    def path(self) -> Path:
        return self.file.path

    @property
    def kept_path(self) -> Path:
        return self.kept.path


@dataclass(frozen=True)
class CleanupPlan:
    scan_id: int
    items: list[PlanItem]
    action: str = "quarantine"

    @property
    def total_bytes(self) -> int:
        return sum(item.file.size_bytes for item in self.items)


@dataclass(frozen=True)
class Outcome:
    action_id: int
    path: Path
    status: str
    message: str = ""


class Service:
    def __init__(self, data_dir: Path, recover: bool = True):
        self.data_dir = Path(data_dir).resolve()
        self.quarantine_dir = self.data_dir / "quarantine"
        self.uploads_dir = self.data_dir / "uploads"
        self.quarantine_dir.mkdir(parents=True, exist_ok=True)
        self._database = Database(self.data_dir / "dedupelens.db")
        # The web app opens a Service for each request. Only the first may recover,
        # or it could mistake a cleanup that is still running for a crashed one.
        if recover:
            self._recover_interrupted_actions()

    # These two methods let callers write "with Service(...) as service:",
    # which closes the database even if something goes wrong.
    def __enter__(self) -> "Service":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._database.close()

    def scan(self, root: str | Path) -> tuple[int, ScanResult]:
        """Scan a folder and save the result. Returns the scan's ID too."""
        folder = Path(root).resolve()
        if folder.is_relative_to(self.data_dir) and not self.is_upload(folder):
            raise CleanupError("DedupeLens cannot scan its own data folder")
        started_at = utc_now()
        result = scan_folder(root, exclude=self.data_dir)
        return self._database.save_scan(result, started_at), result

    def is_upload(self, folder: Path) -> bool:
        return folder.is_relative_to(self.uploads_dir)

    def history(self) -> list[ScanSummary]:
        return self._database.list_scans()

    def get_scan(self, scan_id: int) -> ScanSummary:
        scan = self._database.get_scan(scan_id)
        if scan is None:
            raise NotFoundError(f"There is no scan {scan_id}")
        return scan

    def scan_errors(self, scan_id: int) -> list[ScanError]:
        return self._database.scan_errors(scan_id)

    def saved_pairs(self, scan_id: int) -> list[SimilarPair]:
        return self._database.similar_pairs(scan_id)

    def meaning_ready(self) -> bool:
        from .similarity import meaning

        return meaning.is_ready(model_dir())

    def scans_ready(self) -> bool:
        from .similarity import ocr

        return ocr.is_available()

    def photo_path(self, scan_id: int, number: int, side: str) -> Path:
        """Return one photo of a saved pair. "number" counts from 0."""
        self.get_scan(scan_id)  # Raises an error if it does not exist.
        pairs = [p for p in self.saved_pairs(scan_id) if p.kind == "photo"]
        if not 0 <= number < len(pairs):
            raise NotFoundError("There is no such photo")
        return Path(pairs[number].left if side == "left" else pairs[number].right)

    def find_similar(
        self,
        scan_id: int,
        meaning: bool = False,
        passwords: Sequence[str] = (),
        read_scans: bool = False,
        **thresholds: float,
    ) -> "SimilarityResult":
        """Find near-duplicates in a scan's files and save the matching pairs.

        With "meaning", an optional AI model also lists documents on the same topic.
        The passwords open locked files. They are used once and never saved.
        """
        # scikit-learn is slow to load, so other commands should not wait for it.
        from .similarity.files import find_similar_files

        self.get_scan(scan_id)  # Raises an error if it does not exist.
        paths = self._database.paths_to_compare(scan_id)
        embed = None
        if meaning:
            from .similarity.meaning import MeaningModel

            embed = MeaningModel(model_dir()).embed
        result = find_similar_files(
            paths,
            **thresholds,
            embed=embed,
            passwords=passwords,
            read_scans=read_scans,
        )
        self._database.replace_similar_pairs(scan_id, result.pairs)
        return result

    def duplicate_groups(self, scan_id: int) -> list[list[StoredFile]]:
        """Return groups of exact copies, each with the suggested file to keep first."""
        self.get_scan(scan_id)  # Raises an error if it does not exist.
        groups: defaultdict[tuple[int, str], list[StoredFile]] = defaultdict(list)
        for file in self._database.duplicate_files(scan_id):
            groups[(file.size_bytes, file.sha256)].append(file)
        # The oldest copy is most likely the original. If dates match, prefer
        # the shorter path, because copies get names like "report (1).txt".
        ordered = [
            sorted(files, key=lambda f: (f.modified_ns, len(str(f.path)), str(f.path)))
            for files in groups.values()
            if len(files) > 1
        ]
        return sorted(ordered, key=lambda g: g[0].size_bytes * (len(g) - 1), reverse=True)

    def preview(
        self, scan_id: int, action: str = "quarantine", remove: set[int] | None = None
    ) -> CleanupPlan:
        """Decide what would happen. Changes nothing.

        "remove" holds the IDs of the files to clean up. Without it, every copy
        except the suggested one is included.
        """
        if action not in CLEANUP_ACTIONS:
            raise CleanupError(f"Unknown action: {action}")
        if self.is_upload(Path(self.get_scan(scan_id).root_path)):
            raise CleanupError("These are temporary copies. Scan the real folder instead.")
        groups = self.duplicate_groups(scan_id)
        if remove is None:
            remove = {file.id for group in groups for file in group[1:]}
        if remove - {file.id for group in groups for file in group}:
            raise CleanupError("Some selected files are no longer available. Scan again.")

        items = []
        for group in groups:
            staying = [file for file in group if file.id not in remove]
            if not staying:
                raise CleanupError(f"At least one copy of {group[0].path.name} must stay")
            items += [PlanItem(file, staying[0]) for file in group if file.id in remove]
        return CleanupPlan(scan_id, items, action)

    def clean_up(self, plan: CleanupPlan) -> list[Outcome]:
        """Carry out a plan. One problem file does not stop the others."""
        outcomes = []
        for item in plan.items:
            action = self._database.start_action(
                plan.scan_id, plan.action, item.file, item.kept, self.quarantine_dir
            )
            outcomes.append(
                self._finish(action, CLEANUP_ACTIONS[plan.action], self._apply)
            )
        return outcomes

    def _apply(self, action: Action) -> None:
        file, kept = action.original_path, action.kept_path
        resolver.check_still_duplicates(file, kept, action.sha256)
        if action.action == "quarantine":
            resolver.move_file(file, action.quarantine_path, action.sha256)
        elif action.action == "delete":
            resolver.delete_file(file)
        else:
            resolver.replace_with_link(file, kept, action.quarantine_path, action.action)

    def _finish(
        self, action: Action, success: str, change: Callable[[Action], None]
    ) -> Outcome:
        """Make one change to a file and record how it went."""
        status, message = success, ""
        try:
            change(action)
        except CleanupError as error:
            status, message = "skipped", str(error)
        except OSError as error:
            status, message = "failed", error.strerror or str(error)
        # A quarantined file that could not be deleted is still in quarantine.
        if status == success or action.status == "pending":
            self._database.finish_action(action.id, status, message)
        return Outcome(action.id, action.original_path, status, message)

    def quarantined(self) -> list[Action]:
        return self._database.actions_with_status("quarantined")

    def undoable(self) -> list[Action]:
        return self._database.actions_with_status("quarantined", "linked")

    def freed_bytes(self) -> int:
        return self._database.freed_bytes()

    def empty_quarantine(self, action_ids: set[int] | None = None) -> list[Outcome]:
        """Permanently delete quarantined files that still have a copy elsewhere.

        "action_ids" limits this to the files the user was shown and agreed to.
        """
        return [
            self._finish(action, "purged", self._purge)
            for action in self.quarantined()
            if action_ids is None or action.id in action_ids
        ]

    def _purge(self, action: Action) -> None:
        # The copy that was kept may have been edited or deleted since. Then the
        # quarantined file could be the last one, so it must not be deleted.
        # Uploads don't count, because they are wiped at the next start.
        places = [
            path
            for path in self._database.paths_with_content(action.sha256)
            if not path.resolve().is_relative_to(self.data_dir)
        ]
        if not any(_has_content(path, action.sha256) for path in places):
            raise CleanupError("This may be the last copy. Restore it instead.")
        action.quarantine_path.unlink(missing_ok=True)

    def restore(self, action_id: int) -> Path:
        """Undo a quarantine or a link."""
        action = self._database.get_action(action_id)
        if action is None or action.status not in ("quarantined", "linked"):
            raise CleanupError(f"Item {action_id} is not in quarantine")
        try:
            if action.status == "linked":
                self._undo_link(action)
            else:
                self._undo_quarantine(action)
        except OSError as error:
            reason = error.strerror or error
            raise CleanupError(
                f"Could not restore {action.original_path}: {reason}"
            ) from error
        self._database.finish_action(action.id, "restored")
        return action.original_path

    def _undo_quarantine(self, action: Action) -> None:
        original = action.original_path
        if not action.quarantine_path.exists():
            # A crash may have come after the move but before it was recorded.
            if not _has_content(original, action.sha256):
                raise CleanupError(f"The quarantined copy of {original} is missing")
            return
        if os.path.lexists(original):
            raise CleanupError(f"A file already exists at {original}")
        if original.parent.resolve() != original.parent:
            raise CleanupError(f"{original.parent} is now a link")
        if not _has_content(action.quarantine_path, action.sha256):
            raise CleanupError(f"The quarantined copy of {original} is damaged")
        resolver.move_file(action.quarantine_path, original, action.sha256)

    def _undo_link(self, action: Action) -> None:
        # Left behind if an earlier undo was interrupted.
        action.quarantine_path.unlink(missing_ok=True)
        # If the kept file is gone, a hard link is simply the only name left.
        linked = action.kept_path.exists() and os.path.samefile(
            action.original_path, action.kept_path
        )
        if not linked:
            if _has_content(action.original_path, action.sha256):
                return  # Already a separate file with the same content.
            raise CleanupError(f"{action.original_path} is no longer a link")
        resolver.make_separate_copy(action.original_path, action.quarantine_path)

    def _recover_interrupted_actions(self) -> None:
        """A 'pending' action means the app stopped partway. See what happened."""
        for action in self._database.actions_with_status("pending"):
            try:
                finished = self._was_finished(action)
            except OSError:
                continue  # Can't tell yet. Try again next time.
            if finished:
                self._database.finish_action(action.id, CLEANUP_ACTIONS[action.action])
            else:
                self._database.finish_action(action.id, "failed", "interrupted")

    def _was_finished(self, action: Action) -> bool:
        if action.action == "quarantine":
            return _has_content(action.quarantine_path, action.sha256)
        if action.action == "delete":
            return not os.path.lexists(action.original_path)
        # Only ever an unfinished link, so removing it cannot lose any data.
        action.quarantine_path.unlink(missing_ok=True)
        if not (action.original_path.exists() and action.kept_path.exists()):
            return False
        return os.path.samefile(action.original_path, action.kept_path)


def _has_content(path: Path, sha256: str) -> bool:
    return path.is_file() and sha256_file(path) == sha256
