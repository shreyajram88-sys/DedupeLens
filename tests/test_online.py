"""The online version: many visitors, each with a private space."""

import threading
import time

import pytest
from fastapi.testclient import TestClient

from dedupelens.api import online
from dedupelens.api.limits import Sizes
from dedupelens.api.online import COOKIE, Visitors, create_online_app

ADDRESS = "https://files.example.com"
HEADERS = {"X-DedupeLens": "1"}
SECRET = "the secret plan for the harbour wall and the old lighthouse"


@pytest.fixture
def sizes():
    return Sizes()


@pytest.fixture
def app(data_dir, sizes):
    return create_online_app(data_dir / "visitors", ["files.example.com"], sizes=sizes)


@pytest.fixture
def alice(app):
    with TestClient(app, base_url=ADDRESS, headers=HEADERS) as client:
        client.get("/")
        yield client


@pytest.fixture
def bob(app, alice):  # After alice, because her client starts the app.
    client = TestClient(app, base_url=ADDRESS, headers=HEADERS)
    client.get("/")
    return client


def finish(client, response):
    assert response.status_code == 202, response.text
    for _ in range(1000):
        job = client.get(f"/api/jobs/{response.json()['id']}").json()
        if job["status"] != "running":
            assert job["status"] == "done", job
            return job["result"]
        time.sleep(0.01)
    raise AssertionError("The job did not finish")


def send(client, *names, content=SECRET):
    return client.post(
        "/api/uploads", files=[("files", (name, content.encode())) for name in names]
    )


def upload(client, *names, content=SECRET):
    return finish(client, send(client, *names, content=content))["scan_id"]


# --- Visitors cannot reach each other ------------------------------------------


def test_each_visitor_sees_only_their_own_history(alice, bob):
    scan_id = upload(alice, "plan.txt", "copy of plan.txt")

    assert alice.get(f"/api/scans/{scan_id}").json()["duplicate_count"] == 1
    assert bob.get("/api/scans").json()["scans"] == []


@pytest.mark.parametrize("page", ["", "/duplicates", "/similar", "/photos/0/left"])
def test_another_visitors_scan_does_not_exist(alice, bob, page):
    scan_id = upload(alice, "plan.txt", "copy of plan.txt")

    assert bob.get(f"/api/scans/{scan_id}{page}").status_code == 404


def test_another_visitors_job_does_not_exist(alice, bob):
    job = send(alice, "plan.txt").json()

    assert bob.get(f"/api/jobs/{job['id']}").status_code == 404
    assert alice.get(f"/api/jobs/{job['id']}").status_code == 200


def test_the_same_scan_number_is_a_different_scan_for_each_visitor(alice, bob):
    first = upload(alice, "alice.txt", "alice2.txt")
    second = upload(bob, "bob.txt", "bob2.txt", content="something else")

    assert first == second
    assert "alice" in alice.get(f"/api/scans/{first}/duplicates").text
    assert "alice" not in bob.get(f"/api/scans/{second}/duplicates").text


def test_visitors_uploading_at_once_stay_apart(app, alice):
    clients = [TestClient(app, base_url=ADDRESS, headers=HEADERS) for _ in range(6)]
    seen = {}

    def visit(number, client):
        client.get("/")
        scan_id = upload(client, f"a{number}.txt", f"b{number}.txt", content=f"file {number}")
        groups = client.get(f"/api/scans/{scan_id}/duplicates").json()["groups"]
        seen[number] = {file["name"] for group in groups for file in group["files"]}

    threads = [threading.Thread(target=visit, args=pair) for pair in enumerate(clients)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert seen == {n: {f"a{n}.txt", f"b{n}.txt"} for n in range(6)}


# --- Knowing who is who --------------------------------------------------------


def test_cookie_is_hidden_from_scripts_and_only_sent_securely(app, alice):
    cookie = TestClient(app, base_url=ADDRESS).get("/").headers["set-cookie"].lower()

    assert cookie.startswith("__host-")
    for part in ("httponly", "secure", "samesite=lax", "path=/"):
        assert part in cookie


def test_opening_the_page_again_keeps_the_same_space(alice):
    scan_id = upload(alice, "plan.txt")
    alice.get("/")

    assert alice.get(f"/api/scans/{scan_id}").status_code == 200


@pytest.mark.parametrize("value", [None, "", "short", "../../etc", "x" * 5000])
def test_requests_without_a_proper_cookie_are_refused(app, alice, value):
    client = TestClient(app, base_url=ADDRESS, headers=HEADERS)
    if value is not None:
        client.cookies.set(COOKIE, value)

    assert client.get("/api/scans").status_code == 401


def test_other_websites_and_host_names_are_refused(app, alice):
    assert alice.post("/api/samples", headers={"X-DedupeLens": ""}).status_code == 403
    assert alice.delete("/api/my-files", headers={"X-DedupeLens": ""}).status_code == 403
    assert TestClient(app, base_url="https://evil.example").get("/").status_code == 400


# --- Nothing on the server itself is reachable ---------------------------------


def test_server_folders_cannot_be_listed_or_scanned(alice, data_dir):
    assert alice.get("/api/folders").json()["folders"] == []
    for folder in (str(data_dir), "/", "C:\\"):
        assert alice.get("/api/folders", params={"path": folder}).status_code == 403
        assert alice.post("/api/scans", json={"folder": folder}).status_code == 403


def test_answers_never_show_where_files_are_kept(alice, data_dir):
    broken = [("files", ("broken.pdf", b"no")), ("files", ("broken.docx", b"nope"))]
    scan_id = finish(alice, alice.post("/api/uploads", files=broken))["scan_id"]
    result = finish(alice, alice.post(f"/api/scans/{scan_id}/similar", json={}))

    assert {item["path"] for item in result["skipped"]} == {"broken.pdf", "broken.docx"}
    for page in ("", "/duplicates", "/similar"):
        assert "visitors" not in alice.get(f"/api/scans/{scan_id}{page}").text


def test_nothing_can_be_cleaned_up_online(alice):
    scan_id = upload(alice, "plan.txt", "copy.txt")

    for action in ("quarantine", "delete", "hardlink", "symlink"):
        body = {"scan_id": scan_id, "action": action}
        assert alice.post("/api/cleanup/preview", json=body).status_code == 400
    assert alice.get("/api/actions").json()["items"] == []


def test_api_reference_page_is_off(alice):
    assert alice.get("/docs").status_code == 404
    assert alice.get("/openapi.json").status_code == 404


# --- Files are deleted ---------------------------------------------------------


def stored(data_dir):
    folder = data_dir / "visitors"
    return [path for path in folder.rglob("*") if path.is_file()]


def test_visitors_can_delete_everything_now(alice, bob, data_dir):
    upload(alice, "plan.txt")
    kept = upload(bob, "bob.txt")

    assert alice.delete("/api/my-files").json() == {"deleted": True}

    assert not [path for path in stored(data_dir) if path.name == "plan.txt"]
    assert alice.get("/api/scans").json()["scans"] == []
    assert bob.get(f"/api/scans/{kept}").status_code == 200


def test_files_are_deleted_an_hour_after_the_last_visit(tmp_path):
    now = [0.0]
    visitors = Visitors(tmp_path / "v", ["x"], clock=lambda: now[0])
    space = visitors.enter("a" * 43)
    (space.folder / "plan.txt").write_text(SECRET)
    visitors.leave(space)

    now[0] = online.KEEP_SECONDS - 1
    visitors.sweep()
    assert space.folder.exists()

    now[0] = online.KEEP_SECONDS + 1
    visitors.sweep()
    assert not space.folder.exists()
    assert visitors.enter("a" * 43).folder != space.folder


def test_files_in_use_are_not_deleted_until_the_work_ends(tmp_path):
    now, gate = [0.0], threading.Event()
    visitors = Visitors(tmp_path / "v", ["x"], clock=lambda: now[0])
    space = visitors.enter("a" * 43)
    visitors.leave(space)
    space.jobs.start(gate.wait)

    now[0] = online.KEEP_SECONDS * 2
    visitors.sweep()
    assert space.folder.exists()
    assert visitors.forget("a" * 43) is False  # Not yet, but as soon as possible.

    gate.set()
    visitors.close()
    assert not space.folder.exists()


def test_files_from_before_a_restart_are_deleted(data_dir):
    old = data_dir / "visitors" / "old"
    old.mkdir(parents=True)
    (old / "plan.txt").write_text(SECRET)

    with TestClient(create_online_app(data_dir / "visitors", ["x"])):
        assert not old.exists()


# --- One visitor cannot use everything up --------------------------------------


@pytest.mark.parametrize("sizes", [Sizes(visitor=2 * online.SMALLEST_CHARGE)])
def test_each_visitor_has_a_storage_limit(alice, bob):
    upload(alice, "one.txt")
    upload(alice, "two.txt")

    refused = send(alice, "three.txt")

    assert refused.status_code == 413
    assert "Delete" in refused.json()["detail"]
    upload(bob, "bob.txt")


@pytest.mark.parametrize("sizes", [Sizes(total=online.SMALLEST_CHARGE)])
def test_all_visitors_together_have_a_storage_limit(alice, bob):
    upload(alice, "one.txt")

    assert send(bob, "two.txt").status_code == 503


def test_a_visitor_runs_one_job_at_a_time(tmp_path):
    gate = threading.Event()
    visitors = Visitors(tmp_path / "v", ["x"])
    first, second = visitors.enter("a" * 43), visitors.enter("b" * 43)
    first.jobs.start(gate.wait)

    with pytest.raises(online.TooBusy):
        first.jobs.start(gate.wait)
    second.jobs.start(gate.wait)

    gate.set()
    visitors.close()


def test_people_who_only_look_make_room_for_others(tmp_path, monkeypatch):
    monkeypatch.setattr(online, "MAX_VISITORS", 2)
    visitors = Visitors(tmp_path / "v", ["x"])
    uploader, looker = visitors.enter("a" * 43), visitors.enter("b" * 43)
    visitors.charge(uploader, 10)
    visitors.leave(uploader)

    with pytest.raises(online.Full):  # The looker's request is still being answered.
        visitors.enter("c" * 43)
    visitors.leave(looker)
    visitors.enter("c" * 43)
    visitors.sweep()

    assert uploader.folder.exists()
    assert not looker.folder.exists()


def test_slow_features_are_off_online(alice, monkeypatch):
    monkeypatch.setattr("dedupelens.similarity.ocr.is_available", lambda: True)
    scan_id = upload(alice, "plan.txt")
    saved = alice.get(f"/api/scans/{scan_id}/similar").json()

    assert saved["scans_ready"] is False
    assert saved["meaning_ready"] is False
    for option in ("read_scans", "meaning"):
        response = alice.post(f"/api/scans/{scan_id}/similar", json={option: True})
        assert response.status_code == 400


def test_page_is_told_which_version_it_is(alice):
    assert alice.get("/api/about").json() == {
        "online": True, "sign_in": False, "person": None, "upload_mb": 100,
    }
