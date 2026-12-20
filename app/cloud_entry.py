"""Cloud readiness check. Deployment credentials and cloud activation are deliberately absent."""

import importlib.metadata
import sys
from pathlib import Path
from typing import Protocol

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from main import DATA, Journal, worker
from policy import Disconnected, config, require
from strategy import load_tools


class Identity(Protocol):
    account: str
    key: str
    secret: str

    def clear(self) -> None: ...


class CloudProfile(Protocol):
    def __call__(self) -> Identity: ...


def validate_runtime():
    for line in (HERE / "requirements.lock").read_text(encoding="utf8").splitlines():
        name, version = line.split("==")
        require(importlib.metadata.version(name) == version, "Dependency mismatch")
    config()
    load_tools()


def run(provider: CloudProfile | None = None):
    if provider is None:
        raise Disconnected("No cloud credentials or operator control plane")
    validate_runtime()
    journal = Journal(DATA / "forward.sqlite3", "forward")
    try:
        worker(journal, provider=provider)
    finally:
        journal.close()


if __name__ == "__main__":
    if sys.argv[1:] != ["--check"]:
        raise SystemExit(2)
    validate_runtime()
    print("Runtime and skill manifest passed. Cloud execution remains disabled.")
