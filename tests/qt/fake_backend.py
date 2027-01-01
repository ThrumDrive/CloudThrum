"""Synthetic fake backend subprocess helper for Qt QProcess integration tests."""

from __future__ import annotations

import os
import sys
from pathlib import Path


def write_fake_onedrive(directory: Path, mode: str = "normal") -> Path:
    """Create an executable synthetic Python script simulating `onedrive --monitor`."""
    script = directory / f"fake-onedrive-{mode}"
    body = f"""#!{sys.executable}
import os
import signal
import sys
import time

MODE = {mode!r}
running = True

def handle_term(signum, frame):
    global running
    if MODE == "delayed_shutdown":
        time.sleep(0.35)
    running = False

signal.signal(signal.SIGTERM, handle_term)

sys.stdout.write("Initializing the OneDrive API\\n")
sys.stdout.flush()

if MODE == "crash":
    os.kill(os.getpid(), signal.SIGKILL)

if MODE == "unexpected_exit":
    sys.exit(0)

if MODE == "microsoft_reconcile":
    sys.stdout.write("Syncing changes from OneDrive\\n")
    sys.stdout.flush()
    sys.stdout.write("Sync with Microsoft OneDrive is complete\\n")
    sys.stdout.flush()
    time.sleep(0.15)
    sys.stdout.write("Syncing changes from OneDrive...\\n")
    sys.stdout.flush()
    sys.stdout.write("Sync with Microsoft OneDrive is complete\\n")
    sys.stdout.flush()
else:
    sys.stdout.write("Syncing changes from OneDrive\\n")
    sys.stdout.flush()
    sys.stdout.write("Sync with OneDrive is complete\\n")
    sys.stdout.flush()

while running:
    time.sleep(0.05)

sys.exit(0)
"""
    script.write_text(body, encoding="utf-8")
    os.chmod(script, 0o755)
    return script
