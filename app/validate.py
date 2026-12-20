"""Only local fixtures and a mock SDK are permitted in verification."""

import datetime as dt
import io
import os
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import platform

# Cache local Windows OS metadata before blocking subprocesses (pandas calls platform.machine).
platform.uname()
attempts = []


def offline(event, args):
    if event in (
        "socket.connect",
        "socket.getaddrinfo",
        "socket.sendto",
        "socket.gethostbyname",
        "socket.gethostbyaddr",
        "subprocess.Popen",
        "os.system",
        "os.startfile",
    ):
        attempts.append(event)
        raise AssertionError("Forbidden external operation " + event)


sys.addaudithook(offline)
import test_automation
import test_forward

out = io.StringIO()
print("Day Trader offline validation", dt.datetime.now(dt.UTC).isoformat(), file=out)
suite = unittest.defaultTestLoader.loadTestsFromModule(test_forward)
suite.addTests(unittest.defaultTestLoader.loadTestsFromModule(test_automation))
result = unittest.TextTestRunner(stream=out, verbosity=2).run(suite)
print("Blocked external operation attempts:", len(attempts), file=out)
print("Mock accounts and fills used temporary databases only.", file=out)
folder = HERE.parent / "verification"
folder.mkdir(exist_ok=True)
if result.wasSuccessful() and not attempts:
    import sdk_replay

    trace = sdk_replay.lifecycle()
    (folder / "mock-lifecycle.txt").write_text(trace + "\n", encoding="utf8")
tmp = folder / ("validation-" + str(os.getpid()) + ".tmp")
tmp.write_text(out.getvalue(), encoding="utf8")
tmp.replace(folder / "last-run.txt")
if sys.stdout:
    print(out.getvalue())
sys.exit(0 if result.wasSuccessful() and not attempts else 1)
