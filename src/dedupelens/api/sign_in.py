"""Sign in through an outside service, such as Kinde, so we never handle passwords.

This follows OpenID Connect, the standard behind "Sign in with Google":

1. We send the visitor to the service, with a random "state" and "nonce".
2. The service checks who they are and sends them back with a one-time code.
3. Our server swaps the code for a signed token that says who they are.

Any service that follows the standard works. Only the settings change.
"""

import base64
import hashlib
import http.client
import json
import logging
import os
import secrets
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

import jwt

START_SECONDS = 10 * 60  # How long someone may take on the service's page.
MAX_STARTED = 10_000
MAX_ANSWER_BYTES = 1024 * 1024
TIMEOUT = 10
SETTINGS_FILE = "sign-in.json"
logger = logging.getLogger(__name__)


class SignInError(Exception):
    pass


class WrongSecret(SignInError):
    pass


@dataclass(frozen=True)
class Settings:
    issuer: str  # The service's address, such as https://yourname.kinde.com
    client_id: str
    client_secret: str = field(repr=False)  # So it never ends up in a log.

    def __post_init__(self) -> None:
        _check_address(self.issuer)


@dataclass(frozen=True)
class Person:
    id: str  # Never changes, unlike an email address.
    name: str
    email: str


@dataclass(frozen=True)
class _Started:
    nonce: str
    verifier: str
    at: float


def load_settings(data_dir: Path) -> Settings | None:
    """Read the settings from the environment, or from what set-up-sign-in saved."""
    names = ("ISSUER", "CLIENT_ID", "CLIENT_SECRET")
    values = [os.environ.get(f"DEDUPELENS_SIGN_IN_{name}", "").strip() for name in names]
    if all(values):
        return Settings(values[0].rstrip("/"), values[1], values[2])
    if any(values):
        raise SignInError("Only some of the DEDUPELENS_SIGN_IN_ settings are filled in")
    path = data_dir / SETTINGS_FILE
    if not path.is_file():
        return None
    return Settings(**json.loads(path.read_text(encoding="utf-8")))


def save_settings(data_dir: Path, settings: Settings) -> Path:
    path = data_dir / SETTINGS_FILE
    data_dir.mkdir(parents=True, exist_ok=True)
    path.touch(mode=0o600)  # On Linux and macOS, only this user may read it.
    path.write_text(json.dumps(asdict(settings), indent=2), encoding="utf-8")
    return path


class SignIn:
    def __init__(
        self,
        settings: Settings,
        our_address: str,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings = settings
        self.our_address = our_address
        self._return_to = f"{our_address}/sign-in/callback"
        self._clock = clock
        self._lock = threading.Lock()
        self._started: dict[str, _Started] = {}
        self._service: dict[str, Any] | None = None
        self._keys: jwt.PyJWKClient | None = None

    def connect(self) -> dict[str, Any]:
        """Ask the service for its addresses. They rarely change, so ask only once."""
        if self._service is None:
            issuer = self._settings.issuer
            answer = _ask(f"{issuer}/.well-known/openid-configuration")
            if answer.get("issuer", "").rstrip("/") != issuer:
                raise SignInError("The sign-in service gave a different address")
            for name in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
                _check_address(answer.get(name, ""))
            self._keys = jwt.PyJWKClient(answer["jwks_uri"], timeout=TIMEOUT)
            self._service = answer
        return self._service

    def check_secret(self) -> None:
        """Find a wrong client ID or secret now, not when the first visitor signs in.

        A service checks who is asking before it looks at the code. So with a made-up
        code, a good secret gets a complaint about the code instead.
        """
        try:
            self._swap("made-up-code", secrets.token_urlsafe(32))
        except WrongSecret:
            raise
        except SignInError as error:
            if "invalid_grant" not in str(error):
                raise

    def start(self) -> tuple[str, str]:
        """Return the service's address to visit, and the state to put in a cookie."""
        service = self.connect()
        state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
        with self._lock:
            while len(self._started) >= MAX_STARTED:
                del self._started[next(iter(self._started))]  # The oldest one.
            self._started[state] = _Started(nonce, verifier, self._clock())
        challenge = hashlib.sha256(verifier.encode()).digest()
        query = {
            "response_type": "code",
            "client_id": self._settings.client_id,
            "redirect_uri": self._return_to,
            "scope": "openid profile email",
            "state": state,
            "nonce": nonce,
            # Proves later that whoever uses the code is who started this.
            "code_challenge": base64.urlsafe_b64encode(challenge).decode().rstrip("="),
            "code_challenge_method": "S256",
        }
        return f"{service['authorization_endpoint']}?{urlencode(query)}", state

    def finish(self, code: str, state: str, cookie_state: str) -> Person:
        """Check that the same browser started this, then find out who it is."""
        if not state or not secrets.compare_digest(state.encode(), cookie_state.encode()):
            raise SignInError("This sign-in was started in another browser")
        with self._lock:
            started = self._started.pop(state, None)
        if started is None or self._clock() - started.at > START_SECONDS:
            raise SignInError("This sign-in was already used, or took too long")
        answer = self._swap(code, started.verifier)
        return self._read_token(answer.get("id_token", ""), started.nonce)

    def _swap(self, code: str, verifier: str) -> dict[str, Any]:
        """Swap the one-time code for a token, proving who we are with the secret."""
        return _ask(
            self.connect()["token_endpoint"],
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self._return_to,
                "client_id": self._settings.client_id,
                "client_secret": self._settings.client_secret,
                "code_verifier": verifier,
            },
        )

    def _read_token(self, token: str, nonce: str) -> Person:
        assert self._keys is not None and self._service is not None
        try:
            claims = jwt.decode(
                token,
                self._keys.get_signing_key_from_jwt(token),
                algorithms=["RS256"],  # Never let the token choose.
                audience=self._settings.client_id,
                issuer=self._service["issuer"],
                leeway=60,  # Clocks differ a little.
                options={"require": ["exp", "iat", "iss", "aud", "sub", "nonce"]},
            )
        except jwt.PyJWTError as error:
            raise SignInError(f"The token was refused: {error}") from None
        if claims["nonce"] != nonce or not claims["sub"]:
            raise SignInError("The token belongs to another sign-in")
        full_name = f"{claims.get('given_name', '')} {claims.get('family_name', '')}"
        name = str(claims.get("name") or full_name).strip()
        return Person(claims["sub"], name, str(claims.get("email") or ""))

    def sign_out_address(self) -> str:
        """Where to go to sign out of the service too, which matters on a shared PC."""
        end = self.connect().get("end_session_endpoint")
        if not end:
            return "/"
        _check_address(end)
        query = {
            "client_id": self._settings.client_id,
            "post_logout_redirect_uri": self.our_address,
            "redirect": self.our_address,  # Kinde's own name for the same thing.
        }
        return f"{end}?{urlencode(query)}"


def tidy_address(address: str) -> str:
    """People often copy a domain without the "https://" in front."""
    address = address.strip().rstrip("/")
    return address if "://" in address or not address else f"https://{address}"


def _check_address(address: str) -> None:
    try:
        parts = urlsplit(address)
    except ValueError:
        raise SignInError("That is not a web address") from None
    on_this_computer = parts.scheme == "http" and parts.hostname in ("127.0.0.1", "localhost")
    if not parts.hostname or not (parts.scheme == "https" or on_this_computer):
        raise SignInError("The sign-in service's address must start with https://")


def _reason(error: urllib.error.HTTPError) -> str:
    """Read the short error code that the standard defines, such as invalid_grant."""
    try:
        answer = json.loads(error.read(MAX_ANSWER_BYTES))
    except (OSError, ValueError, http.client.HTTPException):
        return ""
    reason = answer.get("error") if isinstance(answer, dict) else None
    return reason if isinstance(reason, str) and reason.isidentifier() else ""


def _ask(address: str, form: dict[str, str] | None = None) -> dict[str, Any]:
    _check_address(address)
    data = urlencode(form).encode() if form else None
    request = urllib.request.Request(
        address, data, {"Accept": "application/json", "User-Agent": "DedupeLens"}
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            answer = json.loads(response.read(MAX_ANSWER_BYTES))
    except urllib.error.HTTPError as error:
        reason = _reason(error)
        if reason == "invalid_client":
            raise WrongSecret(
                "The sign-in service did not accept the client ID and secret"
            ) from None
        raise SignInError(f"The sign-in service refused: {error.code} {reason}") from None
    except (OSError, ValueError, http.client.HTTPException) as error:
        raise SignInError(f"The sign-in service did not answer properly: {error}") from None
    if not isinstance(answer, dict):
        raise SignInError("The sign-in service gave a strange answer")
    return answer
