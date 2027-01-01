"""Exercise the real MCP HTTP transport on loopback with throwaway state."""
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import uvicorn


class ServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.state = Path(tmp.name) / "state.json"
        with patch.dict(os.environ, AGENTBUS_STATE=str(cls.state), AGENTBUS_SYNC_WAIT="2"):
            import server

        sock = socket.socket()
        cls.addClassCleanup(sock.close)
        sock.bind(("127.0.0.1", 0))
        cls.url = f"http://127.0.0.1:{sock.getsockname()[1]}/mcp"
        service = uvicorn.Server(uvicorn.Config(server.app, log_level="error", access_log=False))
        thread = threading.Thread(target=service.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        cls.addClassCleanup(thread.join, 10)
        cls.addClassCleanup(setattr, service, "should_exit", True)
        deadline = time.monotonic() + 15
        while not service.started:
            if not thread.is_alive() or time.monotonic() > deadline:
                raise RuntimeError("MCP server failed to start")
            time.sleep(0.05)

    def call(self, name, **args):
        request = urllib.request.Request(
            self.url,
            json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": name, "arguments": {"channel": self._testMethodName, **args}},
            }).encode(),
            {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
             "MCP-Protocol-Version": "2025-06-18"},
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            reply = json.load(response)
        self.assertNotIn("error", reply)
        self.assertFalse(reply["result"].get("isError"), reply)
        return reply["result"]["structuredContent"]

    def test_tasks(self):
        probe = Path(__file__).resolve().parents[1] / "probe.py"
        run = subprocess.run([sys.executable, str(probe), self.url, "flow"], timeout=30,
                             capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("FLOW OK", run.stdout)

    def test_wait_replacement_and_replay(self):
        self.call("join", client="receiver")
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(self.call, "wait_events", client="receiver")
            for _ in range(50):
                if self.call("members")["members"][0]["listening"]:
                    break
                time.sleep(0.02)
            else:
                self.fail("Receiver never started listening")
            self.call("send", sender="other", to="someone-else", text="private")
            self.assertEqual(self.call("wait_events", client="receiver")["status"], "timeout")
            self.assertEqual(first.result()["status"], "superseded")

        self.call("send", sender="other", to="receiver", text="hello")
        delivery = self.call("wait_events", client="receiver")
        self.assertEqual([m["text"] for m in delivery["messages"]], ["hello"])
        replay = self.call("wait_events", client="receiver", after_seq=0)
        self.assertEqual(replay["messages"], delivery["messages"])
        members = {m["client"]: m for m in self.call("members")["members"]}
        self.assertFalse(members["receiver"]["listening"])

    def raw(self, name, **args):
        """Like call, but return the whole tool result so errors can be checked."""
        request = urllib.request.Request(
            self.url,
            json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": name, "arguments": {"channel": self._testMethodName, **args}},
            }).encode(),
            {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
             "MCP-Protocol-Version": "2025-06-18"},
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.load(response)["result"]

    def test_files(self):
        body = "# План\n" + "строка с юникодом 🌐\n" * 400
        self.call("join", client="receiver")
        sent = self.call("send", sender="author", to="receiver", text="see attached",
                         files=[{"name": "../../notes/plan.md", "content": body},
                                {"name": "tiny.txt", "content": "x"}])
        plan, tiny = sent["files"]
        self.assertEqual((plan["name"], plan["size"]), ("plan.md", len(body.encode())))
        delivery = self.call("wait_events", client="receiver")
        self.assertEqual(delivery["messages"][0]["files"], sent["files"])
        self.assertIn("get_file", delivery["next"])
        # Whole file in one call, then the same file in parts.
        whole = self.call("get_file", file_id=plan["id"], limit=100000)
        self.assertEqual((whole["content"], whole["next_offset"], whole["from"]), (body, None, "author"))
        parts, offset = [], 0
        while offset is not None:
            part = self.call("get_file", file_id=plan["id"], offset=offset, limit=1000)
            parts.append(part["content"])
            offset = part["next_offset"]
        self.assertEqual("".join(parts), body)
        self.assertGreater(len(parts), 2)
        self.assertEqual(self.call("get_file", file_id=tiny["id"])["content"], "x")
        # A message without files keeps its old shape.
        self.assertNotIn("files", self.call("send", sender="author", to="receiver", text="plain"))
        # Errors: unknown id, another channel, oversized and empty files.
        self.assertTrue(self.raw("get_file", file_id="nope")["isError"])
        other = self.raw("get_file", file_id=plan["id"], channel="another-channel")
        self.assertTrue(other["isError"])
        big = self.raw("send", sender="author", text="big", files=[{"name": "big.md", "content": "a" * 200001}])
        self.assertTrue(big["isError"])
        self.assertIn("limit", big["content"][0]["text"])
        self.assertTrue(self.raw("send", sender="author", text="e", files=[{"name": "e.md", "content": ""}])["isError"])
        # The rejected sends left no message behind.
        log = json.loads(self.state.read_text())[self._testMethodName]["log"]
        self.assertEqual([m["text"] for m in log], ["see attached", "plain"])
        stored = sorted(p.name for p in (self.state.parent / "files").iterdir())
        self.assertEqual(stored, sorted([plan["id"], tiny["id"]]))

    def test_concurrent_writes(self):
        count = 40
        with ThreadPoolExecutor(max_workers=12) as pool:
            sent = list(pool.map(lambda i: self.call("send", sender=str(i), text=str(i)), range(count)))
            self.assertEqual(sorted(r["seq"] for r in sent), list(range(1, count + 1)))
            left = list(pool.map(lambda i: self.call("leave", client=str(i)), range(count)))
            self.assertTrue(all(r["left"] for r in left))
        saved = json.loads(self.state.read_text())[self._testMethodName]
        self.assertEqual(saved["clients"], {})
        self.assertEqual([m["seq"] for m in saved["log"]], list(range(1, count + 1)))
