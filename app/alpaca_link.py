"""Alpaca paper-only trading adapter with a final per-request approval check."""

from __future__ import annotations

import datetime as dt
import hashlib
import re
import time
from typing import Protocol
from urllib.parse import urlsplit

from alpaca.trading.client import TradingClient
from alpaca.trading.enums import OrderClass, OrderSide, QueryOrderStatus, TimeInForce
from alpaca.trading.requests import (
    GetCalendarRequest,
    GetOrderByIdRequest,
    GetOrdersRequest,
    LimitOrderRequest,
    MarketOrderRequest,
    StopLossRequest,
    TakeProfitRequest,
)
from authorization import PaperGate
from policy import (
    NY,
    PAPER,
    Order,
    Snapshot,
    connection_release,
    eastern,
    fresh,
    number,
    parse_time,
    require,
    utcnow,
    whole,
)
from requests import Session


class Broker(Protocol):
    def snapshot(self, unresolved: list[str]) -> Snapshot: ...
    def submit(self, cid: str, order: dict) -> None: ...
    def cancel(self, oid: str) -> None: ...
    def eligible(self, symbol: str) -> bool: ...


def allow_url(url, method):
    u = urlsplit(url)
    require(
        u.scheme == "https" and u.netloc == "paper-api.alpaca.markets" and not u.fragment,
        "Paper origin required",
    )
    if method == "GET":
        ok = re.fullmatch(
            r"/v2/(account|positions|clock|calendar|assets/[A-Z.-]+|orders:by_client_order_id|orders(?:/[a-zA-Z0-9_.:-]+)?)",
            u.path,
        )
    elif method == "POST":
        ok = u.path == "/v2/orders" and not u.query
    elif method == "DELETE":
        ok = re.fullmatch("/v2/orders/[a-fA-F0-9-]{36}", u.path) and not u.query
    else:
        ok = False
    require(ok, "Unsupported paper operation")


class PinnedSession(Session):
    def __init__(self, gate=None):
        super().__init__()
        self.trust_env = False
        self.gate = gate

    def send(self, request, **kw):
        allow_url(request.url, request.method)
        if type(self.gate) is not PaperGate:
            connection_release()
        self.gate.connected()
        if request.method != "GET":
            from policy import observer_only

            require(not observer_only(self.gate.j), "Cloud transport is GET-only")
            self.gate.consume(request.method, urlsplit(request.url).path, request.body)
            self.gate.dispatched = True
        kw.update(allow_redirects=False, timeout=(3.05, 8), verify=True, proxies={})
        r = super().send(request, **kw)
        require(not 300 <= r.status_code < 400, "Redirect refused")
        return r


def txt(s):
    return str(getattr(s, "value", s))


def build_request(cid, o):
    require(
        re.fullmatch(r"fp-[a-z0-9-]{4,42}", cid)
        and re.fullmatch(r"[A-Z]{1,5}([.-][A-Z]{1,2})?", o["symbol"]),
        "Invalid order identity",
    )
    qty = whole(o["qty"])
    require(
        qty > 0
        and o["time_in_force"] == "day"
        and not o.get("notional")
        and not o.get("extended_hours"),
        "Only regular day share orders",
    )
    common = {
        "symbol": o["symbol"],
        "qty": qty,
        "time_in_force": TimeInForce.DAY,
        "client_order_id": cid,
        "extended_hours": False,
    }
    if o["side"] == "buy":
        require(o["type"] == "limit" and o["order_class"] == "bracket", "Limit brackets required")
        stop, px, target = (
            number(o[k]) for k in ("stop_loss_stop_price", "limit_price", "take_profit_limit_price")
        )
        require(
            0 < stop < px < target and (target - px) + 1e-8 >= px - stop,
            "Unprotected or unfavorable entry",
        )
        require(qty * (px - stop) <= 50.000001 and qty * px <= 3750, "Strategy caps exceeded")
        return LimitOrderRequest(
            **common,
            side=OrderSide.BUY,
            order_class=OrderClass.BRACKET,
            limit_price=px,
            take_profit=TakeProfitRequest(limit_price=target),
            stop_loss=StopLossRequest(stop_price=stop),
        )
    require(o["side"] == "sell" and o["type"] == "market", "Unsupported sell")
    return MarketOrderRequest(**common, side=OrderSide.SELL)


def new_connection(gate=None, identity=None):
    if type(gate) is not PaperGate or identity is None:
        connection_release()
    gate.connected()
    require(identity.account == gate.account, "Paper binding mismatch")
    sdk = TradingClient(identity.key, identity.secret, paper=True, url_override=PAPER)
    sdk._session.close()
    sdk._session = PinnedSession(gate)
    sdk._retry = 0
    return AlpacaPaper(sdk, utcnow, gate)


class AlpacaPaper:
    def __init__(self, sdk, clock, gate=None):
        self.gate = gate
        self.sdk = sdk
        self.clock = clock
        self.verified = None
        self.last = None
        self.origin()

    def origin(self):
        require(
            self.sdk._base_url == PAPER and self.sdk._sandbox is True,
            "Paper endpoint and sandbox required",
        )
        if isinstance(self.sdk, TradingClient):
            if type(self.gate) is not PaperGate:
                connection_release()
            self.gate.connected()
            require(
                type(self.sdk._session) is PinnedSession
                and self.sdk._session.gate is self.gate
                and not self.sdk._session.trust_env
                and self.sdk._retry == 0,
                "Unpinned transport",
            )
        else:
            require(
                getattr(self.sdk, "offline_test_double", None) is True,
                "Only offline test doubles are accepted",
            )

    def eligible(self, symbol):
        self.origin()
        a = self.sdk.get_asset(symbol)
        return bool(
            a.symbol == symbol
            and txt(a.asset_class) == "us_equity"
            and txt(a.status) == "active"
            and a.tradable is True
        )

    def snapshot(self, unresolved=()):
        self.origin()
        self.verified = None
        self.last = None
        a = self.sdk.get_account()
        if self.gate:
            require(
                hashlib.sha256(str(a.id).encode()).hexdigest() == self.gate.account,
                "Account changed",
            )
        require(
            a.id
            and txt(a.status) == "ACTIVE"
            and a.trading_blocked is False
            and a.account_blocked is False
            and a.trade_suspended_by_user is False
            and a.currency == "USD",
            "Account unavailable",
        )
        require(number(a.cash) >= 0 and number(a.equity) > 0, "Invalid paper cash or equity")
        c = self.sdk.get_clock()
        now = parse_time(c.timestamp)
        d = eastern(now).date()
        dates = self.sdk.get_calendar(GetCalendarRequest(start=d, end=d))
        require(len(dates) <= 1 and (not dates or dates[0].date == d), "Unexpected session date")

        def ny(t):
            return t.replace(tzinfo=NY) if t.tzinfo is None else eastern(t)

        opens, closes = (ny(dates[0].open), ny(dates[0].close)) if dates else (None, None)
        if c.is_open:
            require(
                opens
                and opens <= now < closes
                and abs((parse_time(c.next_close) - closes).total_seconds()) < 2,
                "Calendar conflict",
            )
        positions = {}
        for p in self.sdk.get_all_positions():
            require(
                txt(p.asset_class) == "us_equity" and txt(p.side) == "long",
                "Unexpected or short position",
            )
            require(p.symbol not in positions, "Duplicate position")
            positions[p.symbol] = whole(p.qty)
        rows = self.sdk.get_orders(
            GetOrdersRequest(
                status=QueryOrderStatus.ALL,
                limit=500,
                nested=True,
                after=now - dt.timedelta(days=3) if self.gate else None,
            )
        )
        require(len(rows) < 500, "History page is full. Resolve pagination before proceeding.")
        indexed = {str(o.client_order_id): o for o in rows}
        require(len(indexed) == len(rows), "Ambiguous client order identity")
        if self.gate:
            working = self.sdk.get_orders(
                GetOrdersRequest(status=QueryOrderStatus.OPEN, limit=500, nested=True)
            )
            require(len(working) < 500, "Truncated open order set")
            for row in working:
                cid = str(row.client_order_id)
                require(cid not in indexed or indexed[cid].id == row.id, "Changed order identity")
                indexed[cid] = row
        for cid in unresolved:
            if cid not in indexed:
                item = self.sdk.get_order_by_client_id(cid)
                indexed[cid] = self.sdk.get_order_by_id(item.id, GetOrderByIdRequest(nested=True))
                require(str(indexed[cid].client_order_id) == cid, "Unresolved submission")
        orders = {}

        def add(o, parent=""):
            oid = str(o.id)
            f = whole(o.filled_qty or 0)
            require(
                o.qty is not None and txt(o.asset_class) == "us_equity",
                "Unrecognized order in paper account",
            )
            status = txt(o.status)
            require(
                status
                in (
                    "accepted",
                    "new",
                    "partially_filled",
                    "filled",
                    "done_for_day",
                    "canceled",
                    "expired",
                    "rejected",
                    "pending_cancel",
                    "pending_new",
                    "accepted_for_bidding",
                    "held",
                ),
                "Order requires reconciliation",
            )
            r = Order(
                oid,
                str(o.client_order_id),
                str(o.symbol),
                txt(o.side),
                status,
                whole(o.qty),
                f,
                number(o.filled_avg_price or 0),
                parse_time(o.filled_at or o.updated_at or o.submitted_at or o.created_at),
                txt(o.type),
                parent,
                number(o.stop_price or 0),
                number(o.limit_price or 0),
            )
            require(
                r.side in ("buy", "sell")
                and r.qty > 0
                and r.filled <= r.qty
                and (status != "filled" or r.filled == r.qty),
                "Invalid broker quantity or side",
            )
            if oid not in orders or parent:
                orders[oid] = r
            for child in o.legs or ():
                add(child, oid)

        for row in indexed.values():
            add(row)
        self.origin()
        if self.gate:
            lead = (now - self.clock()).total_seconds()
            if 0 < lead <= 2:
                time.sleep(lead + 0.005)
        require(fresh(now, self.clock(), 15), "Stale account snapshot or skewed clock")
        identity = hashlib.sha256(str(a.id).encode()).hexdigest()
        self.last = Snapshot(
            now,
            opens,
            closes,
            bool(c.is_open),
            number(a.cash),
            number(a.equity),
            positions,
            tuple(orders.values()),
            identity,
        )
        self.verified = now
        return self.last

    def ready(self):
        self.origin()
        require(
            self.verified is not None
            and fresh(self.verified, self.clock(), 15)
            and self.last.session,
            "Verify paper account, orders, positions and calendar before action",
        )
        require(self.clock() < self.last.closes, "Session ended")

    def submit(self, cid, o):
        if self.gate:
            self.gate.dispatched = False
        try:
            self._submit(cid, o)
        except Exception:
            # A pre-dispatch refusal is provably unsent. Every ambiguous network
            # result stays reserved until the broker resolves that client ID.
            if self.gate and not self.gate.dispatched:
                self.gate.j.abort_unsent(cid)
            raise

    def _submit(self, cid, o):
        self.ready()
        symbol = o["symbol"]
        if o["side"] == "buy":
            require(all(r.client != cid for r in self.last.orders), "Duplicate client order")
            require(
                self.eligible(symbol)
                and not self.last.positions
                and not any(r.open for r in self.last.orders),
                "Account no longer flat",
            )
            require(whole(o["qty"]) * number(o["limit_price"]) <= self.last.cash, "Cash only")
        else:
            require(
                0 < whole(o["qty"]) <= self.last.positions.get(symbol, 0)
                and not any(r.open and r.symbol == symbol for r in self.last.orders),
                "Sale must be covered and unreserved",
            )
        req = build_request(cid, o)
        self.ready()
        if self.gate:
            self.gate.prepare("POST", req.to_request_fields(), self.last)
        self.verified = None
        try:
            ans = self.sdk.submit_order(order_data=req)
        finally:
            if self.gate:
                self.gate.ticket = None
        require(str(ans.client_order_id) == cid, "Uncertain submission")

    def cancel(self, oid):
        self.ready()
        require(any(o.oid == oid and o.open for o in self.last.orders), "No matching working order")
        if self.gate:
            self.gate.prepare("DELETE", oid, self.last)
        self.verified = None
        try:
            self.sdk.cancel_order_by_id(oid)
        finally:
            if self.gate:
                self.gate.ticket = None
