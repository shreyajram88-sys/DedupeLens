"""Signing in to the online version, and ways someone might try to cheat it."""

import json
import time
from urllib.parse import parse_qs, urlsplit

import pytest
from fake_sign_in import CLIENT_ID, CLIENT_SECRET, FakeSignIn, new_key
from fastapi.testclient import TestClient

from dedupelens import cli
from dedupelens.api import online, sign_in
from dedupelens.api.online import COOKIE, create_online_app
from dedupelens.api.sign_in import Settings, SignIn, SignInError

ADDRESS = "https://files.example.com"
HEADERS = {"X-DedupeLens": "1"}


@pytest.fixture
def service():
    fake = FakeSignIn()
    yield fake
    fake.close()


@pytest.fixture
def app(data_dir, service):
    settings = Settings(service.issuer, CLIENT_ID, CLIENT_SECRET)
    return create_online_app(
        data_dir / "visitors", ["files.example.com"], SignIn(settings, ADDRESS)
    )


@pytest.fixture
def running(app):
    with TestClient(app, base_url=ADDRESS):
        yield app


@pytest.fixture
def new_client(running):
    return lambda: TestClient(
        running, base_url=ADDRESS, headers=HEADERS, follow_redirects=False
    )


def ask(client):
    """Click "Sign in" and return what the sign-in service is sent."""
    response = client.get("/sign-in")
    assert response.status_code == 303
    return {k: v[0] for k, v in parse_qs(urlsplit(response.headers["location"]).query).items()}


def sign_in_as(client, service, name="Alice Stone"):
    return client.get(service.approve(ask(client), name))


def test_nothing_works_before_signing_in(new_client):
    client = new_client()
    client.get("/")

    assert client.get("/api/about").json() == {
        "online": True, "sign_in": True, "person": None, "upload_mb": 100,
    }
    assert client.get("/api/scans").status_code == 401
    assert client.post("/api/samples").status_code == 401


def test_signing_in_opens_a_space(new_client, service):
    client = new_client()

    response = sign_in_as(client, service)

    assert response.status_code == 303
    assert response.headers["location"] == "/"
    assert client.get("/api/about").json()["person"] == {
        "name": "Alice Stone", "email": "alice@example.com",
    }
    assert client.get("/api/scans").status_code == 200


def test_one_person_has_one_space_on_every_device(new_client, service):
    phone, laptop, other = new_client(), new_client(), new_client()
    sign_in_as(phone, service)
    sign_in_as(laptop, service)
    sign_in_as(other, service, "Bob Reed")

    assert phone.post("/api/samples").status_code == 202

    for _ in range(500):
        if laptop.get("/api/scans").json()["scans"]:
            break
        time.sleep(0.01)
    assert len(laptop.get("/api/scans").json()["scans"]) == 1
    assert other.get("/api/scans").json()["scans"] == []


def test_people_are_told_apart_by_id_not_by_email(new_client, service):
    first, second = new_client(), new_client()
    sign_in_as(first, service)
    service.changes = {"email": "alice@example.com"}
    sign_in_as(second, service, "Bob Reed")
    first.post("/api/samples")
    time.sleep(0.5)

    assert second.get("/api/scans").json()["scans"] == []


# --- Cheating ------------------------------------------------------------------


def test_someone_elses_sign_in_link_does_not_work(new_client, service):
    """Otherwise you could be tricked into uploading to an attacker's account."""
    attacker, victim = new_client(), new_client()
    link = service.approve(ask(attacker), "Mallory")
    ask(victim)

    assert victim.get(link).headers["location"] == "/?sign-in=failed"
    assert victim.get("/api/scans").status_code == 401


def test_a_sign_in_link_works_only_once(new_client, service):
    client = new_client()
    link = service.approve(ask(client), "Alice Stone")
    client.get(link)
    client.cookies.delete(COOKIE)

    assert client.get(link).headers["location"] == "/?sign-in=failed"
    assert client.get("/api/scans").status_code == 401


@pytest.mark.parametrize(
    "changes",
    [
        {"aud": ["another-app"]},
        {"iss": "https://evil.example"},
        {"nonce": "from-another-sign-in"},
        {"nonce": None},
        {"exp": 1_000_000_000},
        {"exp": None},
        {"sub": None},
        {"sub": ""},
    ],
)
def test_a_token_meant_for_something_else_is_refused(new_client, service, changes):
    client = new_client()
    service.changes = changes

    assert sign_in_as(client, service).headers["location"] == "/?sign-in=failed"
    assert client.get("/api/scans").status_code == 401


def test_a_forged_token_is_refused(new_client, service):
    client = new_client()
    service.signing_key = new_key()

    assert sign_in_as(client, service).headers["location"] == "/?sign-in=failed"


def test_an_old_cookie_cannot_be_planted(new_client, service):
    """The cookie changes at sign-in, so one that an attacker knows is useless."""
    planted = "A" * 43
    client = new_client()
    client.cookies.set(COOKIE, planted, domain="files.example.com", path="/")
    sign_in_as(client, service)

    attacker = new_client()
    attacker.cookies.set(COOKIE, planted)
    assert attacker.get("/api/scans").status_code == 401


def test_slow_or_abandoned_sign_ins_expire(service):
    now = [0.0]
    settings = Settings(service.issuer, CLIENT_ID, CLIENT_SECRET)
    signing = SignIn(settings, ADDRESS, clock=lambda: now[0])
    address, state = signing.start()
    query = {k: v[0] for k, v in parse_qs(urlsplit(address).query).items()}
    link = service.approve(query, "Alice Stone")
    code = parse_qs(urlsplit(link).query)["code"][0]

    now[0] = sign_in.START_SECONDS + 1

    with pytest.raises(SignInError):
        signing.finish(code, state, state)


def test_cancelling_returns_to_the_page(new_client):
    client = new_client()
    state = ask(client)["state"]

    response = client.get(f"/sign-in/callback?error=access_denied&state={state}")

    assert response.headers["location"] == "/?sign-in=cancelled"


def test_a_broken_sign_in_service_gives_a_clear_answer(new_client, service, caplog):
    service.close()

    response = new_client().get("/sign-in")

    assert response.headers["location"] == "/?sign-in=failed"
    assert CLIENT_SECRET not in caplog.text


# --- Signing out ---------------------------------------------------------------


def test_signing_out_ends_this_visit_everywhere(new_client, service):
    client = new_client()
    sign_in_as(client, service)
    copied = client.cookies.get(COOKIE)

    address = client.post("/api/sign-out").json()["address"]

    assert address.startswith(f"{service.issuer}/logout?")
    thief = new_client()
    thief.cookies.set(COOKIE, copied)
    assert thief.get("/api/scans").status_code == 401


def test_other_websites_cannot_sign_you_out(new_client, service):
    client = new_client()
    sign_in_as(client, service)

    assert client.post("/api/sign-out", headers={"X-DedupeLens": ""}).status_code == 403


def test_sign_ins_expire_after_a_day(running, new_client, service, monkeypatch):
    client = new_client()
    sign_in_as(client, service)
    monkeypatch.setattr(online, "SESSION_SECONDS", -1)

    assert client.get("/api/scans").status_code == 401


# --- Settings ------------------------------------------------------------------


@pytest.mark.parametrize("issuer", ["http://example.com", "example.com", "ftp://x.com"])
def test_sign_in_service_must_use_https(issuer):
    with pytest.raises(SignInError, match="https"):
        Settings(issuer, "a", "b")


def test_secret_is_not_shown_by_accident():
    assert "hush" not in repr(Settings("https://x.example", "a", "hush"))


def test_setup_checks_and_saves_the_settings(data_dir, service, monkeypatch, capsys):
    answers = iter([service.issuer + "/", CLIENT_ID])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    monkeypatch.setattr(cli, "getpass", lambda _: CLIENT_SECRET)

    assert cli.main(["set-up-sign-in"]) == 0

    assert CLIENT_SECRET not in capsys.readouterr().out
    saved = json.loads((data_dir / "sign-in.json").read_text(encoding="utf-8"))
    assert saved["issuer"] == service.issuer
    assert sign_in.load_settings(data_dir) == Settings(
        service.issuer, CLIENT_ID, CLIENT_SECRET
    )


def test_setup_asks_again_after_a_wrong_domain(data_dir, service, monkeypatch, capsys):
    wrong = ["", "not a domain", "http://[", "http://127.0.0.1:9"]
    answers = iter([*wrong, service.issuer, "", CLIENT_ID])
    secrets = iter(["", CLIENT_SECRET])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    monkeypatch.setattr(cli, "getpass", lambda _: next(secrets))

    assert cli.main(["set-up-sign-in"]) == 0

    assert "Check the domain" in capsys.readouterr().out
    assert sign_in.load_settings(data_dir).issuer == service.issuer


def test_setup_refuses_a_secret_that_was_pasted_twice(data_dir, service, monkeypatch, capsys):
    """Nothing shows while pasting, so this is an easy mistake to make."""
    answers = iter([service.issuer, "wrong-id", CLIENT_ID])
    secrets = iter([CLIENT_SECRET, CLIENT_SECRET * 2, CLIENT_SECRET])
    monkeypatch.setattr("builtins.input", lambda _: next(answers, CLIENT_ID))
    monkeypatch.setattr(cli, "getpass", lambda _: next(secrets))

    assert cli.main(["set-up-sign-in"]) == 0

    shown = capsys.readouterr().out
    assert shown.count("did not accept") == 2
    assert CLIENT_SECRET not in shown
    assert sign_in.load_settings(data_dir).client_secret == CLIENT_SECRET


def test_setup_saves_nothing_if_the_secret_is_never_right(data_dir, service, monkeypatch):
    answers = iter([service.issuer, CLIENT_ID])

    def answer(_):
        try:
            return next(answers)
        except StopIteration:
            raise KeyboardInterrupt from None

    monkeypatch.setattr("builtins.input", answer)
    monkeypatch.setattr(cli, "getpass", lambda _: "wrong")

    assert cli.main(["set-up-sign-in"]) == 1
    assert sign_in.load_settings(data_dir) is None


def test_domain_can_be_pasted_without_https():
    assert sign_in.tidy_address(" yourname.kinde.com/ ") == "https://yourname.kinde.com"
    assert sign_in.tidy_address("https://x.example/") == "https://x.example"


@pytest.mark.parametrize("stop", [EOFError, KeyboardInterrupt])
def test_setup_can_be_stopped(data_dir, monkeypatch, capsys, stop):
    def give_up(_):
        raise stop

    monkeypatch.setattr("builtins.input", give_up)

    assert cli.main(["set-up-sign-in"]) == 1
    assert "Nothing was saved" in capsys.readouterr().err
    assert not (data_dir / "sign-in.json").exists()


def test_settings_can_come_from_the_host(data_dir, monkeypatch):
    monkeypatch.setenv("DEDUPELENS_SIGN_IN_ISSUER", "https://x.example")
    monkeypatch.setenv("DEDUPELENS_SIGN_IN_CLIENT_ID", "a")
    monkeypatch.setenv("DEDUPELENS_SIGN_IN_CLIENT_SECRET", "b")

    assert sign_in.load_settings(data_dir) == Settings("https://x.example", "a", "b")


def test_a_public_site_must_have_sign_in(capsys):
    assert cli.main(["online", "--domain", "files.example.com"]) == 1
    assert "set-up-sign-in" in capsys.readouterr().err
