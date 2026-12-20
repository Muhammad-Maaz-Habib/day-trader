"""Offline integration suite. Fixtures and synthetic broker state exist only in temp directories."""

import datetime as dt
import gzip
import json
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import patch

from alpaca.trading.enums import OrderClass, OrderSide
from alpaca.trading.models import Calendar
from alpaca.trading.requests import LimitOrderRequest, MarketOrderRequest

import alpaca_link as link
import main
import strategy
from engine import Engine
from journal import Journal
from policy import (
    NY,
    PAPER,
    ROOT,
    UTC,
    VERSION,
    Disconnected,
    SafetyError,
    config,
    day,
)

T = dt.datetime(2026, 10, 19, 14, 15, 20, tzinfo=UTC)
delta = dt.timedelta
FX = ROOT / "tests" / "fixtures"


def read(p):
    return (FX / p).read_text(encoding="utf8")


TOOLS = strategy.load_tools()
CFG = config()
PLAN = json.loads(read("trader-budget/plan-tsla.json"))


def mock_candidate(t=T):
    # Test-only decision stub. These are never simulated forward results.
    return strategy.Candidate(
        "TSLA",
        PLAN.copy(),
        {"tags": [], "prior_signals": 10, "mc_R": 0.1, "historical_R": 0.1},
        PLAN["entry"],
        t,
        t - delta(seconds=20),
    )


class MockSDK:
    offline_test_double = True
    _base_url = PAPER
    _sandbox = True

    def __init__(self):
        self.now = T
        self.open = True
        self.holiday = False
        self.close_time = "16:00"
        self.account = N(
            id="test-account",
            currency="USD",
            status="ACTIVE",
            trade_suspended_by_user=False,
            account_blocked=False,
            trading_blocked=False,
            cash="100000",
            equity="100000",
        )
        self.asset = N(symbol="TSLA", asset_class="us_equity", status="active", tradable=True)
        self.orders = []
        self.positions = []
        self.submissions = []
        self.cancels = []
        self.disconnect = False
        self.delay_cancel = False
        self.lost_ack = False
        self.lookup = []
        self.hide = False
        self.reads = 0

    def get_account(self):
        self.reads += 1
        if self.disconnect:
            raise ConnectionError("mock disconnect")
        return self.account

    def get_asset(self, symbol):
        return self.asset

    def calendar(self):
        return Calendar(date=day(self.now), open="09:30", close=self.close_time)

    def get_clock(self):
        return N(
            timestamp=self.now,
            is_open=self.open,
            next_close=self.calendar().close.replace(tzinfo=NY),
        )

    def get_calendar(self, filters):
        assert filters.start == filters.end == self.now.astimezone(NY).date()
        return [] if self.holiday else [self.calendar()]

    def get_all_positions(self):
        return self.positions

    def get_orders(self, filter):
        assert filter.status.value == "all" and filter.nested and filter.limit == 500
        return [] if self.hide else self.orders

    def get_order_by_client_id(self, cid):
        self.lookup.append(cid)
        for x in self.orders:
            if x.client_order_id == cid:
                return x
        raise LookupError("mock order unavailable")

    def get_order_by_id(self, oid, filter):
        assert filter.nested
        return next(o for o in self.orders if o.id == oid)

    def row(self, oid, cid, side, kind, qty, limit=None, stop=None):
        return N(
            id=oid,
            client_order_id=cid,
            symbol="TSLA",
            asset_class="us_equity",
            side=side,
            type=kind,
            qty=str(qty),
            filled_qty="0",
            filled_avg_price=None,
            status="new",
            legs=[],
            created_at=self.now,
            submitted_at=self.now,
            updated_at=self.now,
            filled_at=None,
            limit_price=limit,
            stop_price=stop,
        )

    def submit_order(self, order_data):
        q = order_data
        self.submissions.append(q)
        x = self.row(
            "order-" + str(len(self.orders) + 1),
            q.client_order_id,
            q.side,
            q.type,
            int(q.qty),
            getattr(q, "limit_price", None),
        )
        self.orders.append(x)
        if self.lost_ack:
            raise TimeoutError("mock response lost")
        return x

    def cancel_order_by_id(self, oid):
        self.cancels.append(oid)
        for parent in self.orders:
            for x in [parent] + parent.legs:
                if x.id == oid:
                    x.updated_at = self.now
                    x.status = "pending_cancel" if self.delay_cancel else "canceled"
                    if x is not parent and not self.delay_cancel:
                        for leg in parent.legs:
                            if leg.status != "filled":
                                leg.status = "canceled"
                    return
        raise LookupError("unknown mock order")

    def position(self, n):
        self.positions = (
            [] if n == 0 else [N(symbol="TSLA", qty=str(n), side="long", asset_class="us_equity")]
        )

    def fill(self, row, n, price):
        self.now += delta(seconds=1)
        row.status = "filled" if int(row.qty) == n else "partially_filled"
        row.filled_qty = str(n)
        row.filled_avg_price = str(price)
        row.filled_at = self.now if row.status == "filled" else None
        row.updated_at = self.now

    def buy(self, n=8, protect=True, price=364.18):
        row = self.orders[0]
        self.fill(row, n, price)
        self.position(n)
        if protect and row.status == "filled":
            row.legs = [
                self.row("take", "child1", "sell", "limit", n, limit=370.04),
                self.row("stop", "child2", "sell", "stop", n, stop=358.32),
            ]

    def finish(self, idx=0, px=370.04):
        legs = self.orders[0].legs
        self.fill(legs[idx], 8, px)
        legs[1 - idx].status = "canceled"
        self.position(0)


class OfflinePaper(link.AlpacaPaper):
    test_only = True


class Feed:
    def __init__(self, sdk):
        self.sdk = sdk
        self.lag = 0
        self.price = 364.18

    def symbols(self):
        return {}

    def quote(self, sym):
        return self.price, self.sdk.now - delta(seconds=self.lag)

    def benchmark(self, date):
        return None


class Harness(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "mock.sqlite3"
        self.sdk = MockSDK()
        self.feed = Feed(self.sdk)
        self.clock = lambda: self.sdk.now
        self.restart()
        self.addCleanup(lambda: self.j.close())
        self.c = mock_candidate()

    def restart(self):
        if hasattr(self, "j"):
            self.j.close()
        self.j = Journal(self.path, "mock")
        self.b = OfflinePaper(self.sdk, self.clock)
        self.e = Engine(self.j, self.b, self.feed, TOOLS, self.clock)

    def enter(self):
        self.e.control("start")
        return self.e.submit_entry(self.c)

    def protected(self):
        self.enter()
        self.sdk.buy()
        self.assertEqual(self.e.tick(), "protected")

    def no_submit(self):
        with self.assertRaises(SafetyError):
            self.enter()
        self.assertFalse(self.sdk.submissions)


class Security(Harness):
    def test_no_connection_even_when_requested(self):
        with patch.object(link, "TradingClient") as cls:
            with self.assertRaises(Disconnected):
                link.new_connection()
            cls.assert_not_called()
        with self.assertRaises(Disconnected):
            main.operator(self.j, "enable")
        with self.assertRaises(Disconnected):
            main.host(self.j, None)
        with link.PinnedSession() as transport, self.assertRaises(Disconnected):
            transport.send(N(method="GET", url=PAPER + "/v2/clock"))
        self.assertEqual(self.e.tick(), "off")
        self.assertFalse(self.sdk.reads)

    def test_sdk_wire_lifecycle(self):
        import sdk_replay

        self.assertIn("Final status canceled", sdk_replay.lifecycle())

    def test_endpoint_allowlist(self):
        for u in (
            "/v2/account",
            "/v2/clock",
            "/v2/calendar?start=2026-10-19",
            "/v2/positions",
            "/v2/orders:by_client_order_id?client_order_id=fp-exam",
            "/v2/orders/abc",
            "/v2/assets/TSLA",
        ):
            link.allow_url(PAPER + u, "GET")
        link.allow_url(PAPER + "/v2/orders", "POST")
        for url, act in [
            ("https://api.alpaca.markets/v2/orders", "POST"),
            (PAPER + ".invalid/v2/orders", "POST"),
            (PAPER.replace("https", "http") + "/v2/orders", "POST"),
            (PAPER + "/v2/orders?x=1", "POST"),
            (PAPER + "/v2/orders", "DELETE"),
            (PAPER + "/v2/positions", "POST"),
            (PAPER + "/v2/orders/../account", "GET"),
            (PAPER + "/v2/account", "PATCH"),
        ]:
            with self.subTest(url=url), self.assertRaises(SafetyError):
                link.allow_url(url, act)

    def test_origin_and_sandbox_both_required(self):
        self.sdk._sandbox = False
        with self.assertRaises(SafetyError):
            self.b.snapshot()
        self.sdk._sandbox = True
        self.sdk._base_url = "https://example.invalid"
        with self.assertRaises(SafetyError):
            self.b.snapshot()
        self.assertEqual(self.sdk.reads, 0)

    def test_unverified_or_expired_account_cannot_post(self):
        with self.assertRaises(SafetyError):
            self.b.submit("fp-test", {})
        self.b.snapshot()
        self.sdk.now += delta(seconds=16)
        with self.assertRaises(SafetyError):
            self.b.submit("fp-test", {})

    def test_account_binding(self):
        self.e.refresh()
        self.sdk.account.id = "other-test-account"
        self.no_submit()

    def test_scope_separation(self):
        with self.assertRaises(SafetyError):
            Journal(self.path, "forward")
        forward = Journal(Path(self.tmp.name) / "separate.sqlite3", "forward")
        try:
            with self.assertRaises(Disconnected):
                Engine(forward, self.b, self.feed, TOOLS, self.clock)
            self.assertIsNone(forward.report()["net"])
            self.assertFalse(forward.intents())
        finally:
            forward.close()

    def test_mock_requires_marked_double(self):
        with self.assertRaises(SafetyError):
            Engine(self.j, object(), self.feed, TOOLS, self.clock)

    def test_stale_broker_clock(self):
        self.b.clock = lambda: self.sdk.now + delta(seconds=16)
        self.no_submit()

    def test_trading_blocked(self):
        self.sdk.account.trading_blocked = True
        self.no_submit()

    def test_disallowed_assets(self):
        for cls in ("us_option", "crypto"):
            self.sdk.asset.asset_class = cls
            self.no_submit()
        self.sdk.asset.asset_class = "us_equity"
        self.sdk.asset.tradable = False
        self.no_submit()

    def test_no_short_or_fractional_sale(self):
        for n in (1, 0.5):
            self.b.snapshot()
            with self.assertRaises(SafetyError):
                self.b.submit(
                    "fp-exam",
                    {
                        "symbol": "TSLA",
                        "qty": n,
                        "side": "sell",
                        "type": "market",
                        "time_in_force": "day",
                    },
                )
        self.sdk.position(1)
        self.sdk.positions[0].side = "short"
        self.no_submit()

    def test_foreign_position_and_unknown_order(self):
        self.sdk.position(5)
        self.no_submit()
        self.sdk.position(0)
        self.sdk.orders.append(self.sdk.row("foreign", "outside", "buy", "limit", 1, limit=10))
        self.no_submit()
        self.assertFalse(self.sdk.cancels)

    def test_block_incomplete_history(self):
        self.sdk.orders = [self.sdk.row("foreign", "outside", "buy", "limit", 1, limit=10)] * 500
        self.no_submit()

    def test_worker_is_offline(self):
        with patch.object(main, "DATA", Path(self.tmp.name)):
            main.worker(self.j, True)
            self.assertIn("Offline", self.j.get("result"))
            self.assertEqual(self.j.get("worker"), "stopped")
            self.assertFalse(self.sdk.reads)


class Trading(Harness):
    def test_paper_lifecycle_submit_status_cancel_reconcile(self):
        self.assertEqual(self.enter(), "submitted")
        req = self.sdk.submissions[0]
        self.assertIsInstance(req, LimitOrderRequest)
        self.assertEqual(
            (req.order_class, req.side, req.qty, req.extended_hours),
            (OrderClass.BRACKET, OrderSide.BUY, 8, False),
        )
        self.assertEqual(
            (req.limit_price, req.take_profit.limit_price, req.stop_loss.stop_price),
            (364.18, 370.04, 358.32),
        )
        self.assertEqual(self.e.tick(), "pending entry")
        self.assertEqual(self.j.intents()[0]["status"], "new")
        self.sdk.now += delta(seconds=61)
        self.assertEqual(self.e.tick(), "cancel requested")
        self.e.refresh()
        self.assertEqual(self.j.intents()[0]["status"], "canceled")
        self.assertEqual(self.sdk.cancels, ["order-1"])
        self.assertFalse(self.j.holdings())
        self.assertIsNone(self.j.report()["net"])

    def test_pause_cancels_entry_without_enabling(self):
        self.enter()
        self.e.control("pause")
        self.assertEqual(self.e.tick(), "cancel requested")
        self.assertEqual(self.e.tick(), "flat")
        with self.assertRaises(SafetyError):
            self.e.submit_entry(self.c)

    def test_stop_immediately_before_dispatch(self):
        original = self.j.reserve

        def stop_now(*args):
            original(*args)
            self.e.control("emergency")

        with patch.object(self.j, "reserve", stop_now):
            self.no_submit()
        self.assertEqual(self.j.intents()[0]["status"], "canceled")
        self.assertEqual(self.e.tick(), "flat")

    def test_pause_after_repeated_connection_failures(self):
        self.e.control("start")
        self.sdk.disconnect = True

        def next_tick(n):
            if self.sdk.reads >= 3:
                self.j.set("shutdown", "1")

        with (
            patch.object(main, "DATA", Path(self.tmp.name)),
            patch.object(main, "host", return_value=self.e),
            patch.object(main.time, "sleep", side_effect=next_tick),
        ):
            main.worker(self.j)
        self.assertEqual(self.e.mode(), "paused")
        self.assertFalse(self.sdk.submissions)
        self.assertNotIn("mock disconnect", self.j.get("result"))
        self.sdk.disconnect = False
        self.assertEqual(self.e.tick(), "flat")

    def test_advisory_alert_failure_during_emergency(self):
        self.protected()
        self.e.control("emergency")
        with patch.object(strategy, "signals", side_effect=ValueError):
            self.assertEqual(self.e.tick(), "cancel requested")
            self.assertEqual(self.e.tick(), "closing")

    def test_entry_partial_cancel_then_only_sell_residual(self):
        self.enter()
        self.sdk.buy(3)
        self.sdk.delay_cancel = True
        self.assertEqual(self.e.tick(), "cancel requested")
        self.assertEqual(self.e.tick(), "waiting for cancel")
        self.assertEqual(len(self.sdk.submissions), 1)
        self.sdk.orders[0].status = "canceled"
        self.assertEqual(self.e.tick(), "closing")
        q = self.sdk.submissions[-1]
        self.assertIsInstance(q, MarketOrderRequest)
        self.assertEqual((q.side, q.qty), (OrderSide.SELL, 3))
        self.sdk.fill(self.sdk.orders[-1], 2, 363)
        self.sdk.position(1)
        self.assertEqual(self.e.tick(), "pending exit")
        self.sdk.fill(self.sdk.orders[-1], 3, 362)
        self.sdk.position(0)
        self.e.refresh()
        self.assertEqual(self.j.report()["trades"], 1)
        self.assertAlmostEqual(self.j.report()["gross"], -6.54)

    def test_exit_partial_preserve_when_bracket_adjusts(self):
        self.protected()
        a, b = self.sdk.orders[0].legs
        self.sdk.fill(a, 2, 370.04)
        b.qty = "6"
        self.sdk.position(6)
        self.assertEqual(self.e.tick(), "protected")
        self.assertEqual(self.j.holdings(), {"TSLA": 6})
        self.assertFalse(self.sdk.cancels)
        self.assertIsNone(self.j.report()["net"])

    def test_exit_with_missing_market_quote(self):
        self.enter()
        self.sdk.buy(protect=False)
        self.feed.lag = 80
        self.assertEqual(self.e.tick(), "closing")
        self.assertEqual(self.sdk.submissions[-1].qty, 8)

    def test_unprotected_position_drains(self):
        self.enter()
        self.sdk.buy(protect=False)
        self.assertEqual(self.e.tick(), "closing")
        self.assertEqual(self.e.tick(), "pending exit")
        self.assertEqual(len(self.sdk.submissions), 2)

    def test_pause_holds_protection_and_stop_closes(self):
        self.protected()
        self.e.control("pause")
        self.assertEqual(self.e.tick(), "protected")
        self.e.control("stop")
        self.assertEqual(self.e.tick(), "cancel requested")
        self.assertEqual(self.e.tick(), "closing")
        self.sdk.fill(self.sdk.orders[-1], 8, 364)
        self.sdk.position(0)
        self.assertEqual(self.e.tick(), "flat")
        self.assertEqual(self.e.mode(), "off")

    def test_emergency_waits_for_cancel_and_honors_competing_fill(self):
        self.protected()
        self.e.control("emergency")
        self.sdk.delay_cancel = True
        self.assertEqual(self.e.tick(), "cancel requested")
        self.assertEqual(self.e.tick(), "waiting for cancel")
        self.sdk.finish()
        self.assertEqual(self.e.tick(), "flat")
        self.restart()
        with self.assertRaises(SafetyError):
            self.e.control("start")
        self.assertEqual(len(self.sdk.submissions), 1)
        self.assertEqual(self.e.mode(), "emergency")

    def test_unexpected_protection_does_not_count(self):
        self.protected()
        self.sdk.orders[0].legs[-1].stop_price = 300
        self.assertEqual(self.e.tick(), "cancel requested")

    def test_early_close(self):
        self.sdk.close_time = "13:00"
        self.protected()
        self.sdk.now = T.replace(hour=16, minute=55)
        self.assertEqual(self.e.tick(), "cancel requested")
        self.assertEqual(self.e.tick(), "closing")

    def test_holiday_and_calendar_conflict(self):
        self.sdk.holiday = True
        self.no_submit()
        self.sdk.open = False
        self.assertEqual(self.e.tick(), "market closed")
        self.assertFalse(self.sdk.submissions)

    def test_restrict_regular_session(self):
        self.sdk.now = T.replace(hour=13, minute=49)
        self.assertFalse(self.e.entry_window(self.e.refresh(), CFG))
        self.sdk.now = T.replace(hour=13, minute=50)
        self.assertTrue(self.e.entry_window(self.e.refresh(), CFG))
        self.sdk.now = T.replace(hour=13, minute=43)
        self.assertFalse(self.e.entry_window(self.e.refresh(), CFG))
        self.sdk.now = T.replace(hour=19, minute=31)
        self.assertFalse(self.e.entry_window(self.e.refresh(), CFG))
        self.sdk.close_time = "13:00"
        self.sdk.now = T.replace(hour=16, minute=31)
        self.assertFalse(self.e.entry_window(self.e.refresh(), CFG))

    def test_lost_ack_restart_lookup_no_duplicate(self):
        self.sdk.lost_ack = True
        with self.assertRaises(TimeoutError):
            self.enter()
        self.assertEqual(self.j.intents()[0]["status"], "uncertain")
        self.restart()
        self.sdk.hide = True
        self.assertEqual(self.e.tick(), "pending entry")
        self.assertEqual(self.sdk.lookup, [self.j.intents()[0]["cid"]])
        self.assertEqual(len(self.sdk.submissions), 1)

    def test_lost_ack_absent_never_repost(self):
        self.sdk.lost_ack = True
        with self.assertRaises(TimeoutError):
            self.enter()
        self.sdk.orders = []
        for _ in range(2):
            with self.assertRaises(LookupError):
                self.e.tick()
        self.assertEqual(len(self.sdk.submissions), 1)

    def test_connection_drop_resume(self):
        self.protected()
        self.sdk.disconnect = True
        with self.assertRaises(ConnectionError):
            self.e.tick()
        self.sdk.disconnect = False
        self.sdk.finish()
        self.e.refresh()
        self.assertEqual(self.j.report()["trades"], 1)
        self.assertEqual(len(self.sdk.submissions), 1)

    def test_same_symbol_reservation(self):
        self.enter()
        self.sdk.orders[0].status = "canceled"
        with self.assertRaises(SafetyError):
            self.enter()
        self.assertEqual(len(self.sdk.submissions), 1)
        with self.assertRaises(sqlite3.IntegrityError):
            self.j.reserve("dupe", "buy", "TSLA", T, 1, 100, 1, 99, 101, {})

    def test_daily_count_and_loss(self):
        for i in range(3):
            self.j.reserve("test-" + str(i), "buy", "ABC"[i], T, 1, 100, 10, 90, 110, {})
        with self.j.db:
            self.j.db.execute("UPDATE intents SET status='canceled'")
        self.no_submit()
        with self.j.db:
            self.j.db.execute("DELETE FROM intents WHERE symbol='A'")
            self.j.db.execute("UPDATE intents SET risk=55")
        self.no_submit()

    def test_hard_cap_even_after_incorrect_skill_pass(self):
        old = strategy.risk_check

        def faulty(*args):
            rv, wire = old(*args)
            return rv, dict(wire, qty="9")

        with patch.object(strategy, "risk_check", faulty):
            self.no_submit()

    def test_budget_and_no_margin(self):
        self.assertEqual(self.e.cash(self.e.refresh(), CFG), 5000)
        self.sdk.account.cash = "200"
        self.no_submit()
        self.sdk.account.cash = "-50"
        self.no_submit()

    def test_honor_risk_veto(self):
        with patch.object(
            TOOLS.risk,
            "check",
            return_value={"paper": True, "block": True, "results": [{"verdict": "BLOCK"}]},
        ):
            self.no_submit()

    def test_invalid_signals_never_trade(self):
        for patch_data in [
            {"quoted": T - delta(seconds=61)},
            {"triggered": T - delta(seconds=121)},
            {"evidence": dict(self.c.evidence, tags=["halt"])},
            {"evidence": dict(self.c.evidence, prior_signals=9)},
            {"evidence": dict(self.c.evidence, mc_R=-1)},
            {"price": 500},
        ]:
            self.c = replace(mock_candidate(), **patch_data)
            self.no_submit()

    def test_stale_or_future_or_chased_quote(self):
        for lag in [61, -1]:
            self.feed.lag = lag
            self.no_submit()
        self.feed.lag = 0
        self.feed.price = 380
        self.no_submit()

    def test_no_setup_does_not_force_trade(self):
        self.e.control("start")
        self.assertEqual(self.e.tick(), "no qualifying setup")
        self.assertFalse(self.sdk.submissions)

    def test_qualified_mock_runs_once_then_manages(self):
        self.e.control("start")
        with (
            patch.object(self.feed, "symbols", return_value={"TSLA": {}}),
            patch.object(strategy, "scan", return_value=["TSLA"]),
            patch.object(strategy, "analyze", return_value=self.c),
        ):
            self.assertEqual(self.e.tick(), "submitted")
            self.assertEqual(self.e.tick(), "pending entry")
        self.assertEqual(len(self.sdk.submissions), 1)


class Reporting(Harness):
    def test_fill_cost_slippage_and_idempotency(self):
        self.enter()
        self.sdk.buy(3, price=364.16)
        self.e.refresh()
        self.sdk.buy(8, price=364.17)
        self.e.refresh()
        self.sdk.finish()
        self.e.refresh()
        self.restart()
        self.e.refresh()
        rpt = self.j.report()
        self.assertEqual(self.j.db.execute("SELECT COUNT(*) FROM fills").fetchone()[0], 3)
        self.assertEqual(rpt["trades"], 1)
        self.assertAlmostEqual(rpt["gross"], (370.04 - 364.17) * 8)
        self.assertAlmostEqual(rpt["adverse_slippage"], -0.08)
        self.assertAlmostEqual(rpt["modeled_costs"], (370.04 + 364.17) * 8 / 10000)
        self.assertAlmostEqual(rpt["net"], rpt["gross"] - rpt["modeled_costs"])
        self.assertAlmostEqual(rpt["average_win"], rpt["net"])
        self.assertEqual(rpt["strategies"][VERSION]["trades"], 1)
        self.assertIsNone(rpt["sharpe"])
        self.assertIsNone(rpt["profit_factor"])
        self.assertIsNone(rpt["benchmark_return"])

    def test_daily_performance_with_paired_benchmark(self):
        self.protected()
        self.sdk.finish(1, 357)
        self.e.refresh()
        self.j.session(day(T), 102, 100, True)
        rpt = self.j.report()
        self.assertEqual(rpt["win_rate"], 0)
        self.assertAlmostEqual(rpt["benchmark_return"], 0.02)
        self.assertAlmostEqual(rpt["excess_return"], rpt["net"] / 5000 - 0.02)
        self.assertEqual(rpt["daily_net"][day(T)], rpt["net"])
        self.assertAlmostEqual(rpt["cumulative_net"][day(T)], rpt["net"])
        self.assertAlmostEqual(rpt["max_drawdown_closed"], -rpt["net"] / 5000)
        self.assertEqual(rpt["expectancy"], rpt["average_loss"])
        self.assertEqual(rpt["profit_factor"], 0)
        for i in range(1, 29):
            self.j.session(day(T + delta(days=i)), complete=True)
        self.assertIsNone(self.j.report()["sharpe"])
        self.j.session(day(T + delta(days=29)), complete=True)
        self.assertAlmostEqual(self.j.report()["sharpe"], -((252 / 30) ** 0.5))
        self.assertEqual(self.j.report()["benchmark_days"], 1)

    def test_negative_correction_is_blocked(self):
        self.protected()
        self.sdk.orders[0].filled_avg_price = "359"
        with self.assertRaises(SafetyError):
            self.e.refresh()

    def test_unobserved_session_is_not_a_flat_return(self):
        self.e.control("start")
        self.sdk.now = T.replace(hour=20)
        self.sdk.open = False
        self.assertEqual(self.e.tick(), "market closed")
        self.assertEqual(self.j.report()["complete_days"], 0)

    def test_complete_session_must_be_observed(self):
        s = self.e.refresh()
        start = s.opens.astimezone(UTC)
        for i in range(0, 390, 2):
            self.assertFalse(self.j.observed_session(replace(s, now=start + delta(minutes=i))))
        self.assertTrue(self.j.observed_session(replace(s, now=s.closes, is_open=False)))


class Skills(Harness):
    def test_installed_skill_count(self):
        self.assertEqual(len(vars(TOOLS)), 11)

    def test_news_financial_and_delayed_disclosure(self):
        rec = {
            "news_at": T,
            "facts_at": T,
            "rss": read("trader-news/yahoo-TSLA.xml"),
            "facts_symbol": "AAPL",
            "issuer_cik": 320193,
            "facts": json.loads(read("trader-analyst/companyfacts-CIK0000320193.json")),
            "disclosures": [
                {"text": read("trader-pelosi/ptr-20035143.txt"), "filed": "2026-08-21"}
            ],
        }
        # Independently exercise each parser. Only neutral synthetic copy is passed to the issuer filter.
        self.assertTrue(TOOLS.news.parse_rss(rec["rss"].encode(), "TSLA"))
        rec["rss"] = (
            "<rss><channel><item><title>AAPL offline test</title><link>https://example.invalid/</link><pubDate>Mon, 19 Oct 2026 14:00:00 GMT</pubDate></item></channel></rss>"
        )
        info = strategy.research(TOOLS, "AAPL", rec, T)
        self.assertEqual(info["headline_count"], 1)
        self.assertEqual(info["period_end"], "2026-06-27")
        with self.assertRaises(SafetyError):
            strategy.research(TOOLS, "AAPL", dict(rec, issuer_cik=123), T)
        with self.assertRaises(SafetyError):
            strategy.research(TOOLS, "AAPL", dict(rec, news_at=T - delta(hours=1)), T)

    def test_installed_scanner_entry_exit_replay_budget_risk_broker_alerts(self):
        rec = {
            "intraday": json.loads(read("trader-entry/TSLA-2026-10-19-5m.json")),
            "history": json.loads(
                gzip.decompress((FX / "trader-timemachine/TSLA-60d5m.json.gz").read_bytes())
            ),
            "quote": {"at": T.isoformat(), "price": 364.18},
        }
        s = self.e.refresh()
        self.assertIn("TSLA", strategy.scan(TOOLS, {"TSLA": rec}, T, CFG))
        with patch.object(strategy, "research", return_value={"tags": []}):
            c = strategy.analyze(TOOLS, "TSLA", rec, s, CFG)
        self.assertEqual(c.evidence["replays"], 10000)
        self.assertFalse(strategy.qualifies(c))
        o = strategy.budget(TOOLS, c, s, CFG, 5000)
        self.assertEqual(
            strategy.risk_check(TOOLS, o, s, CFG, {"orders": []}, 5000, 364.18)[0]["verdict"],
            "PASS",
        )
        self.assertEqual(strategy.signals(TOOLS, c.plan, s, 365), [])
        self.assertTrue(strategy.signals(TOOLS, c.plan, s, 370.50))
        self.assertFalse(self.sdk.submissions)

    def test_hash_mismatch_and_weakened_limits_block(self):
        other = Path(self.tmp.name)
        (other / "config").mkdir(parents=True)
        badfile = other / "config" / "strategy.json"
        import policy

        with patch.object(policy, "ROOT", other):
            for key, value in [
                ("budget", 5001),
                ("max_loss_per_trade_usd", 51),
                ("max_daily_loss_usd", 151),
                ("allow_options", True),
                ("allow_short", True),
                ("allow_margin", True),
                ("max_trades_per_day", 4),
                ("require_stop", False),
                ("paper", False),
            ]:
                badfile.write_text(json.dumps(dict(CFG, **{key: value})))
                with self.subTest(setting=key), self.assertRaises(SafetyError):
                    config()
        manifest = other / "manifest.json"
        manifest.write_text(json.dumps({"trader-scanner": {"scan.py": "changed"}}))
        with self.assertRaises(SafetyError):
            strategy.load_tools(manifest=manifest)

    def test_local_snapshot_feed(self):
        p = Path(self.tmp.name)
        f = strategy.FileFeed(p)
        with self.assertRaises(SafetyError):
            f.symbols()
        (p / "market.json").write_text(
            json.dumps({"symbols": {"TSLA": {"quote": {"at": T.isoformat(), "price": 364.18}}}})
        )
        self.assertEqual(f.quote("TSLA"), (364.18, T))
        self.assertIsNone(f.benchmark(day(T)))
        (p / "sp500.json").write_text(json.dumps({"series": "SPY", "sessions": {}}))
        with self.assertRaises(SafetyError):
            f.benchmark(day(T))
