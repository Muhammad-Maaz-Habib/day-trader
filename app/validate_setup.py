"""Offline verification. No sockets, SDK, credential stores or order lifecycle."""

import datetime as dt
import io
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
attempts = []


def offline(event, args):
    if event.startswith(("socket.", "http.client.")) or event in {
        "subprocess.Popen",
        "os.startfile",
        "os.system",
        "os.exec",
        "os.spawn",
        "ctypes.dlopen",
        "ctypes.dlsym",
    }:
        attempts.append(event)
        raise AssertionError("External capability blocked in setup rehearsal")
    if event == "import" and args[0].split(".")[0] in {
        "alpaca",
        "alpaca_link",
        "requests",
        "keyring",
        "win32cred",
        "netrc",
    }:
        attempts.append("unapproved import")
        raise AssertionError("No SDK, HTTP client or credential backend in rehearsal")


sys.addaudithook(offline)
import test_paper_setup
import test_paper_verify


class Report(unittest.TestResult):
    # Store test names and outcomes only. No tracebacks, local values, response bodies or stderr.
    def _exc_info_to_string(self, err, test):
        return "Details withheld"


suite = unittest.TestSuite()
for module in (test_paper_setup, test_paper_verify):
    suite.addTests(unittest.defaultTestLoader.loadTestsFromModule(module))
tests = [case.id() for group in suite for case in group]
result = Report()
with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
    suite.run(result)
problems = {t.id() for t, _ in result.errors + result.failures + result.skipped}
silent = not (out.getvalue() or err.getvalue())
ok = (
    result.wasSuccessful()
    and not attempts
    and silent
    and not result.skipped
    and len(tests) == result.testsRun
)
lines = [
    "Day Trader | Read-only paper handoff | Offline fixtures and mock HTTPS only",
    dt.datetime.now(dt.UTC).isoformat(),
    f"Tests run  {result.testsRun}     Passed  {result.testsRun - len(problems)}",
    f"Blocked network, process, import or native backend attempts  {len(attempts)}",
    f"Quiet application output  {silent}",
    "No broker contact, real credentials, or order tests.",
    "PASS" if ok else "FAIL",
    "",
]
lines.extend(("CHECK   " if t in problems else "OK      ") + t for t in tests)
folder = HERE.parent / "verification"
folder.mkdir(exist_ok=True)
(folder / "paper-setup-tests.txt").write_text("\n".join(lines) + "\n", encoding="utf8")
if sys.stdout:
    print("\n".join(lines[:7]))
    for item in sorted(problems):
        print("CHECK", item)
sys.exit(0 if ok else 1)
