"""Synthetic integration tests. No credential provider, socket or actual order."""

import datetime as dt
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

import alpaca_link as link
import authorization
import main
import market
import reporting
import requests
import sdk_replay
import vault
from engine import Engine
from journal import Journal, stamp
from policy import PAPER, Disconnected, SafetyError, day
from test_forward import TOOLS, Feed, T, mock_candidate


class Wire(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.db = j = Journal(self.folder / "offline.sqlite3", "forward")
        self.addCleanup(j.close)
        self.sdk = sdk_replay.SDKReplay()
        clock = lambda: self.sdk.now
        for module in (authorization, main, link):
            p = patch.object(module, "utcnow", clock)
            p.start()
            self.addCleanup(p.stop)
        self.account = hashlib.sha256(sdk_replay.ACCOUNT.encode()).hexdigest()
        for k, v in dict(
            profile_version="1",
            heartbeat=stamp(T),
            worker="running",
            data_ready="1",
            validated="1",
            verified_at=stamp(T),
            verified_version="1",
        ).items():
            j.set(k, v)
        gate = self.gate = authorization.PaperGate(j, self.account, "1")
        self.sent = []
        self.pos = []
        p = patch.object(requests.Session, "send", autospec=True, side_effect=self.fake_send)
        p.start()
        self.addCleanup(p.stop)
        self.identity = vault.PaperIdentity(self.account, "fixture", "fixture")
        b = self.b = link.new_connection(gate, self.identity)
        self.addCleanup(b.sdk._session.close)
        self.e = Engine(j, b, Feed(self.sdk), TOOLS, clock)
        self.e.refresh()

    def fake_send(self, session, request, **opts):
        self.assertFalse(session.trust_env)
        self.assertFalse(opts["allow_redirects"])
        self.assertTrue(opts["verify"])
        self.assertEqual(request.url.split("/v2/")[0], PAPER)
        method = request.method
        path = urlsplit(request.url).path[3:]
        self.sent.append((method, path))
        if method == "GET":
            obj = self.pos if path == "/positions" else self.sdk.get(path)
        elif method == "POST":
            data = json.loads(request.body)
            if data["side"] == "buy":
                obj = self.sdk.post(path, data)
            else:
                obj = dict(self.sdk.rows[0], **data)
                obj.update(
                    id="00000000-0000-4000-8000-000000000006",
                    status="new",
                    filled_qty="0",
                    filled_at=None,
                    filled_avg_price=None,
                    created_at=self.sdk.now,
                    updated_at=self.sdk.now,
                    order_class="simple",
                    limit_price=None,
                    legs=[],
                )
                self.sdk.rows.append(obj)
        elif method == "DELETE":
            obj = self.sdk.delete(path)
        else:
            raise AssertionError()
        r = requests.Response()
        r.status_code = 204 if method == "DELETE" else 200
        r._content = (
            b"" if obj is None else json.dumps(obj, default=lambda v: v.isoformat()).encode()
        )
        r.request = request
        return r

    def start(self):
        authorization.permit(self.db, True)
        self.assertEqual(self.e.submit_entry(mock_candidate()), "submitted")
        self.assertEqual(self.sdk.rows[0]["qty"], "1")

    def buy(self, protected=True):
        self.start()
        self.sdk.now += dt.timedelta(seconds=1)
        row = self.sdk.rows[0]
        row.update(
            filled_qty="1", filled_avg_price="364.18", filled_at=self.sdk.now, status="filled"
        )
        if protected:

            def child(n, kind, px, stop):
                return dict(
                    row,
                    id=f"00000000-0000-4000-8000-{n:012d}",
                    client_order_id="child" + str(n),
                    type=kind,
                    limit_price=px,
                    stop_price=stop,
                    side="sell",
                    filled_qty="0",
                    filled_avg_price=None,
                    filled_at=None,
                    status="new",
                    order_class="simple",
                )

            row["legs"] = [child(4, "limit", "370.04", None), child(5, "stop", None, "358.32")]
        self.pos = [
            dict(
                asset_id=sdk_replay.ASSET,
                symbol="TSLA",
                exchange="NASDAQ",
                asset_class="us_equity",
                avg_entry_price="364.18",
                qty="1",
                side="long",
                cost_basis="364.18",
            )
        ]

    def test_unchanged_credential_scope(self):
        self.assertNotIn("fixture", repr(self.identity))
        self.identity.clear()
        self.assertFalse(self.identity.key or self.identity.secret)
        self.db.set("profile_version", "2")
        with self.assertRaises(Disconnected):
            self.b.origin()

    def test_locked_before_gui(self):
        self.assertFalse(self.db.get("armed"))
        with self.assertRaises(SafetyError):
            self.gate.authorized()
        with self.assertRaises(Disconnected):
            main.operator(self.db, "enable")
        with self.assertRaises(Disconnected):
            self.e.control("start")
        with self.assertRaises(SafetyError):
            authorization.permit(self.db, False)
        with self.assertRaises(SafetyError):
            self.b.sdk._session.delete(PAPER + "/v2/orders/" + sdk_replay.ORDER)
        self.assertEqual({m for m, p in self.sent}, {"GET"})

    def test_cloud_read_only_even_if_the_journal_claims_approval(self):
        self.db.observer_only = True
        with self.assertRaises(SafetyError):
            authorization.permit(self.db, True)
        for key, value in {
            "armed": "1",
            "mode": "active",
            "approved_account": self.account,
            "approved_version": "1",
        }.items():
            self.db.set(key, value)
        with self.assertRaises(SafetyError):
            self.gate.authorized()
        with self.assertRaises(SafetyError):
            main.pulse(self.db, self.e)
        with patch.object(self.gate, "consume") as dispatch:
            with self.assertRaises(SafetyError):
                self.b.sdk._session.post(PAPER + "/v2/orders", json={})
            with self.assertRaises(SafetyError):
                self.b.sdk._session.delete(PAPER + "/v2/orders/" + sdk_replay.ORDER)
            dispatch.assert_not_called()
        self.assertEqual({m for m, p in self.sent}, {"GET"})

    def test_stale_preflight_or_emergency(self):
        self.db.set("emergency", "1")
        with self.assertRaises(SafetyError):
            authorization.permit(self.db, True)
        self.db.set("emergency", "0")
        self.sdk.now += dt.timedelta(seconds=81)
        with self.assertRaises(SafetyError):
            authorization.permit(self.db, True)

    def test_dispatch_emergency(self):
        authorization.permit(self.db, True)
        original = self.gate.consume

        def emergency(*args):
            main.operator(self.db, "emergency")
            original(*args)

        with patch.object(self.gate, "consume", emergency), self.assertRaises(SafetyError):
            self.e.submit_entry(mock_candidate())
        self.assertFalse(self.sdk.rows)
        self.assertEqual(self.db.intents()[0]["status"], "canceled")
        self.assertEqual(self.e.tick(), "flat")

    def test_dispatch_tamper(self):
        authorization.permit(self.db, True)
        original = self.gate.consume

        def change(method, path, body):
            data = json.loads(body)
            data["qty"] = 20
            original(method, path, json.dumps(data))

        with patch.object(self.gate, "consume", change), self.assertRaises(SafetyError):
            self.e.submit_entry(mock_candidate())
        self.assertFalse(self.sdk.rows)

    def test_order_and_cancel_through_pinned_transport(self):
        self.start()
        self.assertEqual(self.e.tick(), "cancel requested")
        self.e.refresh()
        self.assertEqual(self.db.intents()[0]["status"], "canceled")
        self.assertFalse(self.db.holdings())
        self.assertEqual(sum(m == "POST" for m, p in self.sent), 1)
        self.assertEqual(sum(m == "DELETE" for m, p in self.sent), 1)
        with self.assertRaises(SafetyError):
            self.b.sdk._session.post(PAPER + "/v2/orders", json={})

    def test_trial_limited_and_reconciled_after_restart(self):
        self.db.set("market", "open")
        authorization.permit(self.db, True, trial=True)
        self.assertEqual(self.e.submit_entry(mock_candidate()), "submitted")
        self.assertEqual(self.db.get("mode"), "stopping")
        self.db.set("mode", "active")
        self.assertEqual(self.e.tick(), "cancel requested")
        self.assertEqual(self.e.tick(), "flat")
        self.assertEqual(self.db.get("armed"), "0")
        self.assertEqual(sum(m == "POST" for m, p in self.sent), 1)

    def test_trial_expires_flat_without_signal(self):
        self.db.set("market", "open")
        authorization.permit(self.db, True, trial=True)
        self.sdk.now += dt.timedelta(seconds=301)
        self.assertEqual(self.e.tick(), "flat")
        self.assertFalse(self.sdk.rows)
        self.assertEqual(self.db.get("armed"), "0")

    def test_trial_blocked_outside_hours(self):
        self.db.set("market", "closed")
        with self.assertRaises(SafetyError):
            authorization.permit(self.db, True, trial=True)
        self.assertFalse(self.sdk.rows)

    def test_cutover_blocks_old_worker_and_permit(self):
        self.db.set("cloud_lock", "oci")
        with self.assertRaises(Disconnected):
            authorization.permit(self.db, True)
        with self.assertRaises(Disconnected):
            self.e.refresh()
        with self.assertRaises(Disconnected):
            main.host(self.db, None)
        self.assertFalse(self.sdk.rows)

    def test_fill_bracket_reconcile_and_report(self):
        self.buy()
        self.assertEqual(self.e.tick(), "protected")
        self.sdk.now += dt.timedelta(seconds=1)
        win, stop = self.sdk.rows[0]["legs"]
        win.update(
            status="filled", filled_qty="1", filled_avg_price="370.04", filled_at=self.sdk.now
        )
        stop.update(status="canceled")
        self.pos = []
        self.e.refresh()
        self.e.refresh()
        self.assertEqual(len(self.db.trades()), 1)
        self.assertFalse(self.db.holdings())
        self.assertFalse(self.e.commissioning())
        d = day(T)
        self.db.session(d, complete=True)
        reporting.publish(self.db, T + dt.timedelta(days=1), self.folder, lambda: {d: (101, 100)})
        data = json.loads((self.folder / ("PAPER-" + d + ".json")).read_text())
        self.assertAlmostEqual(data["strategy_return"], (370.04 - 364.18 - 734.22 / 10000) / 5000)
        self.assertAlmostEqual(data["sp500_return"], 0.01)
        self.assertIn("S&P 500", (self.folder / ("PAPER-" + d + ".md")).read_text())

    def test_unprotected_fill_exit_and_stop(self):
        self.buy(False)
        main.operator(self.db, "stop")
        self.assertEqual(self.e.tick(), "closing")
        sale = self.sdk.rows[-1]
        self.assertEqual(sale["side"], "sell")
        self.sdk.now += dt.timedelta(seconds=1)
        sale.update(
            filled_qty="1", filled_avg_price="364.05", status="filled", filled_at=self.sdk.now
        )
        self.pos = []
        self.e.tick()
        self.assertEqual(self.db.get("armed"), "0")
        self.assertEqual(self.db.get("mode"), "off")
        self.assertFalse(self.db.holdings())

    def test_partial_report_no_return(self):
        d = day(T)
        self.db.session(d)
        self.db.set("close:" + d, stamp(T.replace(hour=20)))
        reporting.publish(self.db, T, self.folder, lambda: {})
        self.assertFalse(list(self.folder.glob("*.md")))
        reporting.publish(self.db, T + dt.timedelta(days=1), self.folder, lambda: {})
        v = json.loads((self.folder / ("PAPER-" + d + ".json")).read_text())
        self.assertIsNone(v["strategy_return"])
        self.assertIsNone(v["sp500_return"])
        self.assertIsNone(v["realized_net"])

    def test_restart_only_on_unexpected_exit(self):
        from types import SimpleNamespace

        with (
            patch.object(main, "DATA", self.folder),
            patch.object(main.time, "sleep"),
            patch.object(
                main.subprocess,
                "run",
                side_effect=[SimpleNamespace(returncode=1), SimpleNamespace(returncode=0)],
            ) as runner,
        ):
            main.supervise(self.db)
            self.assertEqual(runner.call_count, 2)
            self.assertFalse(self.db.get("armed"))

    def test_never_restart_after_shutdown(self):
        self.db.set("shutdown", "1")
        with (
            patch.object(main, "DATA", self.folder),
            patch.object(main.subprocess, "run", return_value=Mock(returncode=1)) as runner,
        ):
            main.supervise(self.db)
            runner.assert_called_once()

    def test_unarmed_only_reads(self):
        self.db.set("aux_at", stamp(T))
        self.e.feed.preflight = Mock(return_value=True)
        self.e.feed.probes = {"bars", "quotes", "news"}
        self.assertIn("locked", main.pulse(self.db, self.e))
        self.assertTrue(main.status(self.db)["ready"])
        self.assertEqual({m for m, p in self.sent}, {"GET"})


import test_paper_verify as inspector
import vault_window


class Enrollment(inspector.Harness):
    def setUp(self):
        super().setUp()
        self.replies[0].body = json.dumps(
            dict(json.loads(self.replies[0].body), id=sdk_replay.ACCOUNT)
        ).encode()
        self.s = vault_window.Enrollment()
        self.addCleanup(self.s.cancel)
        mock = patch.object(
            vault, "api", side_effect=AssertionError("Native vault blocked in tests")
        )
        mock.start()
        self.addCleanup(mock.stop)

    def test_write_after_all_reads_only(self):
        with patch.object(vault, "store") as save:
            self.attempt()
            self.assertTrue(self.s.saved)
            self.assertEqual(len(self.calls), 5)
            save.assert_called_once_with(
                vault.binding(sdk_replay.ACCOUNT), inspector.MARK1, inspector.MARK2
            )

    def test_last_check_refused(self):
        self.replies[-1].status = 403
        with patch.object(vault, "store") as save:
            self.attempt()
            self.assertFalse(self.s.saved)
            save.assert_not_called()

    def test_canceled_enrollment(self):
        with patch.object(vault, "store") as save:
            self.queue()
            self.s.cancel()
            self.s.run()
            save.assert_not_called()
            self.assert_finished()

    def test_local_marker_after_readback(self):
        import sqlite3

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            flag = root / "state" / "paper-profile"
            a = vault.binding(sdk_replay.ACCOUNT)
            with (
                patch.object(vault, "BASE", root),
                patch.object(vault, "FLAG", flag),
                patch.object(vault, "write_verified"),
                patch.object(
                    vault,
                    "read_paper",
                    return_value=vault.PaperIdentity(a, inspector.MARK1, inspector.MARK2),
                ),
            ):
                self.attempt()
                self.assertTrue(self.s.saved)
                self.assertEqual(flag.read_text(), "paper-v1\n")
                connection = sqlite3.connect(root / "state" / "forward.sqlite3")
                try:
                    rows = dict(connection.execute("SELECT k,v FROM settings"))
                    self.assertFalse(rows.get("armed"))
                    self.assertEqual(rows["validated"], "0")
                    self.assertNotIn(inspector.MARK1, str(rows))
                    self.assertNotIn(inspector.MARK2, str(rows))
                finally:
                    connection.close()


class Data(unittest.TestCase):
    def test_data_and_public_transport_separation(self):
        s = Mock(trust_env=False)
        for url, auth in [
            (PAPER + "/v2/account", {}),
            ("https://data.sec.gov/submissions/CIK0000320193.json", {}),
            ("https://data.alpaca.markets/v2/stocks/bars", None),
            ("http://data.alpaca.markets/v1beta1/news", {}),
        ]:
            with self.assertRaises(SafetyError):
                market.fetch(s, url, {}, auth)
        s.get.assert_not_called()

    def test_invalid_chart_and_partial_bar(self):
        bar = dict(t=T.replace(second=0, minute=10), o=3, h=4, l=2, c=4, v=300)
        rows = [bar, dict(bar, t=T.replace(second=0))]
        self.assertEqual(len(market.chart("AAPL", rows, T)["chart"]["result"][0]["timestamp"]), 1)
        with self.assertRaises(SafetyError):
            market.chart("AAPL", [dict(bar, l=8)], T)

    def test_data_adapter(self):
        wire = Mock()
        feed = market.ContinuousFeed(wire, lambda: T)
        self.addCleanup(feed.close)
        wire.get.side_effect = [
            {"bars": {"AAPL": [{"v": 1}]}, "next_page_token": "second"},
            {"bars": {"AAPL": [{"v": 2}]}},
            {"quotes": {"AAPL": dict(ap=3, bp=2, t=T)}},
            {"news": [dict(symbols=["AAPL"], created_at=T, id=8, headline="A & B")]},
        ]
        self.assertEqual(len(feed.bars(["AAPL"], T - dt.timedelta(days=2), T)["AAPL"]), 2)
        self.assertEqual(feed.quote("AAPL"), (3, T))
        self.assertIn("A &amp; B", feed.news("AAPL"))
        self.assertEqual(feed.probes, {"bars", "quotes", "news"})

    def test_missing_index(self):
        with self.assertRaises(SafetyError):
            reporting.pairs({"2026-10-01": 500, "2026-11-03": 505})
