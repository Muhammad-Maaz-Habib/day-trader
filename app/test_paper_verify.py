"""Only in-memory connections, fixed UI test markers and made-up responses."""

import datetime as dt
import io
import json
import ssl
import unittest
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace as N
from unittest.mock import patch

import paper_check as check
import paper_setup as ui
import paper_verify as v
import policy

# Deliberately noncredential text in every test. Never read environment inputs.
MARK1 = "<mock-field-1>"
MARK2 = "<mock-field-2>"
D = check.DEMO_TIME
DAY = D.date()
PATHS = (
    "/v2/account",
    "/v2/positions",
    "/v2/orders?status=all&limit=20&direction=desc&nested=true",
    "/v2/clock",
    "/v2/calendar?start=2026-10-19&end=2026-10-19",
)
HOST = "paper-api.alpaca.markets"
StdlibHTTPS = v.http.client.HTTPSConnection


class Fields:
    def __init__(self, first=MARK1, second=MARK2):
        self.first = first
        self.second = second
        self.reads = 0

    def read_id(self):
        self.reads += 1
        return self.first

    def read_secret(self):
        self.reads += 1
        return self.second

    def clear(self):
        self.first = self.second = None


class Response:
    def __init__(self, data):
        self.body = json.dumps(data).encode("utf8")
        self.status = 200
        self.headers = {"Content-Type": "application/json; charset=UTF-8"}
        self.reads = 0
        self.closed = False

    def getheader(self, key, default=None):
        return self.headers.get(key, default)

    def read(self, size):
        self.reads += 1
        return self.body[:size]

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.closed = True


def replies():
    return [
        Response(x)
        for x in [
            {
                "status": "ACTIVE",
                "currency": "USD",
                "equity": "100.00",
                "cash": "77.00",
                "account_blocked": False,
                "trading_blocked": False,
                "trade_suspended_by_user": False,
                "id": "PRIVATE_MOCK_ACCOUNT",
            },
            [{"symbol": "MOCK"}],
            [{"status": "canceled", "id": "PRIVATE_MOCK_ORDER"}],
            {"timestamp": D.isoformat(), "is_open": True},
            [{"date": "2026-10-19", "open": "09:30", "close": "16:00"}],
        ]
    ]


class FakeHTTPS:
    """Replaces HTTPSConnection before any form event. Stores no header values."""

    def __init__(self, test, host, *, port, context, timeout):
        self.test = test
        self.index = len(test.opened)
        test.opened.append(self)
        self.host = host
        self.port = port
        self.ctx = context
        self.timeout = timeout
        self._tunnel_host = None
        self.sock = None
        self.closed = False
        self.debuglevel = 99
        self.auto_open = 1
        test.created(self)

    def set_debuglevel(self, level):
        self.debuglevel = level

    def connect(self):
        self.sock = N(
            server_hostname=HOST,
            version=lambda: "TLSv1.3",
            context=self.ctx,
            settimeout=lambda value: None,
            shutdown=lambda *args: None,
        )
        self.test.handshake(self)

    def request(self, method, path, headers, body=None):
        self.test.calls.append((method, path, body))
        # Record booleans only. No request or credential data is persisted.
        self.test.valid.append(
            headers
            == {
                "APCA-API-KEY-ID": MARK1,
                "APCA-API-SECRET-KEY": MARK2,
                "Accept": "application/json",
                "Accept-Encoding": "identity",
                "Connection": "close",
            }
            and self.sock is not None
            and self.timeout <= 6
            and self.host == HOST
            and self.port == 443
            and self.auto_open == 0
            and self.debuglevel == 0
            and self.ctx.verify_mode == ssl.CERT_REQUIRED
            and self.ctx.check_hostname
            and self.ctx.minimum_version >= ssl.TLSVersion.TLSv1_2
            and self.ctx.keylog_filename is None
        )
        self.test.after_send(self)

    def getresponse(self):
        return self.test.replies[self.index]

    def close(self):
        self.closed = True


class Harness(unittest.TestCase):
    def setUp(self):
        self.valid = []
        self.calls = []
        self.opened = []
        self.replies = replies()
        self.created = self.handshake = self.after_send = lambda conn: None
        self.seconds = 0
        self.now = D
        self.s = v.OneCheck()
        self.fields = Fields()
        self.addCleanup(self.s.cancel)
        for p in (
            patch.object(
                v, "http", N(client=N(HTTPSConnection=lambda *a, **kw: FakeHTTPS(self, *a, **kw)))
            ),
            patch.object(v, "utcnow", lambda: self.now),
            patch.object(v, "time", N(monotonic=lambda: self.seconds)),
        ):
            p.start()
            self.addCleanup(p.stop)

    def queue(self):
        self.s.approve(True)
        self.s.take_fields(self.fields)

    def assert_finished(self):
        self.assertTrue(all(c.closed for c in self.opened))
        self.assertIsNone(self.s._pair)
        self.assertIsNone(self.s._connection)
        self.assertIn(self.s.phase, ("closed", "done"))
        self.assertIsNone(self.fields.first)
        self.assertIsNone(self.fields.second)

    def attempt(self):
        self.queue()
        result = self.s.run()
        self.assert_finished()
        return result


class Authorization(Harness):
    def test_no_approval_no_inputs_no_network(self):
        with self.assertRaises(policy.SafetyError):
            self.s.approve(False)
        with self.assertRaises(policy.Disconnected):
            self.s.take_fields(self.fields)
        self.assertEqual(self.fields.reads, 0)
        self.assertIsNone(self.s.run().summary)
        self.assertFalse(self.opened)

    def test_approval_alone_cannot_read(self):
        self.s.approve(True)
        self.assertIsNone(self.s.run().summary)
        self.assertFalse(self.opened)
        self.assertEqual(self.fields.reads, 0)
        with self.assertRaises(policy.SafetyError):
            self.s.approve(True)

    def test_entry_expires_before_capture(self):
        self.s.approve(True)
        self.seconds = 120
        with self.assertRaises(policy.Disconnected):
            self.s.take_fields(self.fields)
        self.assertEqual(self.fields.reads, 0)
        self.assert_finished()
        self.assertFalse(self.opened)

    def test_verify_near_expiration_does_not_extend_it(self):
        self.s.approve(True)
        self.seconds = 119
        self.s.take_fields(self.fields)
        self.assertLessEqual(self.s.remaining(), 1)
        self.seconds = 120
        self.assertIsNone(self.s.run().summary)
        self.assert_finished()
        self.assertFalse(self.opened)

    def test_cancel_drops_and_consumes_authorization(self):
        self.queue()
        reference = self.s._pair
        self.s.cancel()
        self.assertIsNone(reference._first)
        self.assertIsNone(reference._second)
        self.assertIsNone(self.s.run().summary)
        self.assertFalse(self.opened)
        with self.assertRaises(policy.SafetyError):
            self.s.approve(True)
        self.assert_finished()

    def test_only_one_attempt(self):
        self.assertIsNotNone(self.attempt().summary)
        self.assertIsNone(self.s.run().summary)
        with self.assertRaises(policy.Disconnected):
            self.s.take_fields(Fields())
        with self.assertRaises(policy.SafetyError):
            self.s.approve(True)
        self.assertEqual(len(self.calls), 5)

    def test_reject_placeholder_crlf_and_empty_before_connection(self):
        for a, b in (
            (check.ID_MARK, check.SECRET_MARK),
            ("", MARK2),
            (MARK1, "\r\n"),
            (MARK1, " "),
            (MARK1, "x" * 513),
        ):
            self.s = v.OneCheck()
            self.fields = Fields(a, b)
            with self.assertRaises(policy.Disconnected):
                self.queue()
            self.assert_finished()
        self.assertFalse(self.opened)


class Connector(Harness):
    def test_stdlib_wire_format_with_memory_only_connection(self):
        # Exercise Python's request serializer and response parser. Never create
        # a socket or invoke send on an actual connection.
        owner = self

        class MemoryHTTPS(StdlibHTTPS):
            def connect(self):
                self.sock = N(
                    context=self._context,
                    server_hostname=HOST,
                    version=lambda: "TLSv1.3",
                    settimeout=lambda value: None,
                    close=lambda: None,
                    makefile=self.reply,
                )

            def send(self, buf):
                first, *header_lines = buf.split(b"\r\n")
                owner.calls.append(first)
                owner.valid.append(
                    b"Host: paper-api.alpaca.markets" in header_lines
                    and b"APCA-API-KEY-ID: " + MARK1.encode("ascii") in header_lines
                    and b"APCA-API-SECRET-KEY: " + MARK2.encode("ascii") in header_lines
                )

            def reply(self, *args, **kwargs):
                data = owner.replies[len(owner.calls) - 1].body
                return io.BytesIO(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\nContent-Length: "
                    + str(len(data)).encode("ascii")
                    + b"\r\n\r\n"
                    + data
                )

        with patch.object(v.http.client, "HTTPSConnection", MemoryHTTPS):
            self.assertIsNotNone(self.attempt().summary)
        self.assertEqual(self.valid, [True] * 5)
        self.assertEqual(self.calls, [("GET " + p + " HTTP/1.1").encode("ascii") for p in PATHS])

    def test_new_york_day_selects_calendar(self):
        self.now = dt.datetime(2026, 10, 20, 1, 5, tzinfo=dt.UTC)
        self.replies[3] = Response({"timestamp": self.now.isoformat(), "is_open": False})
        self.assertIsNotNone(self.attempt().summary)
        self.assertEqual(self.calls[-1], ("GET", PATHS[-1], None))

    def test_credential_drop_on_peer_close_during_cancel(self):
        def peer_closed(*_):
            raise OSError("peer closed")

        def cancel(c):
            c.sock.shutdown = peer_closed
            self.s.cancel()

        self.handshake = cancel
        self.assertIsNone(self.attempt().summary)
        self.assertFalse(self.calls)

    def test_all_five_gets_pinned_validated_and_closed(self):
        self.queue()
        reference = self.s._pair
        result = self.s.run()
        self.assertEqual(self.calls, [("GET", path, None) for path in PATHS])
        self.assertEqual(self.valid, [True] * 5)
        self.assertTrue(all(x.closed for x in self.replies))
        self.assertEqual(result.summary.positions, 1)
        self.assertEqual(result.summary.recent_orders, 1)
        self.assertEqual(int(result.summary.cash), 77)
        self.assertNotIn("PRIVATE_MOCK", repr(result))
        self.assertNotIn(MARK1, repr(result))
        self.assertIsNone(reference._first)
        self.assertIsNone(reference._second)
        self.assert_finished()

    def test_altered_paper_host_blocks_before_connect(self):
        with patch.object(v, "SERVER", "other.invalid"):
            self.assertIsNone(self.attempt().summary)
        self.assertFalse(self.opened)

    def test_altered_port_blocks_before_connect(self):
        with patch.object(v, "PORT", 80):
            self.assertIsNone(self.attempt().summary)
        self.assertFalse(self.opened)

    def test_altered_origin_is_not_accepted(self):
        with patch.object(check, "HOST", "http://paper-api.alpaca.markets"):
            self.assertIsNone(self.attempt().summary)
        self.assertFalse(self.opened)

    def test_tls_downgrade_rejected(self):
        self.handshake = lambda c: setattr(c.sock, "version", lambda: "TLSv1.1")
        self.assertIsNone(self.attempt().summary)
        self.assertFalse(self.calls)

    def test_tls12_accepted(self):
        self.handshake = lambda c: setattr(c.sock, "version", lambda: "TLSv1.2")
        self.assertIsNotNone(self.attempt().summary)

    def test_hostname_mismatch_no_headers(self):
        self.handshake = lambda c: setattr(c.sock, "server_hostname", "other.invalid")
        self.assertIsNone(self.attempt().summary)
        self.assertFalse(self.calls)

    def test_redirect_or_tunnel_before_handshake(self):
        self.created = lambda c: setattr(c, "_tunnel_host", "other.invalid")
        self.assertIsNone(self.attempt().summary)
        self.assertFalse(self.calls)

    def test_certificate_failure_no_headers(self):
        def fail(_):
            raise ssl.SSLCertVerificationError("UNTRUSTED")

        self.handshake = fail
        result = self.attempt()
        self.assertIn("TLS", result.message)
        self.assertFalse(self.calls)

    def test_reject_disabled_tls_checks(self):
        def weaken(c):
            c.ctx.check_hostname = False
            c.ctx.verify_mode = ssl.CERT_NONE

        self.handshake = weaken
        self.assertIsNone(self.attempt().summary)
        self.assertFalse(self.calls)

    def test_all_redirect_classes_rejected_without_body_or_follow(self):
        for status in (300, 301, 302, 303, 304, 307, 308, 399):
            self.s = v.OneCheck()
            self.fields = Fields()
            self.opened.clear()
            self.calls.clear()
            self.replies[0].status = status
            self.replies[0].headers["Location"] = "https://other.invalid/"
            result = self.attempt()
            self.assertIn("Redirect", result.message)
            self.assertEqual(self.replies[0].reads, 0)
            self.assertEqual(len(self.calls), 1)

    def test_401_and_403_and_429_and_server_failure_never_retry(self):
        for code in (401, 403, 429, 500, 503):
            self.s = v.OneCheck()
            self.fields = Fields()
            self.opened.clear()
            self.calls.clear()
            self.replies[0].status = code
            self.assertIsNone(self.attempt().summary)
            self.assertEqual(self.replies[0].reads, 0)
            self.assertEqual(len(self.calls), 1)

    def test_abort_after_handshake_before_headers(self):
        self.handshake = lambda _: self.s.cancel()
        self.assertIsNone(self.attempt().summary)
        self.assertFalse(self.calls)

    def test_abort_between_reads(self):
        self.after_send = lambda _: self.s.cancel()
        self.assertIsNone(self.attempt().summary)
        self.assertEqual(len(self.calls), 1)

    def test_deadline_during_handshake(self):
        self.handshake = lambda _: setattr(self, "seconds", 31)
        self.assertIsNone(self.attempt().summary)
        self.assertFalse(self.calls)

    def test_deadline_mid_check(self):
        self.after_send = lambda _: setattr(self, "seconds", 31)
        self.assertIsNone(self.attempt().summary)
        self.assertEqual(len(self.calls), 1)

    def test_io_exception_has_no_raw_text(self):
        def fail(_):
            raise OSError("RAW_REPLY " + MARK2)

        self.after_send = fail
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            result = self.attempt()
        self.assertEqual(out.getvalue() + err.getvalue(), "")
        self.assertNotIn("RAW_REPLY", result.message)
        self.assertNotIn(MARK2, result.message)
        self.assertEqual(len(self.calls), 1)

    def test_invalid_account_rejects_before_further_reads(self):
        self.replies[0] = Response({"status": "CLOSED"})
        self.assertIsNone(self.attempt().summary)
        self.assertEqual(len(self.calls), 1)

    def test_invalid_positions_rejects_early(self):
        self.replies[1] = Response([{"symbol": True}])
        self.assertIsNone(self.attempt().summary)
        self.assertEqual(len(self.calls), 2)

    def test_late_clock_prevents_calendar_read(self):
        self.now += dt.timedelta(seconds=16)
        self.assertIsNone(self.attempt().summary)
        self.assertEqual(len(self.calls), 4)

    def test_malformed_json_and_size_limits(self):
        for body in (
            b"",
            b"not json",
            b'{"duplicate":0,"duplicate":1}',
            b'{"n":NaN}',
            b" " * (v.MAX_BYTES + 1),
        ):
            r = Response({})
            r.body = body
            with self.assertRaises((policy.SafetyError, ValueError)):
                v.read_json(r)
        for fields in (
            {"Content-Type": "text/html"},
            {"Content-Encoding": "gzip"},
            {"Content-Length": str(v.MAX_BYTES + 1)},
            {"Content-Length": "-1"},
            {"Content-Length": "3"},
            {"Content-Length": "2", "Transfer-Encoding": "chunked"},
        ):
            r = Response({})
            r.headers.update(fields)
            with self.assertRaises(policy.SafetyError):
                v.read_json(r)


class Diagnostics(Harness):
    """Use a fresh in-memory connection for every case. No network or clipboard."""

    def exercise(self, expected, change):
        self.s = v.OneCheck()
        self.fields = Fields()
        self.opened.clear()
        self.calls.clear()
        self.replies = replies()
        self.now = D
        self.handshake = lambda c: None
        change()
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            result = self.attempt()
        self.assertEqual(result.code, expected)
        self.assertIsNone(result.summary)
        self.assertEqual(out.getvalue() + err.getvalue(), "")
        public = result.message + result.code + str(result.passed)
        for marker in (
            MARK1,
            MARK2,
            "PRIVATE_MOCK",
            "RAW_REPLY",
            "77.00",
            "100.00",
            "DO_NOT_EXPOSE",
        ):
            self.assertNotIn(marker, public)
        return result

    def test_diagnostic_codes_across_all_stages(self):
        ctx = v.tls_context()
        with patch.object(v, "tls_context", return_value=ctx):
            for index, stage in enumerate(("ACCOUNT", "POSITIONS", "ORDERS", "CLOCK", "CALENDAR")):
                with self.subTest(stage=stage):

                    def malformed(index=index):
                        self.replies[index].body = b"RAW_REPLY"

                    result = self.exercise(stage + "-JSON", malformed)
                    self.assertEqual(
                        result.passed,
                        ("Account", "Positions", "Order history", "Market clock")[:index],
                    )
                    self.assertEqual(len(self.calls), index + 1)

    def test_account_restrictions_and_amounts(self):
        with patch.object(v, "tls_context", return_value=v.tls_context()):
            for field, bad, reason in (
                ("trade_suspended_by_user", None, "USER-FLAG"),
                ("trade_suspended_by_user", "missing", "USER-FLAG"),
                ("account_blocked", None, "BLOCK-FLAG"),
                ("trading_blocked", 1, "TRADING-FLAG"),
                ("cash", 77, "AMOUNT"),
                ("equity", "missing", "AMOUNT"),
                ("status", "DO_NOT_EXPOSE", "STATUS"),
                ("currency", "RAW_REPLY", "CURRENCY"),
            ):

                def change(field=field, bad=bad):
                    account = json.loads(self.replies[0].body)
                    if bad == "missing":
                        account.pop(field)
                    else:
                        account[field] = bad
                    self.replies[0] = Response(account)

                result = self.exercise("ACCOUNT-" + reason, change)
                self.assertEqual(result.passed, ())
                self.assertEqual(len(self.calls), 1)

    def test_two_second_lead_passes_all_five_reads(self):
        stamp = (D + dt.timedelta(seconds=2)).astimezone(policy.NY)
        self.replies[3] = Response({"is_open": True, "timestamp": stamp.isoformat()})
        result = self.attempt()
        self.assertIsNotNone(result.summary)
        self.assertEqual(self.calls, [("GET", path, None) for path in PATHS])
        self.assertFalse(policy.fresh(stamp, D, 15))

    def test_clock_direction_and_calendar(self):
        with patch.object(v, "tls_context", return_value=v.tls_context()):
            for seconds, code in ((2.000001, "CLOCK-AHEAD"), (-15.000001, "CLOCK-STALE")):

                def skew(seconds=seconds):
                    self.replies[3] = Response(
                        {
                            "is_open": True,
                            "timestamp": (D + dt.timedelta(seconds=seconds)).isoformat(),
                        }
                    )

                self.exercise(code, skew)
                self.assertEqual(len(self.calls), 4)
            for item, code in (
                (None, "CALENDAR-FORMAT"),
                ([], "CALENDAR-CONFLICT"),
                ([{"date": "2026-10-19", "open": "RAW_REPLY"}], "CALENDAR-HOURS"),
                ([{"date": "DO_NOT_EXPOSE"}], "CALENDAR-DATE"),
            ):
                self.exercise(code, lambda item=item: self.replies.__setitem__(4, Response(item)))

            def late_calendar():
                def delay(c):
                    if c.index == 4:
                        self.now = D + dt.timedelta(seconds=16)

                self.handshake = delay

            result = self.exercise("CLOCK-STALE", late_calendar)
            self.assertEqual(len(self.calls), 5)
            self.assertNotIn("Market clock", result.passed)

    def test_list_and_wire_failures(self):
        with patch.object(v, "tls_context", return_value=v.tls_context()):
            self.exercise("POSITIONS-FORMAT", lambda: self.replies.__setitem__(1, Response(None)))
            self.exercise("ORDERS-FORMAT", lambda: self.replies.__setitem__(2, Response([{}])))
            for name, code in (("Content-Encoding", "ENCODING"), ("Content-Length", "LENGTH")):
                self.exercise(
                    "POSITIONS-" + code,
                    lambda name=name: self.replies[1].headers.update({name: "RAW_REPLY"}),
                )
            for status, code in (
                (401, "ACCESS"),
                (403, "ACCESS"),
                (302, "REDIRECT"),
                (429, "RATE"),
                (502, "SERVICE"),
                (400, "HTTP"),
            ):
                self.exercise(
                    "ORDERS-" + code,
                    lambda status=status: setattr(self.replies[2], "status", status),
                )
                self.assertEqual(self.replies[2].reads, 0)

    def test_transport_exceptions_never_echo_private_text(self):
        with patch.object(v, "tls_context", return_value=v.tls_context()):
            for kind, code in (
                (v.socket.gaierror, "DNS"),
                (ConnectionResetError, "NETWORK"),
                (v.HTTPException, "PROTOCOL"),
                (v.RemoteDisconnected, "NETWORK"),
                (ssl.SSLError, "TLS"),
                (TimeoutError, "TIMEOUT"),
                (ValueError, "INTERNAL"),
                (policy.SafetyError, "POLICY"),
            ):

                def failed(kind=kind):
                    def raise_on_second(c):
                        if c.index == 1:
                            raise kind("RAW_REPLY " + MARK1 + MARK2)

                    self.handshake = raise_on_second

                self.exercise("POSITIONS-" + code, failed)
        with patch.object(v, "tls_context", side_effect=OSError("RAW_REPLY")):
            self.exercise("SETUP-LOCAL", lambda: None)
            self.assertFalse(self.calls)


class PrivateUI(Harness):
    def setUp(self):
        super().setUp()
        root = ui.tk.Tk()
        root.withdraw()
        self.review = ui.ReviewWindow(root)
        self.review.review_button.invoke()
        self.window = self.review.dialog
        self.window.window.withdraw()
        self.addCleanup(self.window.close)
        self.s = self.window.session

    def enter(self):
        self.window.box.invoke()
        self.window.approve_button.invoke()
        for item, mark in zip(self.window.fields.entries, (MARK1, MARK2), strict=True):
            self.assertEqual(str(item.cget("show")), "●")
            self.assertEqual(int(item.cget("exportselection")), 0)
            self.assertTrue(item.bind("<<Copy>>"))
            self.assertTrue(item.bind("<<Paste>>"))
            item.insert(0, mark)
        self.assertFalse(self.opened)

    def test_review_is_locked_and_unchecked(self):
        self.assertIsNone(self.window.fields)
        self.assertFalse(self.window.consent.get())
        self.assertTrue(self.window.approve_button.instate(["disabled"]))
        self.window.approve_button.invoke()
        self.assertFalse(hasattr(self.window, "verify_button"))
        self.assertEqual(self.s.phase, "locked")
        self.assertFalse(self.opened)

    def test_manual_verify_button_to_mock_tls_to_summary(self):
        self.enter()
        self.assertEqual(self.s.phase, "entry")
        self.assertFalse(self.calls)

        class Inline:
            def __init__(self, *, target, args, daemon):
                self.fn = target
                self.args = args

            def start(self):
                self.fn(*self.args)

        oldfields = self.window.fields
        with (
            patch.object(ui, "threading", N(Thread=Inline)),
            patch.object(oldfields, "clear", wraps=oldfields.clear) as clear,
        ):
            self.window.verify_button.invoke()
            self.assertGreaterEqual(clear.call_count, 1)
        self.assertEqual(self.valid, [True] * 5)
        self.assertIsNone(self.window.fields)
        self.assertEqual(self.s.phase, "done")
        self.assertIsNone(self.s._pair)
        public = " ".join(
            w.cget("text") for w in self.window.body.winfo_children() if w.winfo_class() == "Label"
        )
        self.assertIn("77.00", public)
        self.assertNotIn(MARK2, public)
        self.assertNotIn("PRIVATE_MOCK", public)
        self.assertFalse(self.window.verify_button.winfo_exists())
        with self.assertRaises(policy.Disconnected):
            policy.connection_release()

    def test_cancel_in_form_no_request(self):
        self.enter()
        f = self.window.fields
        with patch.object(f, "clear", wraps=f.clear) as clear:
            self.window.cancel_button.invoke()
            clear.assert_called()
        self.assertTrue(self.window.closed)
        self.assertIsNone(self.window.fields)
        self.assertFalse(self.opened)

    def test_error_window_displays_only_safe_code_and_check_names(self):
        self.replies[2] = Response([{"id": "PRIVATE_MOCK_ORDER", "status": None}])
        self.window.finish(self.attempt())
        text = " ".join(
            w.cget("text") for w in self.window.body.winfo_children() if w.winfo_class() == "Label"
        )
        for shown in ("ORDERS-FORMAT", "Account", "Positions", "Order history"):
            self.assertIn(shown, text)
        for private in ("77.00", "100.00", "PRIVATE_MOCK", MARK1, MARK2):
            self.assertNotIn(private, text)
        with self.assertRaises(policy.Disconnected):
            policy.connection_release()

    def test_form_expiry_clears_without_click(self):
        self.enter()
        self.seconds = 121
        self.window.window.after_cancel(self.window.timer)
        self.window.tick()
        self.assertIsNone(self.window.fields)
        self.assertIsNone(self.s._pair)
        self.assertFalse(self.opened)

    def test_no_verify_on_return_and_bad_form_consumed(self):
        self.window.box.invoke()
        self.window.approve_button.invoke()
        self.assertFalse(self.window.window.bind("<Return>"))
        self.window.verify_button.invoke()
        self.assertEqual(self.s.phase, "closed")
        self.assertIsNone(self.window.fields)
        self.assertFalse(self.opened)

    def test_cancel_while_queued_for_read(self):
        self.enter()

        class Pending:
            def __init__(self, **kw):
                pass

            def start(self):
                pass

        with patch.object(ui, "threading", N(Thread=Pending)):
            self.window.verify_button.invoke()
        self.assertIsNone(self.window.fields)
        pair = self.s._pair
        self.window.cancel_button.invoke()
        self.assertFalse(self.opened)
        self.assertIsNone(pair._first)
        self.assertIsNone(pair._second)
        self.assertIsNone(self.s.run().summary)
