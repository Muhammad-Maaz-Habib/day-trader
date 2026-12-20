"""One interactive authorization, one fixed sequence of paper GETs. No SDK or disk state."""

from __future__ import annotations

import http.client
import json
import socket
import ssl
import threading
import time
from contextlib import suppress
from dataclasses import dataclass
from http.client import HTTPException, RemoteDisconnected

import certifi

import paper_check as check
from policy import NY, Disconnected, SafetyError, require, utcnow

SERVER = "paper-api.alpaca.markets"
PORT = 443
REQUEST_SECONDS = 6
CHECK_SECONDS = 30
MAX_BYTES = 1024 * 1024
STEPS = ("ACCOUNT", "POSITIONS", "ORDERS", "CLOCK", "CALENDAR")
LABELS = {
    "SETUP": "Connection setup",
    "ACCOUNT": "Account",
    "POSITIONS": "Positions",
    "ORDERS": "Order history",
    "CLOCK": "Market clock",
    "CALENDAR": "Calendar",
}


@dataclass(frozen=True, slots=True, repr=False)
class Outcome:
    message: str
    summary: check.Overview | None = None
    code: str = ""
    passed: tuple[str, ...] = ()


class Rejected(Exception):
    """Fixed categories only. Never propagate a server's error body."""

    def __init__(self, status):
        self.status = status
        super().__init__("Check rejected")


class InvalidEncoding(SafetyError):
    pass


class InvalidLength(SafetyError):
    pass


class InvalidJSON(SafetyError):
    pass


def tls_context():
    # No OS credential lookup, environment CA overrides or SSLKEYLOGFILE.
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.check_hostname = True
    ctx.load_verify_locations(cafile=certifi.where())
    ctx.set_alpn_protocols(["http/1.1"])
    return ctx


def check_tls(ctx):
    require(
        ctx.verify_mode == ssl.CERT_REQUIRED
        and ctx.check_hostname is True
        and ctx.minimum_version >= ssl.TLSVersion.TLSv1_2
        and ctx.keylog_filename is None,
        "TLS policy required",
    )


def unique_keys(items):
    obj = {}
    for k, v in items:
        require(k not in obj, "Duplicate JSON field")
        obj[k] = v
    return obj


def reject_token(_):
    raise SafetyError("Invalid JSON value")


def read_json(response):
    if response.status != 200:
        raise Rejected(response.status)
    content_type = response.getheader("Content-Type", "").partition(";")[0].strip().lower()
    if (
        content_type != "application/json"
        or response.getheader("Content-Encoding", "identity").lower() != "identity"
    ):
        raise InvalidEncoding
    length = response.getheader("Content-Length")
    if length is not None:
        if not (
            length.isascii()
            and length.isdecimal()
            and int(length) <= MAX_BYTES
            and response.getheader("Transfer-Encoding") is None
        ):
            raise InvalidLength
    raw = response.read(MAX_BYTES + 1)
    if not (0 < len(raw) <= MAX_BYTES and (length is None or len(raw) == int(length))):
        raise InvalidLength
    try:
        return json.loads(
            raw.decode("utf8"), object_pairs_hook=unique_keys, parse_constant=reject_token
        )
    except (ValueError, SafetyError, RecursionError):
        raise InvalidJSON from None


def rejected_message(code):
    if code in (401, 403):
        return "ACCESS", "Access denied. Check the paper account locally."
    if code == 429:
        return "RATE", "The service rate limit was reached. No retry."
    if 300 <= code < 400:
        return "REDIRECT", "Redirect refused. No other destination was contacted."
    if 500 <= code < 600:
        return "SERVICE", "The paper service returned a server error."
    return "HTTP", "The paper service rejected the check."


class OneCheck:
    """Private to a single window. No persisted state and no automatic start."""

    def __init__(self):
        self._lock = threading.RLock()
        self._phase = "locked"
        self._stage = "SETUP"
        self._until = 0.0
        self._pair = None
        self._connection = None

    @property
    def phase(self):
        with self._lock:
            return self._phase

    def remaining(self):
        return max(0.0, self._until - time.monotonic())

    def approve(self, confirmed):
        # Called only by the separate, unchecked-by-default consent UI.
        with self._lock:
            require(confirmed is True and self._phase == "locked", "Approval required")
            self._phase = "entry"
            self._until = time.monotonic() + check.TIMEOUT

    def _require(self, phase):
        if self._phase != phase:
            raise Disconnected("No active authorization")
        if self.remaining() <= 0:
            raise TimeoutError

    def require_entry(self):
        with self._lock:
            self._require("entry")

    def take_fields(self, fields):
        # Called on the Tk thread, only from the Verify handler.
        with self._lock:
            try:
                self._require("entry")
                self._pair = check.Pair(fields)
                self._require("entry")
                require(not self._pair.demo_only(), "Rehearsal values cannot be used")
                self._until = min(self._until, time.monotonic() + CHECK_SECONDS)
                self._phase = "queued"
            except Exception:
                self.cancel()
                fields.clear()
                raise Disconnected("Entry unavailable") from None

    def cancel(self):
        with self._lock:
            if self._phase != "done":
                self._phase = "closed"
            self._until = 0
            if self._pair is not None:
                self._pair.drop()
                self._pair = None
            conn = self._connection
            self._connection = None
        if conn is not None:
            # A peer or the read thread may already have closed the socket.
            with suppress(OSError, AttributeError):
                if conn.sock is not None:
                    conn.sock.shutdown(socket.SHUT_RDWR)
            with suppress(OSError, AttributeError):
                conn.close()

    def _get(self, path, date, ctx):
        # No caller-controlled destination, arbitrary method, redirect, cookie,
        # proxy, .netrc, persistent session or SDK retry path.
        require(
            check.HOST == "https://paper-api.alpaca.markets"
            and SERVER == "paper-api.alpaca.markets"
            and PORT == 443,
            "Paper origin required",
        )
        check.check_request("GET", check.HOST + path, date)
        check_tls(ctx)
        with self._lock:
            self._require("reading")
            conn = http.client.HTTPSConnection(
                SERVER, port=PORT, context=ctx, timeout=min(REQUEST_SECONDS, self.remaining())
            )
            conn.set_debuglevel(0)
            conn.auto_open = 0
            self._connection = conn
        headers = {}
        try:
            require(
                conn.host == SERVER
                and conn.port == PORT
                and conn.debuglevel == 0
                and conn._tunnel_host is None,
                "Direct paper connection only",
            )
            conn.connect()
            with self._lock:
                self._require("reading")
                check_tls(ctx)
                # Validate the actual negotiated socket before assembling auth headers.
                require(
                    conn.sock.context is ctx
                    and conn.sock.server_hostname == SERVER
                    and conn.sock.version() in ("TLSv1.2", "TLSv1.3"),
                    "Unexpected TLS session",
                )
                require(
                    conn.host == SERVER
                    and conn.port == PORT
                    and conn._tunnel_host is None
                    and conn.debuglevel == 0
                    and conn.auto_open == 0,
                    "Unexpected connection",
                )
                check.check_request("GET", check.HOST + path, date)
                conn.sock.settimeout(min(REQUEST_SECONDS, self.remaining()))
                headers.update(
                    {
                        "Accept": "application/json",
                        "Accept-Encoding": "identity",
                        "Connection": "close",
                        "APCA-API-KEY-ID": self._pair._first,
                        "APCA-API-SECRET-KEY": self._pair._second,
                    }
                )
            try:
                conn.request("GET", path, headers=headers)
            finally:
                headers.clear()
            with self._lock:
                self._require("reading")
            with conn.getresponse() as response:
                body = read_json(response)
            with self._lock:
                self._require("reading")
            return body
        finally:
            headers.clear()
            try:
                conn.close()
            finally:
                with self._lock:
                    if self._connection is conn:
                        self._connection = None

    def _read_five(self):
        ctx = tls_context()
        date = utcnow().astimezone(NY).date()
        self._stage = "ACCOUNT"
        account = self._get(check.ACCOUNT, date, ctx)
        check.validate_account(account)
        self._stage = "POSITIONS"
        positions = self._get(check.POSITIONS, date, ctx)
        check.validate_positions(positions)
        self._stage = "ORDERS"
        history = self._get(check.HISTORY, date, ctx)
        check.validate_history(history)
        self._stage = "CLOCK"
        clock = self._get(check.CLOCK, date, ctx)
        check.validate_clock(clock, utcnow())
        self._stage = "CALENDAR"
        dates = self._get(check.calendar(date), date, ctx)
        return check.summarize(account, positions, history, clock, dates, utcnow())

    def failure(self, category, message, stage=None):
        # Inputs come only from constants below or the validation enum.
        # Never send exception text, HTTP bodies, request data or timing values to the UI.
        step = stage or self._stage
        prior = STEPS[: STEPS.index(step)] if step in STEPS else ()
        return Outcome(
            f"{LABELS[step]} check stopped. {message}",
            code=f"{step}-{category}",
            passed=tuple(LABELS[s] for s in prior),
        )

    def run(self):
        # Only a successful one-use capture can queue a read. No input callbacks
        # or GUI access on this temporary thread. Errors have constant messages.
        with self._lock:
            if self._phase != "queued":
                return Outcome("No check is authorized.")
            self._phase = "reading"
        try:
            with self._lock:
                self._require("reading")
            summary = self._read_five()
            with self._lock:
                self._require("reading")
                self._phase = "done"
            return Outcome(
                "Paper account read. Restrictions reported."
                if summary.restricted
                else "Five paper account reads completed.",
                summary,
            )
        except Rejected as error:
            return self.failure(*rejected_message(error.status))
        except check.InvalidResponse as error:
            if type(error.issue) is check.Issue:
                # The final calendar check revalidates the clock. Name the
                # actual failing check, even when all five replies arrived.
                stage, category = error.issue.name.split("_", 1)
                return self.failure(category.replace("_", "-"), error.issue.value, stage)
            return self.failure("FORMAT", "The reply failed validation.")
        except InvalidEncoding:
            return self.failure("ENCODING", "Expected an uncompressed JSON reply.")
        except InvalidLength:
            return self.failure(
                "LENGTH", "The reply was empty, too large or had an inconsistent length."
            )
        except InvalidJSON:
            return self.failure("JSON", "The reply was not valid, unambiguous UTF-8 JSON.")
        except ssl.SSLError:
            return self.failure("TLS", "TLS verification failed.")
        except TimeoutError:
            return self.failure("TIMEOUT", "The check timed out. No retry.")
        except Disconnected:
            return Outcome("Check canceled.")
        except socket.gaierror:
            return self.failure("DNS", "The paper host could not be resolved.")
        except RemoteDisconnected:
            return self.failure("NETWORK", "The connection closed before a reply arrived.")
        except HTTPException:
            return self.failure("PROTOCOL", "The HTTP response was incomplete or malformed.")
        except OSError:
            if self._stage == "SETUP":
                return self.failure("LOCAL", "The local TLS configuration could not be loaded.")
            return self.failure(
                "NETWORK", "The connection could not be established or was interrupted."
            )
        except SafetyError:
            return self.failure("POLICY", "A paper endpoint or TLS safety check failed.")
        except Exception:
            return self.failure("INTERNAL", "An unexpected local error stopped the check.")
        finally:
            self.cancel()
