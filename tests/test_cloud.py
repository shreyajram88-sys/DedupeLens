"""Running on a host such as Google Cloud Run, where files also use up memory."""

import pytest
from fastapi.testclient import TestClient

from dedupelens import cli
from dedupelens.api import isolated
from dedupelens.api.limits import Sizes
from dedupelens.api.online import WORKERS, create_online_app

MB = 1024 * 1024
ADDRESS = "https://files.example.com"


@pytest.fixture
def client(data_dir):
    app = create_online_app(
        data_dir / "v", ["files.example.com"], sizes=Sizes.for_memory(2048)
    )
    with TestClient(app, base_url=ADDRESS, headers={"X-DedupeLens": "1"}) as client:
        client.get("/")
        yield client


@pytest.mark.parametrize("memory", [1024, 2048, 4096])
def test_everything_at_its_limit_still_fits(memory):
    sizes = Sizes.for_memory(memory)

    # While an upload is being saved, there are two copies of it.
    worst = 2 * sizes.total + WORKERS * sizes.task

    assert worst <= 0.8 * memory * MB  # The rest is for the server itself.
    assert sizes.upload <= sizes.visitor <= sizes.total


def test_upload_limit_is_below_what_cloud_run_accepts():
    assert Sizes.for_memory(2048).upload < 32 * MB


def test_too_little_memory_is_refused():
    with pytest.raises(ValueError, match="1024"):
        Sizes.for_memory(512)


def test_page_is_told_the_upload_limit(client):
    assert client.get("/api/about").json()["upload_mb"] == 30


def test_an_upload_over_the_limit_is_refused_before_it_is_read(client):
    refused = client.post("/api/uploads", headers={"content-length": str(31 * MB)})

    assert refused.status_code == 413
    assert "30 MB" in refused.json()["detail"]


def test_other_requests_must_be_small(client):
    refused = client.post("/api/scans/1/similar", content=b" " * (100 * 1024))

    assert refused.status_code == 413


def test_the_reader_gets_the_smaller_memory_limit(client, monkeypatch):
    seen = []
    real = isolated.subprocess.Popen.communicate

    def spy(process, data=None, timeout=None):
        if data:
            seen.append(isolated.json.loads(data)["memory"])
        return real(process, data, timeout)

    monkeypatch.setattr(isolated.subprocess.Popen, "communicate", spy)
    job = client.post("/api/samples").json()
    while client.get(f"/api/jobs/{job['id']}").json()["status"] == "running":
        pass

    assert seen == [Sizes.for_memory(2048).task]


# --- Settings that the host provides -------------------------------------------


@pytest.fixture
def started(data_dir, monkeypatch):
    """Record how the server would be started."""
    calls = {}
    monkeypatch.setattr("uvicorn.run", lambda app, **options: calls.update(options))
    for name in ("ISSUER", "CLIENT_ID", "CLIENT_SECRET"):
        monkeypatch.setenv(f"DEDUPELENS_SIGN_IN_{name}", "https://sign-in.example")
    return calls


def test_host_can_choose_the_port_and_address(started, monkeypatch, capsys):
    monkeypatch.setenv("PORT", "8080")
    monkeypatch.setenv("DEDUPELENS_DOMAIN", " files.example.com ")

    assert cli.main(["online", "--host", "0.0.0.0", "--memory", "2048"]) == 0

    assert started["port"] == 8080
    assert "https://files.example.com" in capsys.readouterr().out


def test_an_address_copied_from_the_browser_works(started, monkeypatch, capsys):
    monkeypatch.setenv("DEDUPELENS_DOMAIN", "https://files.example.com/")

    assert cli.main(["online"]) == 0
    assert "starting at https://files.example.com\n" in capsys.readouterr().out


def test_public_host_still_needs_sign_in(data_dir, monkeypatch, capsys):
    monkeypatch.setenv("DEDUPELENS_DOMAIN", "files.example.com")

    assert cli.main(["online"]) == 1
    assert "sign-in" in capsys.readouterr().err
