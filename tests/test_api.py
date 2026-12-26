import io
import os
import sys
import time
import tomllib
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from dedupelens.api.app import create_app
from dedupelens.service import Service

HEADERS = {"X-DedupeLens": "1"}


@pytest.fixture
def root(tmp_path):
    folder = tmp_path / "allowed"
    folder.mkdir()
    for name, modified in (("original.txt", 1_000), ("copy.txt", 2_000)):
        (folder / name).write_bytes(b"same content")
        os.utime(folder / name, (modified, modified))
    return folder


@pytest.fixture
def client(data_dir, root):
    app = create_app(data_dir, [root])
    with TestClient(app, base_url="http://127.0.0.1", headers=HEADERS) as opened:
        yield opened


def finish(client, response):
    """Wait for a background job and return it."""
    assert response.status_code == 202, response.text
    for _ in range(500):
        job = client.get(f"/api/jobs/{response.json()['id']}").json()
        if job["status"] != "running":
            return job
        time.sleep(0.01)
    raise AssertionError("The job did not finish")


def scan(client, folder):
    job = finish(client, client.post("/api/scans", json={"folder": str(folder)}))
    assert job["status"] == "done", job
    return job["result"]["scan_id"]


def preview(client, scan_id, action="quarantine", **extra):
    body = {"scan_id": scan_id, "action": action, **extra}
    return client.post("/api/cleanup/preview", json=body)


def confirm(client, plan, text=""):
    url = f"/api/cleanup/{plan['plan_id']}/confirm"
    return client.post(url, json={"confirmation": text})


# --- The normal flow ---------------------------------------------------------


def test_scan_clean_and_restore(client, root):
    scan_id = scan(client, root)

    summary = client.get(f"/api/scans/{scan_id}").json()
    assert summary["files_scanned"] == 2
    assert summary["duplicate_count"] == 1
    assert summary["reclaimable_bytes"] == 12
    assert summary["ratio"] == 2.0

    [group] = client.get(f"/api/scans/{scan_id}/duplicates").json()["groups"]
    assert [file["name"] for file in group["files"]] == ["original.txt", "copy.txt"]

    plan = preview(client, scan_id).json()
    assert (root / "copy.txt").exists()
    job = finish(client, confirm(client, plan))
    assert job["result"]["succeeded"] == 1
    assert not (root / "copy.txt").exists()

    after = client.get(f"/api/scans/{scan_id}").json()
    assert (after["duplicate_count"], after["ratio"]) == (0, 1.0)

    [item] = client.get("/api/actions").json()["items"]
    assert client.post(f"/api/actions/{item['id']}/restore").status_code == 200
    assert (root / "copy.txt").read_bytes() == b"same content"


def test_chosen_copy_is_kept(client, root):
    scan_id = scan(client, root)
    [group] = client.get(f"/api/scans/{scan_id}/duplicates").json()["groups"]
    original = next(f for f in group["files"] if f["name"] == "original.txt")

    plan = preview(client, scan_id, remove=[original["id"]]).json()
    finish(client, confirm(client, plan))

    assert [path.name for path in root.iterdir()] == ["copy.txt"]


def test_near_duplicates_are_returned_with_row_text_but_only_places_are_saved(client, root):
    (root / "people.csv").write_text(
        "name,city\nJohn Doe,Leeds\nJon Doe,Leeds\n", encoding="utf-8"
    )
    scan_id = scan(client, root)

    job = finish(client, client.post(f"/api/scans/{scan_id}/similar"))
    saved = client.get(f"/api/scans/{scan_id}/similar").json()

    [pair] = job["result"]["pairs"]
    assert pair["right"] == {"file": "people.csv", "row": 3, "text": "Jon Doe, Leeds"}
    assert saved["pairs"][0]["right"] == {"file": "people.csv", "row": 3, "text": ""}


def test_unreadable_items_are_listed(client, root, monkeypatch):
    from dedupelens import scanner

    def locked(path):
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(scanner, "sha256_file", locked)

    summary = client.get(f"/api/scans/{scan(client, root)}").json()

    assert summary["status"] == "incomplete"
    assert {error["message"] for error in summary["errors"]} == {"Permission denied"}


# --- Deleting needs a typed word ---------------------------------------------


@pytest.mark.parametrize("text", ["", "delete", "yes"])
def test_permanent_delete_needs_the_exact_word(client, root, text):
    plan = preview(client, scan(client, root), "delete").json()

    assert confirm(client, plan, text).status_code == 400
    assert (root / "copy.txt").exists()

    finish(client, confirm(client, plan, "DELETE"))
    assert not (root / "copy.txt").exists()


def test_emptying_quarantine_needs_the_exact_word(client, data_dir, root):
    finish(client, confirm(client, preview(client, scan(client, root)).json()))
    url = "/api/quarantine/empty"
    ids = [item["id"] for item in client.get("/api/actions").json()["items"]]

    refused = client.post(url, json={"confirmation": "", "action_ids": ids})
    assert refused.status_code == 400
    assert len(list((data_dir / "quarantine").iterdir())) == 1

    finish(client, client.post(url, json={"confirmation": "DELETE", "action_ids": ids}))
    assert list((data_dir / "quarantine").iterdir()) == []


def test_a_plan_can_only_be_used_once(client, root):
    plan = preview(client, scan(client, root)).json()
    finish(client, confirm(client, plan))

    assert confirm(client, plan).status_code == 404


def test_removing_every_copy_is_refused(client, root):
    scan_id = scan(client, root)
    [group] = client.get(f"/api/scans/{scan_id}/duplicates").json()["groups"]

    response = preview(client, scan_id, "delete", remove=[f["id"] for f in group["files"]])

    assert response.status_code == 400


# --- Requests from other websites --------------------------------------------


def test_changes_are_refused_without_our_header(client, root):
    """Another website can send a request here, but cannot add this header."""
    del client.headers["X-DedupeLens"]

    response = client.post("/api/scans", json={"folder": str(root)})

    assert response.status_code == 403
    assert client.get("/api/scans").json()["scans"] == []


def test_other_host_names_are_refused(client):
    """Stops an outside domain that has been pointed at this computer."""
    assert client.get("/api/scans", headers={"Host": "evil.example"}).status_code == 400


def test_pages_cannot_load_outside_scripts_or_be_framed(client):
    policy = client.get("/").headers["Content-Security-Policy"]

    assert "default-src 'self'" in policy
    assert "frame-ancestors 'none'" in policy


# --- Folders outside the allowed ones ----------------------------------------


def test_folders_outside_the_allowed_ones_are_refused(client, root, tmp_path):
    (tmp_path / "allowed_but_not_really").mkdir()
    outside = [
        str(tmp_path),
        str(root / ".." / ".."),
        str(tmp_path / "allowed_but_not_really"),
        "relative",
        r"\\server\share",
        "//server/share",
        "bad\0path",
        "",
    ]
    for folder in outside:
        scan_response = client.post("/api/scans", json={"folder": folder})
        list_response = client.get("/api/folders", params={"path": folder or "x"})
        assert scan_response.status_code == 403, folder
        assert list_response.status_code == 403, folder


@pytest.mark.skipif(sys.platform != "win32", reason="junctions are Windows-only")
def test_a_link_cannot_be_used_to_leave_the_allowed_folder(client, root, tmp_path):
    import _winapi

    (tmp_path / "secret").mkdir()
    _winapi.CreateJunction(str(tmp_path / "secret"), str(root / "shortcut"))

    response = client.post("/api/scans", json={"folder": str(root / "shortcut")})

    assert response.status_code == 403


def test_folders_can_be_browsed(client, root):
    (root / "inside").mkdir()

    top = client.get("/api/folders").json()
    opened = client.get("/api/folders", params={"path": str(root)}).json()

    assert [folder["path"] for folder in top["folders"]] == [str(root)]
    assert [folder["name"] for folder in opened["folders"]] == ["inside"]


def test_missing_folder_gives_a_clear_error(client, root):
    response = client.post("/api/scans", json={"folder": str(root / "missing")})

    assert response.status_code == 404


# --- Uploads -----------------------------------------------------------------


def upload(client, *files):
    return client.post("/api/uploads", files=[("files", file) for file in files])


def test_uploaded_duplicates_are_found(client):
    job = finish(client, upload(client, ("a.txt", b"same"), ("b.txt", b"same")))
    scan_id = job["result"]["scan_id"]

    summary = client.get(f"/api/scans/{scan_id}").json()

    assert (summary["duplicate_count"], summary["is_upload"]) == (1, True)
    assert preview(client, scan_id).status_code == 400


@pytest.mark.parametrize(
    "name", ["../../escape.txt", r"..\..\escape.txt", r"C:\escape.txt", "CON", "a:b", "..."]
)
def test_upload_names_cannot_choose_where_files_go(client, data_dir, tmp_path, name):
    job = finish(client, upload(client, (name, b"x"), (name, b"x")))

    summary = client.get(f"/api/scans/{job['result']['scan_id']}").json()
    stored = [p for p in (data_dir / "uploads").rglob("*") if p.is_file()]
    assert summary["duplicate_count"] == 1
    assert len(stored) == 2
    assert all(p.parent.parent == data_dir / "uploads" for p in stored)


def test_uploads_that_are_too_large_are_refused(client):
    response = client.post(
        "/api/uploads",
        content=b"x",
        headers={"Content-Length": str(10**12), "Content-Type": "multipart/form-data"},
    )

    assert response.status_code == 413


def test_old_uploads_are_removed_when_the_app_starts(data_dir, root):
    old = data_dir / "uploads" / "old"
    old.mkdir(parents=True)
    (old / "a.txt").write_bytes(b"x")

    with TestClient(create_app(data_dir, [root]), base_url="http://127.0.0.1"):
        assert not old.exists()


# --- Errors ------------------------------------------------------------------


@pytest.mark.parametrize(
    "url", ["/api/scans/99", "/api/scans/99/duplicates", "/api/scans/99/similar", "/api/jobs/x"]
)
def test_unknown_items_give_404(client, url):
    assert client.get(url).status_code == 404


def test_unexpected_errors_do_not_reveal_details(client, root, monkeypatch):
    def broken(*args):
        raise RuntimeError("private details")

    monkeypatch.setattr(Service, "scan", broken)

    job = finish(client, client.post("/api/scans", json={"folder": str(root)}))

    assert job["status"] == "failed"
    assert "private details" not in job["error"]


# --- Related documents -------------------------------------------------------


def test_related_documents_have_their_own_list(client, root, monkeypatch):
    from dedupelens.similarity import meaning

    class FakeModel:
        def __init__(self, folder):
            pass

        def embed(self, texts):
            return np.ones((len(texts), 1), dtype=np.float32)

    monkeypatch.setattr(meaning, "MeaningModel", FakeModel)
    (root / "other.txt").write_text("nothing shared", encoding="utf-8")
    scan_id = scan(client, root)
    url = f"/api/scans/{scan_id}/similar"

    job = finish(client, client.post(url, json={"meaning": True}))
    saved = client.get(url).json()

    for answer in (job["result"], saved):
        assert (answer["total"], answer["related_total"]) == (0, 1)
        assert answer["related"][0]["right"]["file"] == "other.txt"


def test_page_is_told_when_the_model_is_missing(client, root):
    scan_id = scan(client, root)
    url = f"/api/scans/{scan_id}/similar"

    job = finish(client, client.post(url, json={"meaning": True}))

    assert client.get(url).json()["meaning_ready"] is False
    assert job["status"] == "failed"
    assert "download-model" in job["error"]


# --- Similar photos ----------------------------------------------------------


@pytest.fixture
def photo_scan(client, root):
    for name, size in (("a.png", (640, 480)), ("b.jpg", (320, 240))):
        gradient = Image.linear_gradient("L").rotate(30).resize(size)
        gradient.convert("RGB").save(root / name)
    scan_id = scan(client, root)
    job = finish(client, client.post(f"/api/scans/{scan_id}/similar", json={}))
    assert job["status"] == "done", job
    return scan_id


def test_photos_have_their_own_list_with_details(client, photo_scan):
    saved = client.get(f"/api/scans/{photo_scan}/similar").json()

    assert (saved["total"], saved["photos_total"]) == (0, 1)
    left, right = saved["photos"][0]["left"], saved["photos"][0]["right"]
    assert (left["file"], right["file"]) == ("a.png", "b.jpg")
    assert left["text"].startswith("640 x 480, ")


def test_preview_picture_is_a_small_jpeg(client, photo_scan):
    answer = client.get(f"/api/scans/{photo_scan}/photos/0/left")

    assert answer.status_code == 200
    assert answer.headers["content-type"] == "image/jpeg"
    assert answer.content.startswith(b"\xff\xd8")
    # Stops other websites from showing the user's photos in their own pages.
    assert answer.headers["cross-origin-resource-policy"] == "same-origin"


@pytest.mark.parametrize("place", ["5/left", "-1/left", "0/up", "x/left"])
def test_unknown_preview_pictures_are_refused(client, photo_scan, place):
    url = f"/api/scans/{photo_scan}/photos/{place}"
    assert client.get(url).status_code in (404, 422)


def test_deleted_photo_gives_a_clear_answer(client, root, photo_scan):
    (root / "a.png").unlink()

    assert client.get(f"/api/scans/{photo_scan}/photos/0/left").status_code == 404
    saved = client.get(f"/api/scans/{photo_scan}/similar").json()
    assert saved["photos"][0]["left"]["text"] == ""


def test_photos_outside_the_allowed_folders_are_not_shown(data_dir, tmp_path, photo_scan):
    # The scan is remembered, but this time another folder is allowed.
    other = tmp_path / "other"
    other.mkdir()
    app = create_app(data_dir, [other])
    with TestClient(app, base_url="http://127.0.0.1", headers=HEADERS) as client:
        assert client.get(f"/api/scans/{photo_scan}/photos/0/left").status_code == 403
        saved = client.get(f"/api/scans/{photo_scan}/similar").json()
        assert saved["photos"][0]["left"]["text"] == ""


# --- Locked files and scans --------------------------------------------------


def test_locked_files_can_be_unlocked_from_the_page(client, root):
    data = Path(__file__).parent / "data"
    for name in ("locked.doc", "locked.docx"):
        (root / name).write_bytes((data / name).read_bytes())
    scan_id = scan(client, root)
    url = f"/api/scans/{scan_id}/similar"

    before = finish(client, client.post(url, json={}))["result"]
    job = finish(client, client.post(url, json={"passwords": ["tide"]}))

    assert (before["locked"], before["total"]) == (2, 0)
    assert (job["result"]["locked"], job["result"]["total"]) == (0, 1)
    assert "tide" not in str(job) and "tide" not in client.get(url).text


def test_too_many_passwords_are_refused(client, root):
    url = f"/api/scans/{scan(client, root)}/similar"
    assert client.post(url, json={"passwords": ["x"] * 21}).status_code == 422


# --- Sample files, and installing the dashboard as an app ----------------------


def test_sample_files_can_be_loaded_without_a_folder(client):
    job = finish(client, client.post("/api/samples"))
    summary = client.get(f"/api/scans/{job['result']['scan_id']}").json()

    assert summary["folder"] == "Sample files"
    assert summary["is_upload"] is True  # So there is nothing to clean up.
    assert summary["duplicate_count"] > 0


def test_dashboard_can_be_installed_as_an_app(client):
    response = client.get("/manifest.webmanifest")
    manifest = response.json()

    assert response.headers["content-type"].startswith("application/manifest+json")
    assert manifest["start_url"] == "/"
    assert manifest["display"] == "standalone"
    assert {"192x192", "512x512"} <= {icon["sizes"] for icon in manifest["icons"]}
    for icon in manifest["icons"]:
        with Image.open(io.BytesIO(client.get(icon["src"]).content)) as picture:
            assert "x".join(map(str, picture.size)) == icon["sizes"]


def test_service_worker_controls_the_whole_page(client):
    response = client.get("/sw.js")

    # A worker controls only the folder it is served from, so it must be at the top.
    assert response.status_code == 200
    assert "javascript" in response.headers["content-type"]


def test_page_shows_the_real_version(client):
    project = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))
    major, minor, _ = project["project"]["version"].split(".")

    assert f"v{major}.{minor}<" in client.get("/").text
