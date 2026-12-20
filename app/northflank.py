"""Northflank service. The default command is an offline validation that exits."""

import hashlib
import http.client
import json
import logging
import os
import re
import sqlite3
import ssl
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import policy
from policy import fresh, require, utcnow

MOUNT = Path("/data")
HOST = "paper-api.alpaca.markets"
DATABASE = MOUNT / "state" / "forward.sqlite3"


def mounted(path, mounts):
    # Reject writable container layers, memory filesystems and shared/network filesystems.
    for line in mounts.splitlines():
        left, _, right = line.partition(" - ")
        cols = left.split()
        if len(cols) >= 6 and cols[4] == path.as_posix():
            return "rw" in cols[5].split(",") and right.split()[0] in {"ext4", "xfs", "btrfs"}
    return False


def preflight():
    require(sys.platform == "linux" and os.geteuid() != 0, "Run as the service user")
    require(
        MOUNT.is_dir()
        and not MOUNT.is_symlink()
        and mounted(MOUNT, Path("/proc/self/mountinfo").read_text()),
        "Single-writer disk required",
    )
    require(
        not any(
            p.is_symlink()
            for p in (MOUNT / "state", MOUNT / "reports", DATABASE, MOUNT / "probe.sqlite3")
        ),
        "Unexpected storage link",
    )


def probe(folder, create=False):
    # The probe has no trading tables, approvals or secrets. Verify it across a replacement.
    path = folder / "probe.sqlite3"
    if create:
        with path.open("xb"):
            pass
    require(path.is_file(), "No previous probe")
    con = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=3)
    try:
        require(con.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal", "WAL unavailable")
        if create:
            with con:
                con.execute("CREATE TABLE sentinel(id INTEGER PRIMARY KEY, marker TEXT)")
                con.execute("INSERT INTO sentinel VALUES(1,?)", (uuid.uuid4().hex,))
        row = con.execute("SELECT marker FROM sentinel WHERE id=1").fetchone()
        require(row and re.fullmatch("[a-f0-9]{32}", row[0]), "Missing probe")
        require(con.execute("PRAGMA quick_check").fetchone()[0] == "ok", "Storage check failed")
        return row[0]
    finally:
        con.close()


def healthy(path, ready=False):
    if not path.is_file():
        return False
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)
    try:
        state = dict(
            db.execute(
                "SELECT k,v FROM settings WHERE k IN ('heartbeat','worker','scope','armed','mode','emergency','validated','verified_at','data_ready','observer')"
            )
        )
    finally:
        db.close()
    live = bool(
        state.get("scope") == "forward"
        and state.get("observer") == "1"
        and state.get("worker") == "running"
        and state.get("armed", "0") == "0"
        and state.get("mode", "off") == "off"
        and state.get("heartbeat")
        and fresh(state["heartbeat"], utcnow(), 120)
    )
    if ready:
        return bool(
            live
            and state.get("emergency") != "1"
            and state.get("validated") == "1"
            and state.get("data_ready") == "1"
            and state.get("verified_at")
            and fresh(state["verified_at"], utcnow(), 80)
        )
    return live


@dataclass(slots=True, repr=False)
class PaperProfile:
    account: str
    key: str
    secret: str

    def clear(self):
        self.key = self.secret = ""

    def __reduce_ex__(self, protocol):
        raise TypeError("Secret serialization prohibited")


def paper_binding(key, secret):
    """Identify only the paper account. No alternate URL, proxy, redirects or body logging."""
    ctx = ssl.create_default_context()
    ctx.keylog_filename = None
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    conn = http.client.HTTPSConnection(HOST, 443, timeout=6, context=ctx)
    try:
        conn.set_debuglevel(0)
        conn.request(
            "GET", "/v2/account", headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}
        )
        with conn.getresponse() as response:
            require(response.status == 200, "Paper authentication failed")
            body = response.read(65537)
            require(len(body) <= 65536, "Response size")
            obj = json.loads(body)
            require(
                obj["status"] == "ACTIVE"
                and obj["currency"] == "USD"
                and obj["account_blocked"] is False,
                "Account unavailable",
            )
            return hashlib.sha256(str(uuid.UUID(obj["id"])).encode()).hexdigest()
    finally:
        conn.close()


class RuntimeSecrets:
    """Read only the two named runtime secrets after explicit observer selection."""

    def __init__(self, environ):
        self._key = environ.pop("DAYTRADER_PAPER_KEY_ID", "")
        self._secret = environ.pop("DAYTRADER_PAPER_SECRET", "")
        require(
            all(
                0 < len(v) <= 512
                and v.isascii()
                and v.isprintable()
                and not any(c.isspace() for c in v)
                and v not in {"REPLACE_LOCALLY", "PLACEHOLDER"}
                for v in (self._key, self._secret)
            ),
            "Paper secrets missing",
        )

    def __call__(self):
        return PaperProfile(paper_binding(self._key, self._secret), self._key, self._secret)

    def close(self):
        self._key = self._secret = ""

    def __reduce_ex__(self, protocol):
        raise TypeError("Secret serialization prohibited")


def observe():
    # This is deliberately separate from the Windows journal. No transfer of account identifiers.
    require(
        os.environ.get("DAYTRADER_MODE") == "observe"
        and os.environ.get("DAYTRADER_WINDOWS_STOPPED") == "confirmed",
        "Explicit observer setup and local shutdown required",
    )
    require(policy.observer_only(None), "Use the reviewed read-only image")
    from main import DATA, Journal, worker

    require(DATA == DATABASE.parent, "Unexpected state path")
    require(probe(MOUNT) == os.environ.get("DAYTRADER_VOLUME_MARKER"), "Unverified disk")
    source = RuntimeSecrets(os.environ)
    try:
        existed = DATABASE.exists()
        j = Journal(DATABASE, "forward")
        try:
            j.observer_only = True
            require(not existed or j.get("observer") == "1", "Never import a trading journal")
            require(
                j.get("armed", "0") == "0"
                and j.get("mode", "off") == "off"
                and not j.intents()
                and not j.holdings()
                and not j.get("approved_account")
                and not j.get("cloud_lock")
                and not j.get("oci_deployment"),
                "Foreign or active journal",
            )
            j.set("observer", "1")
            j.set("profile_version", "1")
            worker(j, provider=source)
        finally:
            j.close()
    finally:
        source.close()


def execute(args):
    if args == ["check"]:
        from cloud_entry import validate_runtime

        validate_runtime()
        import alpaca_link
        import market

        require(
            alpaca_link.PAPER == "https://paper-api.alpaca.markets"
            and market.DATA == "https://data.alpaca.markets",
            "Endpoint mismatch",
        )
        print("Runtime, dependencies and skill checks passed. No service started.")
        return 0
    if args not in (
        ["volume-init"],
        ["volume-check"],
        ["health"],
        ["ready"],
        ["observe"],
        ["emergency"],
    ):
        return 2
    preflight()
    if args[0] in ("health", "ready"):
        return 0 if healthy(DATABASE, args == ["ready"]) else 1
    if args[0] in ("volume-init", "volume-check"):
        print("Non-secret storage probe", probe(MOUNT, args == ["volume-init"]))
        return 0
    if args == ["emergency"]:
        require(DATABASE.is_file(), "Missing observer")
        from main import Journal, operator

        j = Journal(DATABASE, "forward")
        try:
            require(j.get("observer") == "1", "Wrong journal")
            operator(j, "emergency")
        finally:
            j.close()
        return 0
    from cloud_entry import validate_runtime

    validate_runtime()
    observe()
    return 0


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    os.umask(0o077)
    # Resolve deployment data paths before importing modules with local path defaults.
    policy.BASE = MOUNT
    try:
        raise SystemExit(execute(sys.argv[1:]))
    except Exception:
        print(
            "Paper service unavailable. Check configuration, single-writer storage and health.",
            file=sys.stderr,
        )
        raise SystemExit(1) from None
