"""Offline setup review only. Exercises no trading operation and never creates an SDK client."""

import datetime as dt
import io
import os
import pickle
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from decimal import Decimal
from unittest.mock import MagicMock, patch

import main
import paper_check as check
import paper_setup as ui
import paper_verify as verify
import policy


class MockFields:
    def __init__(self):
        self.first = check.ID_MARK
        self.second = check.SECRET_MARK
        self.reads = 0
        self.cleared = False

    def read_id(self):
        self.reads += 1
        return self.first

    def read_secret(self):
        self.reads += 1
        return self.second

    def clear(self):
        self.first = self.second = None
        self.cleared = True


class Locked(unittest.TestCase):
    def test_gate_precedes_every_private_read(self):
        fields = MockFields()
        with self.assertRaises(policy.Disconnected):
            verify.OneCheck().take_fields(fields)
        self.assertEqual(fields.reads, 0)
        with self.assertRaises(policy.Disconnected):
            ui.MaskedInputs(None, private=True)
        with self.assertRaises(policy.Disconnected):
            check.verify_account()
        with self.assertRaises(policy.Disconnected):
            policy.connection_release()

    def test_cli_verify_never_opens_journal_or_engine(self):
        with (
            patch.object(main, "Journal") as db,
            patch.object(main, "host") as host,
            patch.object(sys, "argv", ["main.py", "verify"]),
            redirect_stderr(io.StringIO()) as err,
        ):
            self.assertEqual(main.main(), 2)
            self.assertIn("locked", err.getvalue())
            db.assert_not_called()
            host.assert_not_called()

    def test_cli_invalid_arguments_are_not_echoed(self):
        with (
            patch.object(sys, "argv", ["main.py", "verify", "UNTRUSTED_ARGUMENT"]),
            redirect_stderr(io.StringIO()) as err,
            self.assertRaises(SystemExit),
        ):
            main.main()
        self.assertNotIn("UNTRUSTED_ARGUMENT", err.getvalue())
        with patch.object(sys, "argv", ["paper_setup.py", "UNTRUSTED_ARGUMENT"]):
            self.assertEqual(ui.main(), 2)

    def test_cli_launch_has_no_private_arguments_or_worker(self):
        with (
            patch.object(main, "Journal") as db,
            patch.object(main, "host") as host,
            patch.object(sys, "argv", ["main.py", "setup"]),
            patch.object(main.subprocess, "Popen") as launch,
            patch.object(main.Path, "is_file", return_value=True),
        ):
            self.assertEqual(main.main(), 0)
            launch.assert_called_once()
            command = launch.call_args.args[0]
            self.assertEqual(command[0], str(policy.BASE / "reader" / "Scripts" / "pythonw.exe"))
            self.assertEqual(
                command[1:], ["-I", "-B", "-X", "utf8", str(policy.HERE / "paper_setup.py")]
            )
            opts = launch.call_args.kwargs
            if os.name == "nt":
                self.assertTrue(
                    set(opts["env"]).issubset(
                        {"SystemRoot", "WINDIR", "TEMP", "TMP", "USERPROFILE", "LOCALAPPDATA"}
                    )
                )
            self.assertTrue(opts["close_fds"])
            self.assertTrue(
                all(opts[k] == main.subprocess.DEVNULL for k in ["stdin", "stdout", "stderr"])
            )
            db.assert_not_called()
            host.assert_not_called()

    def test_new_window_imports_no_trading_client(self):
        self.assertFalse(any(k == "alpaca" or k.startswith("alpaca.") for k in sys.modules))
        self.assertNotIn("alpaca_link", sys.modules)

    def test_read_scope_is_exact(self):
        d = check.DEMO_TIME.date()
        for path in (check.ACCOUNT, check.POSITIONS, check.HISTORY, check.CLOCK, check.calendar(d)):
            check.check_request("GET", check.HOST + path, d)
        for verb in ("POST", "PATCH", "PUT", "DELETE", "HEAD", "get", "OPTIONS"):
            with self.subTest(method=verb), self.assertRaises(policy.SafetyError):
                check.check_request(verb, check.HOST + check.ACCOUNT, d)

    def test_deny_arbitrary_paths_origins_and_query_changes(self):
        h = check.HOST
        d = check.DEMO_TIME.date()
        for url in (
            h.replace("https", "http") + check.ACCOUNT,
            "https://api.alpaca.markets/v2/account",
            h + ".invalid/v2/account",
            h + ":443/v2/account",
            h + "@example.invalid/v2/account",
            h + "/v2/orders",
            h + check.HISTORY + "&limit=500",
            h + "/v2/orders/1",
            h + "/v2/account#x",
            h + "/v2/orders/../account",
            h + "/v2/account?x=1",
            h + check.calendar(d + dt.timedelta(days=1)),
            h + "/v2/account/configurations",
        ):
            with self.assertRaises(policy.SafetyError):
                check.check_request("GET", url, d)


class Workflow(unittest.TestCase):
    def setUp(self):
        self.seconds = 0
        self.flow = check.Rehearsal(lambda: self.seconds)
        self.fields = MockFields()
        self.wire = check.MockReadOnly("Success")

    def run_once(self):
        self.flow.stage()
        return self.flow.check(self.fields, self.wire)

    def test_empty_rehearsal_has_no_reads(self):
        result = self.flow.check(self.fields, self.wire)
        self.assertFalse(result.verified)
        self.assertEqual(self.fields.reads, 0)
        self.assertEqual(self.wire.requests, [])

    def test_cancel_before_read(self):
        self.flow.stage()
        self.flow.forget(self.fields)
        self.assertTrue(self.fields.cleared)
        self.assertIsNone(self.flow.check(self.fields, self.wire).summary)
        self.assertEqual(self.fields.reads, 0)

    def test_hard_expiry_even_when_timer_does_not_run(self):
        self.flow.stage()
        self.seconds = check.TIMEOUT
        self.assertIsNone(self.flow.check(self.fields, self.wire).summary)
        self.assertTrue(self.fields.cleared)
        self.assertEqual(self.fields.reads, 0)
        self.assertFalse(self.wire.requests)

    def test_one_attempt_only(self):
        result = self.run_once()
        self.assertIsNotNone(result.summary)
        self.assertFalse(result.verified)
        self.assertTrue(self.fields.cleared and self.wire.closed)
        second = check.MockReadOnly("Success")
        self.assertIsNone(self.flow.check(MockFields(), second).summary)
        self.assertFalse(second.requests)

    def test_pair_cannot_be_printed_or_pickled(self):
        pair = check.Pair(self.fields)
        self.assertEqual(repr(pair), "<private input withheld>")
        self.assertEqual(str(pair), repr(pair))
        with self.assertRaises(TypeError):
            pickle.dumps(pair)
        self.assertTrue(self.fields.cleared)
        self.assertTrue(pair.demo_only())
        pair.drop()
        self.assertFalse(pair.demo_only())

    def test_reject_missing_malformed_or_nonmarker_input(self):
        for invalid in ("", None, "  ", "\x00", "\n", "." * 513, "wrong input", "?", False):
            self.setUp()
            self.fields.first = invalid
            result = self.run_once()
            self.assertIsNone(result.summary)
            self.assertTrue(self.fields.cleared and self.wire.closed)
            self.assertFalse(self.wire.requests)
        self.setUp()
        self.fields.second = ""
        self.assertIsNone(self.run_once().summary)
        self.assertTrue(self.fields.cleared)

    def test_refuse_injected_client_before_read(self):
        raw = MagicMock()
        self.flow.stage()
        self.assertIsNone(self.flow.check(self.fields, raw).summary)
        self.assertEqual(self.fields.reads, 0)
        self.assertFalse(raw.mock_calls)

    def test_success_is_mock_only_and_get_only(self):
        result = self.run_once()
        self.assertFalse(result.verified)
        self.assertEqual(result.summary.cash, Decimal("5000.00"))
        self.assertEqual((result.summary.positions, result.summary.recent_orders), (0, 0))
        self.assertEqual(
            self.wire.requests,
            [
                ("GET", "/v2/account"),
                ("GET", "/v2/positions"),
                ("GET", "/v2/orders?status=all&limit=20&direction=desc&nested=true"),
                ("GET", "/v2/clock"),
                ("GET", "/v2/calendar?start=2026-10-19&end=2026-10-19"),
            ],
        )
        self.assertTrue(self.wire.closed)
        self.assertIsNone(self.flow.deadline)
        self.assertFalse(hasattr(self.wire, "submit"))
        self.assertFalse(hasattr(self.wire, "cancel"))

    def test_errors_do_not_retry_or_leave_state(self):
        for scenario in (
            "Access denied",
            "Rate limited",
            "Timeout",
            "Redirect",
            "Invalid reply",
            "Stale clock",
        ):
            with self.subTest(scenario=scenario):
                self.fields = MockFields()
                self.wire = check.MockReadOnly(scenario)
                result = self.run_once()
                self.assertFalse(result.verified)
                self.assertIsNone(result.summary)
                self.assertTrue(self.fields.cleared and self.wire.closed)
                self.assertIsNone(self.flow.deadline)
                if scenario not in ("Invalid reply", "Stale clock"):
                    self.assertEqual(len(self.wire.requests), 1)

    def test_restricted_account_never_authorizes(self):
        self.wire = check.MockReadOnly("Restricted account")
        result = self.run_once()
        self.assertTrue(result.summary.restricted)
        self.assertFalse(result.verified)

    def test_sanitized_failures(self):
        for target, method in [(self.fields, "read_secret"), (self.wire, "get")]:
            self.fields = MockFields() if method == "get" else target
            self.wire = check.MockReadOnly("Success") if method == "read_secret" else target
            with (
                patch.object(target, method, side_effect=ValueError("UNTRUSTED_MESSAGE")),
                redirect_stderr(io.StringIO()) as err,
                redirect_stdout(io.StringIO()) as out,
            ):
                result = self.run_once()
            self.assertIsNone(result.summary)
            self.assertNotIn("UNTRUSTED_MESSAGE", str(result))
            self.assertEqual(err.getvalue() + out.getvalue(), "")
            self.assertTrue(self.fields.cleared)


class Replies(unittest.TestCase):
    def setUp(self):
        self.now = check.DEMO_TIME
        self.account = {
            "currency": "USD",
            "cash": "100.50",
            "equity": "120",
            "status": "ACTIVE",
            "trading_blocked": False,
            "trade_suspended_by_user": False,
            "account_blocked": False,
            "id": "DO_NOT_EXPOSE",
        }
        self.clock = {"timestamp": self.now.isoformat(), "is_open": True}
        self.calendar = [{"date": "2026-10-19", "open": "09:30", "close": "16:00"}]

    def summary(self, **changes):
        args = {
            "account": self.account,
            "positions": [{"symbol": "DO_NOT_EXPOSE"}],
            "history": [{"status": "filled", "id": "DO_NOT_EXPOSE"}],
            "clock": self.clock,
            "dates": self.calendar,
            "now": self.now,
        }
        return check.summarize(**(args | changes))

    def test_returns_totals_only(self):
        result = self.summary()
        self.assertEqual((result.positions, result.recent_orders), (1, 1))
        self.assertFalse(hasattr(result, "id"))
        self.assertFalse(hasattr(result, "orders"))
        self.assertNotIn("DO_NOT_EXPOSE", repr(result))

    def test_bad_amounts_or_status(self):
        for field, value in (
            ("cash", "NaN"),
            ("equity", "inf"),
            ("cash", True),
            ("cash", "1e9"),
            ("currency", "EUR"),
            ("account_blocked", None),
            ("status", "CLOSED"),
        ):
            with self.assertRaises(policy.SafetyError):
                self.summary(account=self.account | {field: value})

    def test_limit_and_types(self):
        for data in (
            {"positions": [{}]},
            {"history": [{"status": "new"}] * 21},
            {"history": [None]},
            {"clock": self.clock | {"is_open": 1}},
            {"dates": []},
        ):
            with self.assertRaises(policy.SafetyError):
                self.summary(**data)

    def test_holiday_is_a_valid_read(self):
        result = self.summary(clock=self.clock | {"is_open": False}, dates=[])
        self.assertFalse(result.market_open)

    def test_read_only_clock_bounds_do_not_change_trading_freshness(self):
        for micros in (-15_000_000, 0, 1, 1000, 1_999_999, 2_000_000):
            with self.subTest(micros=micros):
                stamp = self.now + dt.timedelta(microseconds=micros)
                clock = self.clock | {"timestamp": stamp.astimezone(policy.NY).isoformat()}
                self.assertTrue(self.summary(clock=clock).market_open)
                if micros > 0:
                    self.assertFalse(policy.fresh(stamp, self.now, 15))
        with self.assertRaises(policy.Disconnected):
            policy.connection_release()

    def test_small_clock_lead_cannot_cross_new_york_midnight(self):
        near_midnight = dt.datetime(2026, 10, 19, 23, 59, 59, tzinfo=policy.NY)
        clock = {
            "is_open": False,
            "timestamp": (near_midnight + dt.timedelta(seconds=1)).isoformat(),
        }
        with self.assertRaises(check.InvalidResponse) as caught:
            self.summary(now=near_midnight, clock=clock, dates=[])
        self.assertIs(caught.exception.issue, check.Issue.CLOCK_DATE)

    def test_reject_excess_clock_lead_and_wrong_calendar(self):
        with self.assertRaises(policy.SafetyError):
            self.summary(now=self.now - dt.timedelta(seconds=2, microseconds=1))
        self.calendar[0]["date"] = "2026-10-20"
        with self.assertRaises(policy.SafetyError):
            self.summary()


class Screen(unittest.TestCase):
    def setUp(self):
        self.root = ui.tk.Tk()
        self.root.withdraw()
        self.win = ui.ReviewWindow(self.root)
        self.root.update_idletasks()
        self.addCleanup(self.win.close)

    def assert_locked(self):
        self.assertFalse(hasattr(self.win, "dialog"))
        self.assertFalse(hasattr(self.win, "verify_button"))
        for item in self.win.fields.entries:
            self.assertEqual(str(item.cget("state")), "disabled")
            self.assertEqual(str(item.cget("show")), "●")
            self.assertEqual(int(item.cget("exportselection")), 0)

    def test_noneditable_before_and_after_rehearsal(self):
        self.assert_locked()
        self.win.stage_button.invoke()
        self.assert_locked()
        self.win.run_button.invoke()
        self.assert_locked()
        self.assertIn("MOCK ONLY", self.win.output.cget("text"))
        self.assertIn("Five mock reads", self.win.output.cget("text"))
        self.assertTrue(all(item.get() == "" for item in self.win.fields.entries))
        self.assertTrue(self.win.run_button.instate(["disabled"]))

    def test_forget_and_timeout(self):
        self.win.stage_button.invoke()
        self.assertIsNotNone(self.win.timer)
        self.win.forget_button.invoke()
        self.assertIsNone(self.win.timer)
        self.assertIsNone(self.win.flow.deadline)
        self.win.stage_button.invoke()
        self.root.after_cancel(self.win.timer)
        self.win.expire()
        self.assertTrue(all(item.get() == "" for item in self.win.fields.entries))
        self.assertIsNone(self.win.timer)
        self.assert_locked()

    def test_no_unredacted_ui_failure(self):
        self.win.stage_button.invoke()
        self.win.on_error(ValueError, ValueError("UNTRUSTED_MESSAGE"), None)
        self.assertNotIn("UNTRUSTED_MESSAGE", self.win.output.cget("text"))
        self.assertTrue(all(item.get() == "" for item in self.win.fields.entries))
        self.assert_locked()

    def test_all_scenarios_are_isolated(self):
        for idx, scenario in enumerate(check.SCENARIOS):
            self.win.scenario.current(idx)
            self.win.stage_button.invoke()
            self.win.run_button.invoke()
            body = self.win.output.cget("text")
            self.assertIn("Real account unverified", body)
            self.assertEqual(
                "Fictional cash" in body, scenario in ("Success", "Restricted account")
            )
            self.assertTrue(self.win.wire.closed)
            self.assert_locked()

    def test_guide_is_local(self):
        guide = self.win.guide()
        self.root.update_idletasks()
        self.assertTrue(guide.winfo_exists())
        guide.destroy()

    def test_local_report_opens_and_stays_locked(self):
        report = self.win.report()
        self.root.update_idletasks()
        self.assertTrue(report.winfo_exists())
        self.assert_locked()
        report.destroy()

    def test_close_clears_unused_markers_and_timer(self):
        self.win.stage_button.invoke()
        fields = self.win.fields
        with patch.object(self.root, "destroy") as closed:
            self.win.close()
            closed.assert_called_once()
        self.assertIsNone(self.win.timer)
        self.assertIsNone(self.win.flow.deadline)
        self.assertTrue(all(marker.get() == "" for marker in fields.markers))


class Integration(unittest.TestCase):
    def test_panel_launch_is_separate_and_trading_stays_disabled(self):
        def exercise(root):
            root.withdraw()
            root.update_idletasks()

            def children(item):
                for w in item.winfo_children():
                    yield w
                    yield from children(w)

            buttons = {w.cget("text"): w for w in children(root) if w.winfo_class() == "TButton"}
            buttons["Paper account setup"].invoke()
            self.assertTrue(buttons["Enable autonomous paper"].instate(["disabled"]))
            root.destroy()

        journal = MagicMock()
        journal.report.return_value = {"trades": 0}
        with (
            patch.object(ui.tk.Tk, "mainloop", exercise),
            patch.object(
                main,
                "status",
                return_value={
                    "worker": "stopped",
                    "mode": "off",
                    "emergency": False,
                    "state": "offline",
                },
            ),
            patch.object(main, "open_setup_review") as launch,
            patch.object(main, "operator") as action,
        ):
            main.panel(journal)
            launch.assert_called_once_with()
            journal.set.assert_not_called()
            journal.event.assert_not_called()
            action.assert_not_called()
