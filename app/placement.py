"""Machine placement guard shared by both hosts. No key transfer or network."""

import json, re, sys, os
from pathlib import Path
from policy import require, Disconnected, BASE, utcnow, fresh
from journal import stamp


def location(j):
    if j.scope != "forward":
        return
    if j.get("cloud_lock"):
        raise Disconnected("Windows worker locked for cloud handoff")
    if j.get("oci_deployment"):
        require(
            sys.platform == "linux" and j.get("oci_deployment") == machine_id(),
            "Cloud host mismatch",
        )


def machine_id():
    return Path("/etc/daytrader/instance").read_text(encoding="ascii").strip()


def migration_record(j, deployment):
    require(
        j.scope == "forward" and re.fullmatch("[a-f0-9]{32}", deployment), "Invalid destination"
    )
    require(
        j.get("worker") == "stopped" and j.get("shutdown") == "1", "Stop the local worker first"
    )
    require(
        j.get("mode", "off") == "off" and j.get("armed") != "1" and j.get("emergency") != "1",
        "Local automation not clear",
    )
    require(
        j.get("verified_at")
        and fresh(j.get("verified_at"), utcnow(), 150)
        and j.get("verified_version") == j.get("profile_version"),
        "Need recent local read",
    )
    require(not j.get("cloud_lock") and not j.get("oci_deployment"), "Already assigned")
    require(
        not j.holdings()
        and not any(
            a["status"] not in ("filled", "rejected", "expired", "canceled") for a in j.intents()
        ),
        "Unresolved journal",
    )
    s = j.db.execute("SELECT * FROM snapshots ORDER BY at DESC LIMIT 1").fetchone()
    require(
        s
        and not json.loads(s["positions"])
        and s["open_orders"] == 0
        and fresh(s["at"], utcnow(), 150),
        "Account not confirmed flat",
    )
    account = j.get("account_binding")
    require(re.fullmatch("[a-f0-9]{64}", account), "Paper identity missing")
    with j.db:
        j.db.executemany(
            "INSERT OR REPLACE INTO settings VALUES(?,?)",
            [
                ("cloud_lock", deployment),
                ("validated", "0"),
                ("data_ready", "0"),
                ("result", "This PC is locked for an OCI handoff"),
            ],
        )
    return {"deployment": deployment, "binding": account, "at": stamp(utcnow())}


def export_flat(j, deployment, destination):
    # Caller must hold the Windows singleton for this entire operation.
    import sqlite3

    require(os.name == "nt" and not destination.exists(), "Unsafe handoff path")
    record = migration_record(j, deployment)
    target = sqlite3.connect(destination)
    try:
        j.db.backup(target)
        with target:
            target.execute(
                "DELETE FROM settings WHERE k NOT IN ('scope','account_binding','cancel_trial')"
            )
            target.executemany(
                "INSERT INTO settings VALUES(?,?)",
                [
                    ("oci_deployment", deployment),
                    ("mode", "off"),
                    ("armed", "0"),
                    ("worker", "stopped"),
                    ("handoff", record["at"]),
                ],
            )
        require(target.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "Invalid journal")
        target.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        target.execute("VACUUM")
    finally:
        target.close()


if __name__ == "__main__":
    from main import singleton, DATA
    from journal import Journal

    require(
        len(sys.argv) == 3 and sys.argv[1] == "transfer" and os.name == "nt", "Windows handoff only"
    )
    with singleton(DATA):
        j = Journal(DATA / "forward.sqlite3", "forward")
        try:
            export_flat(j, sys.argv[2], DATA / "handoff.sqlite3")
        finally:
            j.close()
