"""A stand-in for a sign-in service such as Kinde, so tests need no account.

It speaks real OpenID Connect over HTTP. Run "python tests/fake_sign_in.py" to try the
sign-in page by hand.
"""

import base64
import hashlib
import json
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlsplit

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

CLIENT_ID = "test-app"
CLIENT_SECRET = "test-secret"


def new_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


class FakeSignIn:
    def __init__(self, port: int = 0) -> None:
        self.key = new_key()
        self.signing_key = self.key  # Tests swap this to forge a signature.
        self.changes: dict = {}  # Tests use this to change what the token says.
        self.codes: dict[str, dict] = {}
        service = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                url = urlsplit(self.path)
                query = {k: v[0] for k, v in parse_qs(url.query).items()}
                service.answer_get(self, url.path, query)

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"])).decode()
                form = {k: v[0] for k, v in parse_qs(body).items()}
                status, answer = service.exchange(form)
                self.reply(status, answer)

            def reply(self, status, data, kind="application/json", location=None):
                body = data.encode() if isinstance(data, str) else json.dumps(data).encode()
                self.send_response(status)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                if location:
                    self.send_header("Location", location)
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.issuer = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def answer_get(self, handler, path, query):
        if path == "/.well-known/openid-configuration":
            handler.reply(200, {
                "issuer": self.issuer,
                "authorization_endpoint": f"{self.issuer}/auth",
                "token_endpoint": f"{self.issuer}/token",
                "jwks_uri": f"{self.issuer}/jwks",
                "end_session_endpoint": f"{self.issuer}/logout",
            })
        elif path == "/jwks":
            public = jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key(), as_dict=True)
            handler.reply(200, {"keys": [{**public, "kid": "1", "use": "sig", "alg": "RS256"}]})
        elif path == "/auth" and "person" not in query:
            links = "".join(
                f'<p><a href="/auth?{urlencode({**query, "person": name})}">{name}</a>'
                for name in ("Alice Stone", "Bob Reed")
            )
            handler.reply(200, f"<h1>Stand-in sign-in service</h1>{links}", "text/html")
        elif path == "/auth":
            handler.reply(303, "", location=self.approve(query, query["person"]))
        elif path == "/logout":
            handler.reply(303, "", location=query["post_logout_redirect_uri"])
        else:
            handler.reply(404, {})

    def approve(self, query, person):
        """Sign the person in and return the address to send them back to."""
        code = secrets.token_urlsafe(16)
        self.codes[code] = {**query, "person": person}
        return f"{query['redirect_uri']}?{urlencode({'code': code, 'state': query['state']})}"

    def exchange(self, form):
        if form["client_id"] != CLIENT_ID or form["client_secret"] != CLIENT_SECRET:
            return 401, {"error": "invalid_client"}
        asked = self.codes.pop(form.get("code", ""), None)
        proof = hashlib.sha256(form.get("code_verifier", "").encode()).digest()
        if (
            asked is None
            or form["redirect_uri"] != asked["redirect_uri"]
            or base64.urlsafe_b64encode(proof).decode().rstrip("=") != asked["code_challenge"]
        ):
            return 400, {"error": "invalid_grant"}
        name = asked["person"]
        claims = {
            "iss": self.issuer,
            "aud": [CLIENT_ID],
            "sub": f"id-{name}",
            "name": name,
            "email": f"{name.split()[0].lower()}@example.com",
            "nonce": asked["nonce"],
            "iat": int(time.time()),
            "exp": int(time.time()) + 600,
            **self.changes,
        }
        claims = {key: value for key, value in claims.items() if value is not None}
        token = jwt.encode(claims, self.signing_key, "RS256", headers={"kid": "1"})
        return 200, {"access_token": "unused", "id_token": token, "token_type": "Bearer"}


if __name__ == "__main__":
    print("Stand-in sign-in service at", FakeSignIn(8412).issuer)
    threading.Event().wait()
