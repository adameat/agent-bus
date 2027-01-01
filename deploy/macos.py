"""Install the optional localhost server for the current macOS login."""
import argparse
import os
import plistlib
import subprocess
import sys
from pathlib import Path

LABEL = "com.github.adameat.agent-bus"
ROOT = Path(__file__).resolve().parents[1]


def launch_agent(library: Path) -> dict:
    data = library / "Application Support" / "agent-bus"
    logs = library / "Logs" / "agent-bus"
    return {
        "Label": LABEL,
        # Keep the venv path even if python is a symlink.
        "ProgramArguments": [os.path.abspath(sys.executable), "-u", str(ROOT / "server.py")],
        "WorkingDirectory": str(ROOT),
        "EnvironmentVariables": {
            "AGENTBUS_HOST": "127.0.0.1",
            "AGENTBUS_PORT": "8765",
            "AGENTBUS_STATE": str(data / "state.json"),
        },
        "StandardOutPath": str(logs / "server.log"),
        "StandardErrorPath": str(logs / "error.log"),
        "KeepAlive": True,
        "Umask": 0o077,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    options = parser.add_mutually_exclusive_group()
    options.add_argument("--print", action="store_true", help="Print the plist without installing")
    options.add_argument("--uninstall", action="store_true", help="Stop and remove the LaunchAgent")
    args = parser.parse_args()
    library = Path.home() / "Library"
    job = launch_agent(library)
    if args.print:
        sys.stdout.buffer.write(plistlib.dumps(job))
        return
    if sys.platform != "darwin" or os.getuid() == 0:
        parser.error("Run from a macOS login session without sudo.")
    domain = f"gui/{os.getuid()}"
    target = f"{domain}/{LABEL}"
    plist = library / "LaunchAgents" / f"{LABEL}.plist"
    if plist.is_symlink() or (plist.exists() and plistlib.loads(plist.read_bytes()) != job):
        parser.error(f"Different LaunchAgent at {plist}. Review it before continuing.")
    active = subprocess.run(["launchctl", "print", target], capture_output=True).returncode == 0
    if active and not plist.exists():
        parser.error(f"Another job already uses {target}.")
    if args.uninstall:
        if active:
            subprocess.run(["launchctl", "bootout", target], check=True)
        plist.unlink(missing_ok=True)
        print("Removed LaunchAgent. State and logs retained.")
        return

    subprocess.run([sys.executable, "-c", "import server"], cwd=ROOT, check=True,
                   env={**os.environ, **job["EnvironmentVariables"]})
    for directory in (plist.parent, Path(job["StandardOutPath"]).parent,
                      Path(job["EnvironmentVariables"]["AGENTBUS_STATE"]).parent):
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not plist.exists():
        with plist.open("xb") as stream:
            plistlib.dump(job, stream)
    if not active:
        subprocess.run(["launchctl", "bootstrap", domain, str(plist)], check=True)
    print(f"Loaded {target}. Check http://127.0.0.1:8765/mcp with probe.py flow.")


if __name__ == "__main__":
    main()
