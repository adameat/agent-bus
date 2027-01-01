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
