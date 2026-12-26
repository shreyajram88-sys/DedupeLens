"""One visitor, or one bad file, must not spoil the online version for the others."""

import sys
import time

import pytest
from fastapi.testclient import TestClient

from dedupelens.api import isolated, limits
from dedupelens.api.limits import Limiter, address_of
from dedupelens.api.online import create_online_app
from dedupelens.resolver import CleanupError

ADDRESS = "https://files.example.com"
HEADERS = {"X-DedupeLens": "1"}


@pytest.fixture
def new_client(data_dir):
    app = create_online_app(data_dir / "visitors", ["files.example.com"])
    with TestClient(app):

        def make():
            client = TestClient(app, base_url=ADDRESS, headers=HEADERS)
            client.get("/")
            return client

        yield make


def wait(client, response):
    assert response.status_code == 202, response.text
    for _ in range(1500):
        job = client.get(f"/api/jobs/{response.json()['id']}").json()
        if job["status"] != "running":
            return job
        time.sleep(0.02)
    raise AssertionError("The job did not finish")


def send(client, text=b"hello"):
    return client.post("/api/uploads", files=[("files", ("a.txt", text))])


# --- Files that take too long, or crash the reader -----------------------------


def test_a_stuck_file_is_stopped_and_others_carry_on(new_client, monkeypatch):
    unlucky, other = new_client(), new_client()

    with monkeypatch.context() as patch:
        patch.setattr(isolated, "TIME_LIMIT", 0.01)  # Shorter than Python's own start.
        job = wait(unlucky, send(unlucky))

    assert job["status"] == "failed"
    assert "too long" in job["error"]
    assert not isolated.running
    assert wait(other, send(other))["status"] == "done"
    assert wait(unlucky, send(unlucky))["status"] == "done"


def test_a_crash_while_reading_is_reported(new_client, monkeypatch):
    client = new_client()
    crash = [sys.executable, "-c", "import os; os._exit(3)"]
    with monkeypatch.context() as patch:
        patch.setattr(isolated, "COMMAND", crash)
        job = wait(client, send(client))

    assert job["status"] == "failed"
    assert "could not be read" in job["error"]
    assert client.get("/api/scans").status_code == 200


@pytest.mark.skipif(sys.platform == "win32", reason="memory limits need Linux")
def test_a_file_cannot_use_all_the_memory(data_dir, monkeypatch):
    monkeypatch.setattr(isolated, "MEMORY_LIMIT", 8 * 1024 * 1024)

    with pytest.raises(CleanupError):
        isolated.run("samples", data_dir, folder=str(data_dir / "uploads" / "samples-x"))


def test_the_reader_is_not_given_the_sign_in_secret(monkeypatch):
    """It handles strangers' files, so it should know as little as possible."""
    monkeypatch.setenv("DEDUPELENS_SIGN_IN_CLIENT_SECRET", "hush")

    assert "hush" not in isolated.environment().values()


def test_clear_messages_pass_through(data_dir):
    with pytest.raises(CleanupError, match="There is no scan 99"):
        isolated.run("compare", data_dir, scan_id=99, passwords=["pass"])


def test_passwords_still_work_and_never_show_in_the_process_list(data_dir):
    from pathlib import Path

    folder = data_dir / "uploads" / "x"
    folder.mkdir(parents=True)
    for name in ("locked.docx", "word.docx"):
        (folder / name).write_bytes((Path(__file__).parent / "data" / name).read_bytes())
    scan_id = isolated.run("scan", data_dir, folder=str(folder))["scan_id"]

    assert isolated.run("compare", data_dir, scan_id=scan_id)["locked"] == 1
    result = isolated.run("compare", data_dir, scan_id=scan_id, passwords=["tide"])

    assert result["locked"] == 0
    assert result["total"] == 1
    assert "tide" not in " ".join(isolated.COMMAND)


# --- Too many requests ---------------------------------------------------------


def test_limit_counts_each_address_and_starts_again():
    now = [0.0]
    limiter = Limiter(clock=lambda: now[0])

    assert [limiter.wait_time("x", "alice", 2, 60) for _ in range(2)] == [0, 0]
    assert 0 < limiter.wait_time("x", "alice", 2, 60) <= 60
    assert limiter.wait_time("x", "bob", 2, 60) == 0
    assert limiter.wait_time("y", "alice", 2, 60) == 0
    now[0] = 61
    assert limiter.wait_time("x", "alice", 2, 60) == 0


def test_limiter_does_not_grow_forever(monkeypatch):
    monkeypatch.setattr(limits, "MAX_REMEMBERED", 100)
    limiter = Limiter()

    for number in range(1000):
        limiter.wait_time("x", str(number), 2, 60)

    assert len(limiter) <= 100


def scope(client="10.0.0.1", *forwarded):
    headers = [(b"x-forwarded-for", value.encode()) for value in forwarded]
    return {"type": "http", "client": (client, 1234), "headers": headers}


def test_forwarded_address_is_ignored_without_a_proxy():
    assert address_of(scope("1.2.3.4", "9.9.9.9"), proxies=0) == "1.2.3.4"


def test_only_the_part_written_by_our_proxy_is_believed():
    """Anyone can send this header, but the proxy adds the true address at the end."""
    assert address_of(scope("10.0.0.1", "6.6.6.6, 1.2.3.4"), proxies=1) == "1.2.3.4"
    assert address_of(scope("10.0.0.1", "6.6.6.6", "1.2.3.4"), proxies=1) == "1.2.3.4"
    assert address_of(scope("10.0.0.1", "6.6.6.6, 1.2.3.4, 5.5.5.5"), proxies=2) == "1.2.3.4"


@pytest.mark.parametrize("value", ["", "nonsense", "1.2.3.4, <script>"])
def test_a_broken_forwarded_address_falls_back(value):
    assert address_of(scope("10.0.0.1", value), proxies=1) == "10.0.0.1"


def test_one_home_with_many_ipv6_addresses_counts_once():
    first = address_of(scope("2001:db8:1:2::1"), proxies=0)

    assert first == address_of(scope("2001:db8:1:2:ffff::9"), proxies=0)
    assert first != address_of(scope("2001:db8:1:3::1"), proxies=0)


def test_too_many_requests_are_refused_politely(new_client, monkeypatch):
    client = new_client()
    monkeypatch.setattr(limits, "REQUESTS", (3, 60))
    codes = [client.get("/api/about").status_code for _ in range(5)]
    refused = client.get("/api/about")

    assert codes[-1] == 429
    assert int(refused.headers["retry-after"]) > 0
    assert "try again" in refused.json()["detail"]


def test_deleting_files_does_not_allow_endless_uploads(new_client, monkeypatch):
    monkeypatch.setattr(limits, "CHECKS", (2, 3600))
    client, other = new_client(), new_client()
    for _ in range(2):
        wait(client, send(client))
        client.delete("/api/my-files")

    assert send(client).status_code == 429
    assert wait(other, send(other))["status"] == "done"


def test_starting_sign_in_is_limited(data_dir, monkeypatch):
    from fake_sign_in import CLIENT_ID, CLIENT_SECRET, FakeSignIn

    from dedupelens.api.sign_in import Settings, SignIn

    monkeypatch.setattr(limits, "SIGN_INS", (2, 600))
    service = FakeSignIn()
    signing = SignIn(Settings(service.issuer, CLIENT_ID, CLIENT_SECRET), ADDRESS)
    app = create_online_app(data_dir / "v", ["files.example.com"], signing)
    with TestClient(app, base_url=ADDRESS, follow_redirects=False) as client:
        codes = [client.get("/sign-in").status_code for _ in range(3)]
    service.close()

    assert codes == [303, 303, 429]
