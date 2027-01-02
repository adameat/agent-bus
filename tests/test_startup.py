"""Startup housekeeping: idle channels are forgotten, nothing else is deleted."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def at(days_ago):
    return (datetime.now(UTC) - timedelta(days=days_ago)).isoformat(timespec="seconds")


def message(days_ago, file_id=None):
    m = {"seq": 1, "from": "a", "to": None, "text": "t", "at": at(days_ago)}
    if file_id:
        m["files"] = [{"id": file_id, "name": "f.md", "size": 3}]
    return m


class StartupTests(unittest.TestCase):
    def test_idle_channels_expire_and_other_files_stay(self):
        with tempfile.TemporaryDirectory() as name:
            tmp = Path(name)
            files = tmp / "files"
            files.mkdir()
            (files / "OLDATTACHMENT001").write_text("old")
            (files / "KEPTATTACHMENT01").write_text("kept")
            (files / "notes.txt").write_text("the user's own file")
            (tmp / "outside.txt").write_text("outside the attachment directory")
            state = {
                "old-empty-room": {"seq": 1, "log": [message(30, "OLDATTACHMENT001")], "clients": {}},
                "never-used": {"seq": 0, "log": [], "clients": {}},
                "recent-empty-room": {"seq": 1, "log": [message(1, "KEPTATTACHMENT01")], "clients": {}},
                "old-but-occupied": {
                    "seq": 1, "log": [message(30)], "clients": {"a": {"cursor": 1, "joined": at(40)}},
                },
                # A tampered state file must not make the server delete outside its directory.
                "tampered": {"seq": 1, "log": [message(30, "../outside.txt")], "clients": {}},
            }
            (tmp / "state.json").write_text(json.dumps(state))
            run = subprocess.run(
                [sys.executable, "-c", "import json, server; print(json.dumps(sorted(server.bus.channels)))"],
                cwd=ROOT, env=dict(os.environ, AGENTBUS_STATE=str(tmp / "state.json")),
                capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(run.returncode, 0, run.stderr)
            kept = json.loads(run.stdout.strip().splitlines()[-1])
            self.assertEqual(kept, ["old-but-occupied", "recent-empty-room"])
            self.assertEqual(sorted(p.name for p in files.iterdir()), ["KEPTATTACHMENT01", "notes.txt"])
            self.assertTrue((tmp / "outside.txt").exists())


if __name__ == "__main__":
    unittest.main()
