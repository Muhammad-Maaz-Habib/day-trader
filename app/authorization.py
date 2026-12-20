"""Persistent approval bound to one paper account. No live, CLI or automatic activation."""

import datetime as dt
import json
from decimal import Decimal

from policy import (
    Disconnected,
    config,
    connection_release,
    day,
    eastern,
    fresh,
    require,
    utcnow,
    whole,
)


def permit(db, confirmed, trial=False):
    from placement import location

    location(db)
    from policy import observer_only

    require(not observer_only(db), "Cloud observation cannot authorize trading")
    # The single caller in normal operation is the panel's explicit confirmation.
    require(confirmed is True and db.scope == "forward", "Interactive confirmation required")
    config()
    with db.db:
        db.db.execute("BEGIN IMMEDIATE")
        account = db.get("account_binding")
        require(
            len(account) == 64
            and db.get("emergency") != "1"
            and db.get("mode", "off") in ("off", "paused"),
            "No cleared account",
        )
        require(
            db.get("worker") == "running"
            and db.get("heartbeat")
            and fresh(db.get("heartbeat"), utcnow(), 45)
            and db.get("shutdown") != "1"
            and db.get("validated") == "1"
            and db.get("data_ready") == "1"
            and db.get("verified_at")
            and fresh(db.get("verified_at"), utcnow(), 80)
            and db.get("profile_version")
            and db.get("verified_version") == db.get("profile_version"),
            "Worker preflight required",
        )
        if trial:
            require(
                db.get("market") == "open"
                and db.get("mode", "off") == "off"
                and not db.holdings()
                and all(
                    r["status"] in ("expired", "rejected", "canceled", "filled")
                    for r in db.intents()
                ),
                "Flat open session required",
            )
        for name, value in [
            ("one_shot", "1" if trial else "0"),
            ("one_shot_at", utcnow().isoformat() if trial else ""),
            ("one_shot_count", str(sum(r["side"] == "buy" for r in db.intents()))),
            ("approved_account", account),
            ("approved_version", db.get("profile_version")),
            ("armed", "1"),
            ("mode", "active"),
        ]:
            db.db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (name, value))
    db.event("operator", "supervised trial approved" if trial else "paper automation enabled")


def disarm_flat(db):
    require(
        not db.holdings()
        and not any(
            x["status"] not in ("expired", "filled", "canceled", "rejected") for x in db.intents()
        ),
        "Reconcile first",
    )
    with db.db:
        db.db.executemany(
            "INSERT OR REPLACE INTO settings VALUES(?,?)",
            [("mode", "off"), ("armed", "0"), ("approved_account", ""), ("approved_version", "")],
        )


class PaperGate:
    def __init__(self, journal, account, version):
        if journal.scope != "forward" or not account or not version:
            connection_release()
        self.j = journal
        self.account = account
        self.version = version
        self.ticket = None
        self.dispatched = False

    def connected(self):
        from placement import location

        location(self.j)
        if (
            self.j.get("profile_version") != self.version
            or self.j.get("account_binding", self.account) != self.account
        ):
            raise Disconnected("Paper identity changed")

    def authorized(self, entry=False):
        self.connected()
        j = self.j
        from policy import observer_only

        require(not observer_only(j), "Cloud order traffic disabled")
        require(
            j.get("armed") == "1"
            and j.get("approved_account") == self.account
            and j.get("account_binding") == self.account
            and j.get("approved_version") == self.version
            and j.get("mode") in ("active", "paused", "stopping"),
            "Paper approval missing",
        )
        if entry:
            require(
                j.get("mode") == "active"
                and j.get("emergency") != "1"
                and j.get("validated") == "1"
                and j.get("data_ready") == "1"
                and j.get("shutdown") != "1",
                "New entries disabled",
            )

    def prepare(self, method, order, snapshot):
        self.ticket = None
        require(
            snapshot.session and snapshot.account == self.account, "Not the approved paper session"
        )
        self.authorized(method == "POST" and order.get("side") == "buy")
        self.ticket = (method, order, snapshot)

    def consume(self, method, path, body):
        ticket, self.ticket = self.ticket, None
        require(ticket and ticket[0] == method, "Unapproved broker operation")
        _, approved, s = ticket
        now = utcnow()
        require(s.session and fresh(s.now, now, 15) and now < s.closes, "Stale paper authority")
        self.authorized()
        if method == "DELETE":
            require(
                path == "/v2/orders/" + approved
                and approved in self.j.owned()
                and any(o.open and o.oid == approved for o in s.orders),
                "Unowned cancellation",
            )
            return
        require(method == "POST" and path == "/v2/orders", "Unsupported operation")
        payload = json.loads(body)
        require(
            payload == approved
            and not payload.get("extended_hours")
            and not payload.get("notional")
            and payload["time_in_force"] == "day",
            "Changed order",
        )
        records = self.j.intents()
        rec = next((r for r in records if r["cid"] == payload["client_order_id"]), None)
        qty = whole(payload["qty"])
        require(
            rec
            and rec["session"] == day(now)
            and rec["status"] == "uncertain"
            and not rec["broker_id"]
            and rec["side"] == payload["side"]
            and rec["symbol"] == payload["symbol"]
            and rec["qty"] == qty > 0
            and fresh(rec["created"], now, 15)
            and not any(o.open or o.client == rec["cid"] for o in s.orders),
            "Stale or duplicate intent",
        )
        if rec["side"] == "sell":
            require(
                payload["type"] == "market"
                and self.j.holdings() == s.positions == {rec["symbol"]: qty},
                "Uncovered exit",
            )
            return
        cfg = config()
        self.authorized(True)
        if self.j.get("one_shot") == "1":
            require(
                qty == 1
                and fresh(self.j.get("one_shot_at"), now, 300)
                and sum(r["side"] == "buy" for r in records)
                == int(self.j.get("one_shot_count")) + 1,
                "One order trial spent or expired",
            )
        px, stop, tp = [
            Decimal(str(v))
            for v in (
                payload["limit_price"],
                payload["stop_loss"]["stop_price"],
                payload["take_profit"]["limit_price"],
            )
        ]
        require(
            rec["side"] == "buy"
            and payload["type"] == "limit"
            and payload["order_class"] == "bracket"
            and not s.positions
            and not self.j.holdings()
            and rec["symbol"] not in cfg["blocked"]
            and float(px) == rec["reference"]
            and float(stop) == rec["stop"]
            and float(tp) == rec["target"]
            and 0 < stop < px < tp
            and (tp - px) >= (px - stop) * Decimal(str(cfg["min_reward_risk"])),
            "Paper bracket mismatch",
        )
        trades = [r for r in records if r["session"] == day(now) and r["side"] == "buy"]
        planned = qty * (px - stop)
        capital = min(
            5000.0,
            cfg["budget"],
            s.cash,
            s.equity,
            cfg["budget"] + sum(t["net"] for t in self.j.trades()),
        )
        require(
            0 < planned == Decimal(str(rec["risk"])) <= cfg["max_loss_per_trade_usd"]
            and sum(Decimal(str(r["risk"])) for r in trades) <= cfg["max_daily_loss_usd"]
            and len(trades) <= cfg["max_trades_per_day"]
            and float(qty * px)
            <= min(
                cfg["max_order_usd"],
                capital * cfg["max_position_pct"] / 100,
                capital - cfg["budget"] * cfg["cash_buffer_pct"] / 100,
            ),
            "Allocation exceeded",
        )
        from market import ISSUERS

        require(
            rec["symbol"] in ISSUERS and (self.j.trades() or qty == 1),
            "Unreviewed symbol or initial size",
        )
        require(
            dt.time.fromisoformat(cfg["no_entries_before"])
            <= eastern(now).time()
            <= dt.time.fromisoformat(cfg["no_entries_after"])
            and now >= s.opens + dt.timedelta(minutes=20)
            and now <= s.closes - dt.timedelta(minutes=30),
            "Entry window ended",
        )
        self.authorized(True)
