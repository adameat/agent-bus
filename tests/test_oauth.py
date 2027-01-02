"""Walk the whole OAuth flow against a real server process with sign-in turned on."""
import base64
import hashlib
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REDIRECT = "https://client.example/callback"
PASSWORD = "correct horse battery"
STATIC = "static-token-for-scripts"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


def http(method, url, *, data=None, headers=None, form=None):
    body = None
    headers = dict(headers or {})
    if form is not None:
        body = urllib.parse.urlencode(form).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    elif data is not None:
        body = json.dumps(data).encode()
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with OPENER.open(request, timeout=15) as response:
            return response.status, dict(response.headers), response.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, dict(error.headers), error.read().decode()


class OAuthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.dir = Path(tmp.name)
        (cls.dir / "password").write_text(PASSWORD + "\n")
        (cls.dir / "token").write_text(STATIC + "\n")
        # Something of the user's own in the attachment directory: it must stay.
        (cls.dir / "files").mkdir()
        (cls.dir / "files" / "notes.txt").write_text("not an attachment")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            cls.port = sock.getsockname()[1]
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.proc = None
        cls.start()
        cls.addClassCleanup(cls.stop)

    @classmethod
    def start(cls):
        env = dict(
            os.environ,
            AGENTBUS_PORT=str(cls.port),
            AGENTBUS_PUBLIC_URL=cls.base,
            AGENTBUS_PASSWORD_FILE=str(cls.dir / "password"),
            AGENTBUS_TOKEN_FILE=str(cls.dir / "token"),
            AGENTBUS_OAUTH_STATE=str(cls.dir / "oauth.json"),
            AGENTBUS_STATE=str(cls.dir / "state.json"),
            AGENTBUS_REDIRECTS=REDIRECT,
        )
        cls.proc = subprocess.Popen(
            [sys.executable, str(ROOT / "server.py")], env=env, cwd=cls.dir,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                socket.create_connection(("127.0.0.1", cls.port), timeout=0.2).close()
                return
            except OSError:
                if cls.proc.poll() is not None:
                    raise RuntimeError("server exited during startup")
                time.sleep(0.1)
        raise RuntimeError("server did not start")

    @classmethod
    def stop(cls):
        if cls.proc and cls.proc.poll() is None:
            cls.proc.terminate()
            cls.proc.wait(10)

    # -- helpers -----------------------------------------------------------
    def mcp(self, token=None):
        headers = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-06-18"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return http("POST", f"{self.base}/mcp", headers=headers,
                    data={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})

    def register(self):
        status, _, body = http("POST", f"{self.base}/register", data={
            "client_name": "Test <client>",
            "redirect_uris": [REDIRECT],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        })
        self.assertEqual(status, 201, body)
        return json.loads(body)["client_id"]

    def begin(self, client_id):
        """Start authorization; return (login transaction id, PKCE verifier, state)."""
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        state = secrets.token_urlsafe(8)
        query = urllib.parse.urlencode({
            "response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT,
            "code_challenge": challenge, "code_challenge_method": "S256", "state": state,
        })
        status, headers, body = http("GET", f"{self.base}/authorize?{query}")
        self.assertEqual(status, 302, body)
        location = urllib.parse.urlparse(headers["location"])
        self.assertEqual(location.path, "/login")
        return urllib.parse.parse_qs(location.query)["txn"][0], verifier, state

    def sign_in(self):
        client_id = self.register()
        txn, verifier, state = self.begin(client_id)
        status, headers, body = http("POST", f"{self.base}/login", form={"txn": txn, "password": PASSWORD})
        self.assertEqual(status, 302, body)
        back = urllib.parse.urlparse(headers["location"])
        self.assertEqual(f"{back.scheme}://{back.netloc}{back.path}", REDIRECT)
        answer = urllib.parse.parse_qs(back.query)
        self.assertEqual(answer["state"], [state])
        status, _, body = http("POST", f"{self.base}/token", form={
            "grant_type": "authorization_code", "code": answer["code"][0], "client_id": client_id,
            "redirect_uri": REDIRECT, "code_verifier": verifier,
        })
        self.assertEqual(status, 200, body)
        return client_id, json.loads(body)

    def refresh(self, client_id, refresh_token):
        status, _, body = http("POST", f"{self.base}/token", form={
            "grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": client_id,
        })
        return status, json.loads(body)

    # -- tests -------------------------------------------------------------
    def test_discovery_and_challenge(self):
        status, headers, _ = self.mcp()
        self.assertEqual(status, 401)
        pointer = headers["www-authenticate"].split('resource_metadata="')[1].rstrip('"')
        status, _, body = http("GET", pointer)
        self.assertEqual(status, 200, body)
        resource = json.loads(body)
        self.assertEqual(resource["resource"], f"{self.base}/mcp")
        status, _, body = http("GET", f"{self.base}/.well-known/oauth-authorization-server")
        meta = json.loads(body)
        self.assertEqual(meta["issuer"].rstrip("/"), resource["authorization_servers"][0].rstrip("/"))
        self.assertIn("S256", meta["code_challenge_methods_supported"])
        self.assertTrue(meta["registration_endpoint"].endswith("/register"))

    def test_login_page_and_wrong_password(self):
        client_id = self.register()
        txn, _, _ = self.begin(client_id)
        status, headers, page = http("GET", f"{self.base}/login?txn={txn}")
        self.assertEqual(status, 200)
        self.assertIn("Test &lt;client&gt;", page)  # client-supplied text is escaped
        self.assertIn("client.example", page)
        self.assertEqual(headers["cache-control"], "no-store")
        status, _, page = http("POST", f"{self.base}/login", form={"txn": txn, "password": "nope"})
        self.assertEqual(status, 401)
        self.assertIn("Wrong password", page)
        status, _, _ = http("GET", f"{self.base}/login?txn=unknown")
        self.assertEqual(status, 400)
        # The same transaction still works with the right password.
        status, _, _ = http("POST", f"{self.base}/login", form={"txn": txn, "password": PASSWORD})
        self.assertEqual(status, 302)
        # ... but only once.
        status, _, _ = http("POST", f"{self.base}/login", form={"txn": txn, "password": PASSWORD})
        self.assertEqual(status, 400)

    def test_tokens_refresh_and_static_token(self):
        client_id, tokens = self.sign_in()
        self.assertEqual(self.mcp(tokens["access_token"])[0], 200)
        self.assertEqual(self.mcp("made-up")[0], 401)
        self.assertEqual(self.mcp(STATIC)[0], 200)
        status, fresh = self.refresh(client_id, tokens["refresh_token"])
        self.assertEqual(status, 200, fresh)
        self.assertEqual(self.mcp(fresh["access_token"])[0], 200)
        self.assertEqual(self.mcp(tokens["access_token"])[0], 401)  # rotated out
        status, error = self.refresh(client_id, tokens["refresh_token"])
        self.assertIn(status, (400, 401))
        self.assertEqual(error["error"], "invalid_grant")

    def test_redirects_are_limited(self):
        def register(uri):
            return http("POST", f"{self.base}/register", data={
                "client_name": "x", "redirect_uris": [uri], "token_endpoint_auth_method": "none",
                "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
            })

        status, _, body = register("https://elsewhere.example/callback")
        self.assertEqual(status, 400, body)
        self.assertEqual(json.loads(body)["error"], "invalid_redirect_uri")
        for uri in ("http://127.0.0.1:43123/callback", "http://localhost:8080/cb",
                    "https://claude.ai/api/mcp/auth_callback"):
            self.assertEqual(register(uri)[0], 201, uri)

    def test_lockout_is_per_address(self):
        client_id = self.register()
        txn, _, _ = self.begin(client_id)
        elsewhere = {"X-Forwarded-For": "203.0.113.9"}
        for _ in range(10):
            status, _, _ = http("POST", f"{self.base}/login", form={"txn": txn, "password": "no"},
                                headers=elsewhere)
            self.assertEqual(status, 401)
        status, _, _ = http("POST", f"{self.base}/login", form={"txn": txn, "password": PASSWORD},
                            headers=elsewhere)
        self.assertEqual(status, 429)
        # Another address is not affected.
        status, _, _ = http("POST", f"{self.base}/login", form={"txn": txn, "password": PASSWORD})
        self.assertEqual(status, 302)

    def test_wait_survives_a_token_refresh(self):
        client_id, tokens = self.sign_in()
        meta = {
            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
            "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "0"},
            "io.modelcontextprotocol/clientCapabilities": {"extensions": {"io.modelcontextprotocol/tasks": {}}},
        }

        def rpc(token, method, params, name):
            status, _, body = http(
                "POST", f"{self.base}/mcp",
                data={"jsonrpc": "2.0", "id": 1, "method": method, "params": {**params, "_meta": meta}},
                headers={"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2026-07-28",
                         "Mcp-Method": method, "Mcp-Name": name, "Authorization": f"Bearer {token}"},
            )
            self.assertEqual(status, 200, body)
            return json.loads(body)

        def call(token, tool, **args):
            params = {"name": tool, "arguments": {"channel": "refresh", **args}}
            return rpc(token, "tools/call", params, tool)["result"]

        call(tokens["access_token"], "join", client="listener")
        task = call(tokens["access_token"], "wait_events", client="listener")
        self.assertEqual(task["resultType"], "task")
        status, fresh = self.refresh(client_id, tokens["refresh_token"])
        self.assertEqual(status, 200, fresh)

        def poll(token):
            return rpc(token, "tasks/get", {"taskId": task["taskId"]}, task["taskId"])

        # The client's next token still reaches the wait started with the old one.
        self.assertEqual(poll(fresh["access_token"])["result"]["status"], "working")
        call(fresh["access_token"], "send", sender="peer", to="listener", text="still there?")
        for _ in range(50):
            done = poll(fresh["access_token"])["result"]
            if done["status"] == "completed":
                break
            time.sleep(0.1)
        self.assertEqual(done["result"]["structuredContent"]["messages"][0]["text"], "still there?")
        # A different client cannot see it.
        _, other = self.sign_in()
        self.assertIn("error", poll(other["access_token"]))

    def test_unrelated_files_survive_startup(self):
        self.assertEqual((self.dir / "files" / "notes.txt").read_text(), "not an attachment")

    def test_tasks_with_a_token(self):
        run = subprocess.run(
            [sys.executable, str(ROOT / "probe.py"), f"{self.base}/mcp", "flow"],
            env=dict(os.environ, AGENTBUS_TOKEN=STATIC), timeout=30, capture_output=True, text=True,
        )
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("FLOW OK", run.stdout)

    def test_restart_keeps_sign_in_and_expiry_keeps_refresh(self):
        client_id, tokens = self.sign_in()
        self.stop()
        store = self.dir / "oauth.json"
        self.assertEqual(store.stat().st_mode & 0o777, 0o600)
        data = json.loads(store.read_text())
        for entry in data["access_tokens"]:
            if entry["token"] == tokens["access_token"]:
                entry["expires_at"] = int(time.time()) - 10
        store.write_text(json.dumps(data))
        self.start()
        # The expired access token is refused, and the refresh token survives that.
        self.assertEqual(self.mcp(tokens["access_token"])[0], 401)
        status, fresh = self.refresh(client_id, tokens["refresh_token"])
        self.assertEqual(status, 200, fresh)
        self.assertEqual(self.mcp(fresh["access_token"])[0], 200)


if __name__ == "__main__":
    unittest.main()
