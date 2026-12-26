import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from dedupelens import scanner
from dedupelens.cli import main


def test_scan_reports_duplicates_and_changes_nothing(tmp_path, capsys):
    (tmp_path / "report.txt").write_bytes(b"x" * 2048)
    (tmp_path / "copy.txt").write_bytes(b"x" * 2048)

    exit_code = main(["scan", str(tmp_path)])

    output = capsys.readouterr().out
    assert exit_code == 0
    assert "report.txt" in output
    assert "copy.txt" in output
    assert "2.0 KB" in output
    assert sorted(path.name for path in tmp_path.iterdir()) == ["copy.txt", "report.txt"]


def test_missing_folder_gives_a_clear_error(tmp_path, capsys):
    exit_code = main(["scan", str(tmp_path / "missing")])

    assert exit_code == 2
    assert "missing" in capsys.readouterr().err


def test_incomplete_scan_has_a_nonzero_exit_code(tmp_path, monkeypatch, capsys):
    (tmp_path / "a").write_bytes(b"1")
    (tmp_path / "b").write_bytes(b"2")

    def locked(path):
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(scanner, "sha256_file", locked)

    assert main(["scan", str(tmp_path)]) == 1
    assert "Permission denied" in capsys.readouterr().err


def test_unicode_names_do_not_crash_a_legacy_windows_console(tmp_path):
    (tmp_path / "报告.txt").write_bytes(b"same")
    (tmp_path / "copy.txt").write_bytes(b"same")

    completed = subprocess.run(
        [sys.executable, "-m", "dedupelens.cli", "scan", str(tmp_path)],
        env={**os.environ, "PYTHONIOENCODING": "cp1252"},
        capture_output=True,
    )

    assert completed.returncode == 0, completed.stderr
    assert b"copy.txt" in completed.stdout


def make_duplicates(folder):
    for name, modified in (("report.txt", 1_000), ("copy.txt", 2_000)):
        (folder / name).write_bytes(b"same")
        os.utime(folder / name, (modified, modified))
    return main(["scan", str(folder)])


def answer(monkeypatch, text):
    monkeypatch.setattr("builtins.input", lambda prompt="": text)


def test_clean_is_only_a_preview_by_default(tmp_path, capsys):
    make_duplicates(tmp_path)
    capsys.readouterr()

    assert main(["clean", "1"]) == 0

    assert "copy.txt" in capsys.readouterr().out
    assert (tmp_path / "copy.txt").exists()


def test_quarantine_needs_the_user_to_type_yes(tmp_path, monkeypatch):
    make_duplicates(tmp_path)

    answer(monkeypatch, "no")
    main(["clean", "1", "--quarantine"])
    assert (tmp_path / "copy.txt").exists()

    answer(monkeypatch, "yes")
    assert main(["clean", "1", "--quarantine"]) == 0
    assert not (tmp_path / "copy.txt").exists()
    assert (tmp_path / "report.txt").exists()


def test_quarantine_list_and_restore(tmp_path, monkeypatch, capsys):
    make_duplicates(tmp_path)
    answer(monkeypatch, "yes")
    main(["clean", "1", "--quarantine"])
    capsys.readouterr()

    assert main(["quarantine"]) == 0
    assert "copy.txt" in capsys.readouterr().out
    assert main(["restore", "1"]) == 0
    assert (tmp_path / "copy.txt").read_bytes() == b"same"


def test_failed_restore_has_a_nonzero_exit_code(capsys):
    assert main(["restore", "42"]) == 1
    assert "42" in capsys.readouterr().err


def test_history_lists_saved_scans(tmp_path, capsys):
    make_duplicates(tmp_path)
    capsys.readouterr()

    assert main(["history"]) == 0

    assert str(tmp_path) in capsys.readouterr().out


def test_similar_shows_matching_rows(tmp_path, capsys):
    (tmp_path / "people.csv").write_text(
        "id,name,city\n1,John Doe,London\n2,Jon Doe,London\n", encoding="utf-8"
    )
    main(["scan", str(tmp_path)])
    capsys.readouterr()

    assert main(["similar", "1"]) == 0

    output = capsys.readouterr().out
    assert "John Doe" in output
    assert "Jon Doe" in output


def test_threshold_must_be_between_zero_and_one(capsys):
    with pytest.raises(SystemExit) as stopped:
        main(["similar", "1", "--row-threshold", "85"])

    assert stopped.value.code == 2
    assert "between 0 and 1" in capsys.readouterr().err


def test_a_long_list_of_matches_is_shortened_unless_asked(tmp_path, capsys):
    for name in ("old.csv", "new.csv"):
        rows = [f"person{n},p{n}@mail.com,{name}" for n in range(60)]
        (tmp_path / name).write_text(
            "\n".join(["name,email,source", *rows]), encoding="utf-8"
        )
    main(["scan", str(tmp_path)])
    capsys.readouterr()

    main(["similar", "1", "--row-threshold", "0.5"])
    short = capsys.readouterr().out
    main(["similar", "1", "--row-threshold", "0.5", "--all"])
    full = capsys.readouterr().out

    assert short.count("similar rows") == 50
    assert "--all" in short
    assert full.count("similar rows") >= 60


def test_web_only_listens_on_this_computer(tmp_path, monkeypatch):
    import uvicorn

    started = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **options: started.update(options))

    code = main(["web", "--no-browser", "--port", "0", "--allow", str(tmp_path)])

    assert code == 0
    assert (started["host"], started["port"]) == ("127.0.0.1", 0)


def test_web_refuses_a_missing_folder(tmp_path, capsys):
    code = main(["web", "--no-browser", "--allow", str(tmp_path / "missing")])

    assert code == 2
    assert "Not a folder" in capsys.readouterr().err


def test_web_warns_before_listening_beyond_this_computer(tmp_path, monkeypatch, capsys):
    import uvicorn

    started = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **options: started.update(options))

    main(["web", "--no-browser", "--port", "0", "--host", "0.0.0.0", "--allow", str(tmp_path)])

    assert started["host"] == "0.0.0.0"
    assert "Warning" in capsys.readouterr().err


def test_demo_uses_only_temporary_files(data_dir, monkeypatch):
    """Nothing the user owns is reachable, and nothing is left behind."""
    import uvicorn
    from fastapi.testclient import TestClient

    seen = {}

    def visit(app, **options):
        with TestClient(app, base_url="http://127.0.0.1") as client:
            [folder] = client.get("/api/folders").json()["folders"]
            seen["folder"] = Path(folder["path"])
            seen["files"] = sum(p.is_file() for p in seen["folder"].rglob("*"))
            headers = {"X-DedupeLens": "1"}
            home = client.post(
                "/api/scans", json={"folder": str(Path.home())}, headers=headers
            )
            seen["home"] = home.status_code

    monkeypatch.setattr(uvicorn, "run", visit)

    assert main(["web", "--demo", "--no-browser", "--port", "0"]) == 0
    assert (seen["files"], seen["home"]) == (23, 403)
    assert not seen["folder"].exists()
    assert list(data_dir.iterdir()) == []


def test_demo_cannot_be_combined_with_real_folders(tmp_path):
    with pytest.raises(SystemExit):
        main(["web", "--demo", "--allow", str(tmp_path)])


def test_web_explains_when_the_port_is_taken(tmp_path, monkeypatch, capsys):
    """Otherwise the browser would open whichever app is already there."""
    import uvicorn

    monkeypatch.setattr(uvicorn, "run", lambda *args, **options: pytest.fail("started"))
    with socket.create_server(("127.0.0.1", 0)) as other_app:
        port = str(other_app.getsockname()[1])
        code = main(["web", "--no-browser", "--port", port, "--allow", str(tmp_path)])

    assert code == 1
    assert "--port" in capsys.readouterr().err


def test_runs_as_a_python_module():
    """Windows Smart App Control can block the unsigned dedupelens.exe."""
    result = subprocess.run(
        [sys.executable, "-m", "dedupelens", "history"], capture_output=True, text=True
    )

    assert result.stdout == "No scans yet.\n"
