"""Shared, transport-free scope, validation and offline rehearsal."""

from __future__ import annotations

import datetime as dt
import re
import time
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from typing import Protocol

from policy import NY, PAPER, Disconnected, SafetyError, parse_time, require


def verify_account():
    """CLI execution is always denied. Only the interactive helper can verify."""
    raise Disconnected("Use the private local window.")


HOST = "https://paper-api.alpaca.markets"
ACCOUNT = "/v2/account"
POSITIONS = "/v2/positions"
HISTORY = "/v2/orders?status=all&limit=20&direction=desc&nested=true"
CLOCK = "/v2/clock"
# One-time read-only verification only. Trading uses policy.fresh independently.
MAX_CLOCK_LEAD = dt.timedelta(seconds=2)
MAX_CLOCK_AGE = dt.timedelta(seconds=15)
TIMEOUT = 120
DEMO_TIME = dt.datetime(2026, 10, 19, 14, 15, 20, tzinfo=dt.UTC)
# Pure UI markers. Neither is a credential or a usable credential format.
ID_MARK = "----"
SECRET_MARK = "...."
SCENARIOS = (
    "Success",
    "Access denied",
    "Restricted account",
    "Timeout",
    "Stale clock",
    "Redirect",
    "Invalid reply",
    "Rate limited",
)


def calendar(date: dt.date):
    require(type(date) is dt.date, "Invalid session date")
    return f"/v2/calendar?start={date.isoformat()}&end={date.isoformat()}"


def check_request(method, url, date):
    # Compare entire canonical URLs, including queries. There is no free-form URL input.
    require(
        PAPER == HOST
        and type(method) is str
        and method == "GET"
        and type(url) is str
        and url in {HOST + path for path in (ACCOUNT, POSITIONS, HISTORY, CLOCK, calendar(date))},
        "Outside the read-only paper scope",
    )


class Inputs(Protocol):
    def read_id(self) -> str: ...
    def read_secret(self) -> str: ...
    def clear(self) -> None: ...


class Pair:
    """Temporarily own two strings. Never serialize the pair or include it in errors."""

    __slots__ = ("_first", "_second")

    def __init__(self, fields: Inputs):
        self._first = self._second = None
        try:
            self._first = fields.read_id()
            self._second = fields.read_secret()
            for item in (self._first, self._second):
                require(
                    type(item) is str
                    and 0 < len(item) <= 512
                    and item.isascii()
                    and item.isprintable()
                    and not any(c.isspace() for c in item),
                    "Invalid local input",
                )
        except Exception:
            self.drop()
            raise SafetyError("Local input unavailable") from None
        finally:
            fields.clear()

    def __repr__(self):
        return "<private input withheld>"

    def __reduce_ex__(self, protocol):
        raise TypeError("Private input cannot be serialized")

    def demo_only(self):
        return self._first == ID_MARK and self._second == SECRET_MARK

    def drop(self):
        self._first = self._second = None


@dataclass(frozen=True, slots=True, repr=False)
class Overview:
    cash: Decimal
    equity: Decimal
    positions: int
    recent_orders: int
    market_open: bool
    restricted: bool


@dataclass(frozen=True, slots=True)
class Result:
    message: str
    summary: Overview | None = None

    # This rehearsal result never constitutes broker verification.
    @property
    def verified(self):
        return False


class MockReadOnly:
    """No HTTP library, SDK client, credentials, write methods, journal or execution engine."""

    def __init__(self, scenario):
        require(scenario in SCENARIOS, "Unsupported rehearsal")
        self.scenario = scenario
        self.requests = []
        self.closed = False

    def get(self, path, pair):
        require(not self.closed and type(pair) is Pair and pair.demo_only(), "Mock input required")
        date = DEMO_TIME.astimezone(NY).date()
        check_request("GET", HOST + path, date)
        self.requests.append(("GET", path))
        if self.scenario == "Access denied":
            return 401, None
        if self.scenario == "Rate limited":
            return 429, None
        if self.scenario == "Redirect":
            return 302, None
        if self.scenario == "Timeout":
            raise TimeoutError
        now = DEMO_TIME - dt.timedelta(minutes=5) if self.scenario == "Stale clock" else DEMO_TIME
        if path == ACCOUNT:
            return 200, {
                "status": "ACTIVE",
                "currency": "USD",
                "cash": "5000.00",
                "equity": "5000.00",
                "account_blocked": False,
                "trading_blocked": self.scenario == "Restricted account",
                "trade_suspended_by_user": False,
            }
        if path == POSITIONS:
            return 200, []
        if path == HISTORY:
            return 200, {} if self.scenario == "Invalid reply" else []
        if path == CLOCK:
            return 200, {"timestamp": now.isoformat(), "is_open": True}
        return 200, [{"date": date.isoformat(), "open": "09:30", "close": "16:00"}]

    def close(self):
        self.closed = True


class Issue(Enum):
    """Only these fixed categories may cross the validation/UI boundary."""

    ACCOUNT_FORMAT = "The account reply has an unexpected format."
    ACCOUNT_STATUS = "The verifier requires an active account."
    ACCOUNT_CURRENCY = "The verifier requires a USD account."
    ACCOUNT_TRADING_FLAG = "The trading_blocked flag is missing or has the wrong type."
    ACCOUNT_BLOCK_FLAG = "The account_blocked flag is missing or has the wrong type."
    ACCOUNT_USER_FLAG = "The trade_suspended_by_user flag is missing or has the wrong type."
    ACCOUNT_AMOUNT = "The cash or equity field is missing or has an unsupported format."
    POSITIONS_FORMAT = "Expected a list of positions with symbols. An empty list is valid."
    ORDERS_FORMAT = "Expected up to 20 recent orders with statuses. An empty list is valid."
    CLOCK_FORMAT = "The market clock needs a timestamp with a time zone and an open/closed flag."
    CLOCK_AHEAD = (
        "The broker clock was over 2 seconds ahead of this PC. Check Windows time synchronization."
    )
    CLOCK_STALE = "The clock response was over 15 seconds old. Check PC time and network delay."
    CLOCK_DATE = "The PC and broker disagree on the New York date."
    CALENDAR_FORMAT = "The market calendar reply has an unexpected format."
    CALENDAR_DATE = "The calendar date differs from the broker's New York date."
    CALENDAR_HOURS = "The calendar has missing or invalid opening or closing times."
    CALENDAR_CONFLICT = (
        "The calendar hours and market clock disagree about whether the market is open."
    )


class InvalidResponse(SafetyError):
    def __init__(self, issue: Issue):
        self.issue = issue
        super().__init__("Response validation failed")


def expect(ok, issue):
    if not ok:
        raise InvalidResponse(issue)


def amount(value):
    expect(
        type(value) is str and re.fullmatch(r"-?[0-9]{1,13}(?:\.[0-9]{1,9})?", value),
        Issue.ACCOUNT_AMOUNT,
    )
    return Decimal(value)


def validate_account(account):
    expect(type(account) is dict, Issue.ACCOUNT_FORMAT)
    expect(account.get("status") == "ACTIVE", Issue.ACCOUNT_STATUS)
    expect(account.get("currency") == "USD", Issue.ACCOUNT_CURRENCY)
    flags = []
    for key, issue in (
        ("trading_blocked", Issue.ACCOUNT_TRADING_FLAG),
        ("account_blocked", Issue.ACCOUNT_BLOCK_FLAG),
        ("trade_suspended_by_user", Issue.ACCOUNT_USER_FLAG),
    ):
        flag = account.get(key)
        expect(type(flag) is bool, issue)
        flags.append(flag)
    return amount(account.get("cash")), amount(account.get("equity")), any(flags)


def validate_positions(positions):
    expect(
        type(positions) is list
        and all(
            type(p) is dict and type(p.get("symbol")) is str and p["symbol"] for p in positions
        ),
        Issue.POSITIONS_FORMAT,
    )


def validate_history(history):
    expect(
        type(history) is list
        and len(history) <= 20
        and all(type(o) is dict and type(o.get("status")) is str and o["status"] for o in history),
        Issue.ORDERS_FORMAT,
    )


def validate_clock(clock, now):
    expect(type(clock) is dict and type(clock.get("is_open")) is bool, Issue.CLOCK_FORMAT)
    try:
        broker_now = parse_time(clock.get("timestamp"))
        age = parse_time(now) - broker_now
    except (ValueError, TypeError, OverflowError, SafetyError):
        raise InvalidResponse(Issue.CLOCK_FORMAT) from None
    expect(age >= -MAX_CLOCK_LEAD, Issue.CLOCK_AHEAD)
    expect(age <= MAX_CLOCK_AGE, Issue.CLOCK_STALE)
    return broker_now.astimezone(NY)


def summarize(account, positions, history, clock, dates, now):
    # Only totals and flags survive. No raw replies, IDs or symbols are displayed.
    cash, equity, restricted = validate_account(account)
    validate_positions(positions)
    validate_history(history)
    local = validate_clock(clock, now)
    expect(local.date() == now.astimezone(NY).date(), Issue.CLOCK_DATE)
    expect(type(dates) is list and len(dates) <= 1, Issue.CALENDAR_FORMAT)
    inside = False
    if dates:
        record = dates[0]
        expect(type(record) is dict, Issue.CALENDAR_FORMAT)
        expect(record.get("date") == local.date().isoformat(), Issue.CALENDAR_DATE)
        try:
            start, end = (dt.time.fromisoformat(record.get(k)) for k in ("open", "close"))
            expect(start < end, Issue.CALENDAR_HOURS)
            inside = start <= local.time() < end
        except (ValueError, TypeError, OverflowError):
            raise InvalidResponse(Issue.CALENDAR_HOURS) from None
    expect(clock["is_open"] is inside, Issue.CALENDAR_CONFLICT)
    return Overview(
        cash,
        equity,
        len(positions),
        len(history),
        inside,
        restricted,
    )


def _read_check(wire, pair, clock):
    require(
        type(wire) is MockReadOnly and type(pair) is Pair and pair.demo_only(),
        "Mock verification only",
    )
    date = clock().astimezone(NY).date()
    data = []
    for path in (ACCOUNT, POSITIONS, HISTORY, CLOCK, calendar(date)):
        check_request("GET", HOST + path, date)
        code, body = wire.get(path, pair)
        if code in (401, 403):
            return Result("Mock access denied. No retry.")
        if code == 429:
            return Result("Mock rate limit. No retry.")
        if 300 <= code < 400:
            return Result("Mock redirect refused.")
        require(code == 200, "Mock request failed")
        data.append(body)
    summary = summarize(*data, clock())
    message = (
        "Mock account has restrictions." if summary.restricted else "Five mock reads completed."
    )
    return Result(message, summary)


class Rehearsal:
    """Map the local entry, cancel, expiry, verification and forget steps to mocks only."""

    def __init__(self, monotonic=time.monotonic):
        self.monotonic = monotonic
        self.deadline = None

    def stage(self):
        self.deadline = self.monotonic() + TIMEOUT

    def forget(self, fields):
        self.deadline = None
        fields.clear()

    def check(self, fields, wire):
        pair = None
        try:
            if self.deadline is None or self.monotonic() >= self.deadline:
                return Result("Rehearsal expired or cleared. Load mock inputs again.")
            self.deadline = None
            require(type(wire) is MockReadOnly, "Rehearsal adapter required")
            pair = Pair(fields)
            require(pair.demo_only(), "Rehearsal inputs required")
            return _read_check(wire, pair, lambda: DEMO_TIME)
        except TimeoutError:
            return Result("Mock timeout. No retry.")
        except Exception:
            # Never interpolate remote messages, widget values or exception strings.
            return Result("Mock check stopped. Invalid input or inconsistent response.")
        finally:
            if pair is not None:
                pair.drop()
            if type(wire) is MockReadOnly:
                wire.close()
            self.forget(fields)
