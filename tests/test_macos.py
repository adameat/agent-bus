"""Check that the generated macOS LaunchAgent runs the right server privately."""
import os
import plistlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from deploy import macos


class MacDeployTests(unittest.TestCase):
    def test_login_service_lifecycle(self):
        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(Path, "home", return_value=Path(tmp)),
              patch.object(sys, "platform", "darwin"),
              patch.object(os, "getuid", return_value=501, create=True),
              patch.object(sys, "argv", ["macos.py"]),
              patch.object(subprocess, "run") as run):
            plist = Path(tmp) / "Library/LaunchAgents" / f"{macos.LABEL}.plist"
            run.return_value.returncode = 1  # launchctl print found no active job
            macos.main()
            run.assert_called_with(["launchctl", "bootstrap", "gui/501", str(plist)], check=True)
            self.assertTrue(plist.is_file())
            run.return_value.returncode = 0
            run.reset_mock()
            macos.main()
            self.assertFalse(any("bootstrap" in c.args[0] for c in run.call_args_list))
            sys.argv.append("--uninstall")
            macos.main()
            run.assert_called_with(["launchctl", "bootout", f"gui/501/{macos.LABEL}"], check=True)
            self.assertFalse(plist.exists())

    def test_plist(self):
        root = Path(__file__).resolve().parents[1]
        output = subprocess.check_output([sys.executable, root / "deploy/macos.py", "--print"])
        job = plistlib.loads(output)
        self.assertEqual(job["ProgramArguments"],
                         [os.path.abspath(sys.executable), "-u", str(root / "server.py")])
        self.assertEqual(job["WorkingDirectory"], str(root))
        env = job["EnvironmentVariables"]
        self.assertEqual(env["AGENTBUS_HOST"], "127.0.0.1")
        self.assertEqual(env["AGENTBUS_PORT"], "8765")
        self.assertEqual(Path(env["AGENTBUS_STATE"]),
                         Path.home() / "Library/Application Support/agent-bus/state.json")
        self.assertEqual(job["Umask"], 0o077)
        if sys.platform == "darwin":
            subprocess.run(["plutil", "-lint", "-"], input=output, check=True)
