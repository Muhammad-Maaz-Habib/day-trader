"""Deployment boundaries and cross-platform value types. No credential lookup."""

from __future__ import annotations

import datetime as dt
import json
import math
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
BASE = HERE.parent
ROOT = BASE
SKILLS = ROOT / "skills"
NY = ZoneInfo("America/New_York")
UTC = dt.UTC
PAPER = "https://paper-api.alpaca.markets"
VERSION = "orb15-mid-1r-v1"
BUDGET = 5000


def observer_only(journal):
    # The container adds a root-owned marker, independent of runtime secrets.
    return (ROOT / ".observer-only").is_file() or getattr(journal, "observer_only", False) is True


# Unapproved legacy paths and the CLI fail closed. Only the panel can arm
# the account-bound paper transport. There is no live configuration.
class SafetyError(Exception):
    pass


class Disconnected(SafetyError):
    pass


def require(ok, reason):
    if not ok:
        raise SafetyError(reason)


def connection_release():
    raise Disconnected("Use the verified paper profile and the local approval panel.")


def utcnow():
    return dt.datetime.now(UTC)


def eastern(t):
    require(isinstance(t, dt.datetime) and t.tzinfo is not None, "Timezone required")
    return t.astimezone(NY)


def naive(t):
    return eastern(t).astimezone(UTC).replace(tzinfo=None)


def day(t):
    return eastern(t).date().isoformat()


def parse_time(x):
    value = x if isinstance(x, dt.datetime) else dt.datetime.fromisoformat(str(x))
    require(value.tzinfo is not None, "Ambiguous timestamp")
    return value.astimezone(UTC)


def fresh(at, now, limit):
    return 0 <= (parse_time(now) - parse_time(at)).total_seconds() <= limit


def number(n):
    require(not isinstance(n, bool) and math.isfinite(float(n)), "Non-finite value")
    return float(n)


def whole(n):
    x = Decimal(str(n))
    require(x.is_finite() and x == x.to_integral_value() and x >= 0, "Invalid whole share quantity")
    return int(x)


def config():
    # Forward independent upper bounds. Tighter settings are not loosened.
    path = ROOT / "config" / "strategy.json"
    src = json.loads(path.read_text(encoding="utf-8-sig"))
    cfg = {
        k: src[k]
        for k in (
            "budget",
            "cash_buffer_pct",
            "max_position_pct",
            "max_order_usd",
            "min_order_usd",
            "max_loss_per_trade_usd",
            "max_daily_loss_usd",
            "max_trades_per_day",
            "max_orders_per_day",
            "min_reward_risk",
            "require_stop",
            "no_entries_before",
            "no_entries_after",
            "flat_by",
            "fractional",
            "broker",
            "paper",
            "blocked",
            "allow_options",
            "allow_margin",
            "allow_short",
            "pdt_guard",
        )
    }
    require(
        cfg["paper"] is True and cfg["broker"] == "local-paper" and cfg["require_stop"] is True,
        "Invalid strategy settings",
    )
    require(
        all(
            cfg[k] is False for k in ("fractional", "allow_options", "allow_margin", "allow_short")
        ),
        "Long-only controls required",
    )
    for key, cap in [
        ("budget", 5000),
        ("max_order_usd", 4000),
        ("max_position_pct", 75),
        ("max_loss_per_trade_usd", 50),
        ("max_daily_loss_usd", 150),
        ("max_trades_per_day", 3),
        ("max_orders_per_day", 10),
    ]:
        require(type(cfg[key]) in (float, int) and 0 < number(cfg[key]) <= cap, "Unsafe risk cap")
    require(
        type(cfg["max_trades_per_day"]) is int and type(cfg["max_orders_per_day"]) is int,
        "Invalid counts",
    )
    require(
        10 <= number(cfg["cash_buffer_pct"]) < 100
        and number(cfg["min_reward_risk"]) >= 1
        and number(cfg["min_order_usd"]) >= 5,
        "Invalid minimums",
    )
    require(
        isinstance(cfg["blocked"], list) and type(cfg["pdt_guard"]) is bool, "Invalid restrictions"
    )
    before, after, flat = [
        dt.time.fromisoformat(cfg[k]) for k in ("no_entries_before", "no_entries_after", "flat_by")
    ]
    require(
        dt.time(9, 45) <= before < after <= dt.time(15, 30) and after < flat <= dt.time(15, 55),
        "Invalid trading window",
    )
    return cfg


@dataclass(frozen=True)
class Order:
    oid: str
    client: str
    symbol: str
    side: str
    status: str
    qty: int
    filled: int
    avg: float
    updated: dt.datetime
    kind: str
    parent: str = ""
    stop: float = 0
    limit: float = 0

    @property
    def open(self):
        return self.status not in ("filled", "canceled", "expired", "rejected", "replaced")

    @property
    def active(self):
        return self.status in ("new", "accepted", "partially_filled", "accepted_for_bidding")


@dataclass(frozen=True)
class Snapshot:
    now: dt.datetime
    opens: dt.datetime | None
    closes: dt.datetime | None
    is_open: bool
    cash: float
    equity: float
    positions: dict
    orders: tuple[Order, ...]
    account: str

    @property
    def session(self):
        return bool(
            self.is_open
            and self.opens
            and self.closes
            and day(self.opens) == day(self.now) == day(self.closes)
            and self.opens <= self.now < self.closes
        )

    def flat_by(self, cfg):
        return min(
            self.closes - dt.timedelta(minutes=5),
            eastern(self.now).replace(
                hour=int(cfg["flat_by"][:2]),
                minute=int(cfg["flat_by"][3:5]),
                second=0,
                microsecond=0,
            ),
        )
