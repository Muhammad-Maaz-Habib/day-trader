"""Credential-free SDK contract tests. No TradingClient instance or HTTP transport."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from alpaca.trading.client import TradingClient

from alpaca_link import AlpacaPaper, allow_url
from journal import Journal
from policy import PAPER, day, require

# Fixed mock resource identifiers for SDK UUID validation. Never used for authentication.
ACCOUNT = "00000000-0000-4000-8000-000000000001"
ASSET = "00000000-0000-4000-8000-000000000002"
ORDER = "00000000-0000-4000-8000-000000000003"


class SDKReplay:
    offline_test_double = True
    _base_url = PAPER
    _sandbox = True
    _use_raw_data = False
    # Bind the installed SDK's real model/serialization methods to a non-network object.
    get_account = TradingClient.get_account
    get_clock = TradingClient.get_clock
    get_calendar = TradingClient.get_calendar
    get_orders = TradingClient.get_orders
    get_all_positions = TradingClient.get_all_positions
    get_order_by_client_id = TradingClient.get_order_by_client_id
    get_order_by_id = TradingClient.get_order_by_id
    get_asset = TradingClient.get_asset
    submit_order = TradingClient.submit_order
    cancel_order_by_id = TradingClient.cancel_order_by_id

    def __init__(self):
        self.now = datetime(2026, 10, 19, 14, 15, 20, tzinfo=UTC)
        self.rows = []
        self.calls = []

    def route(self, path, method):
        allow_url(self._base_url + "/v2" + path, method)
        self.calls.append((method, path))

    def get(self, path, data=None, **kw):
        self.route(path, "GET")
        if path == "/account":
            return {
                "id": ACCOUNT,
                "account_number": "MOCK",
                "currency": "USD",
                "account_blocked": False,
                "status": "ACTIVE",
                "trade_suspended_by_user": False,
                "trading_blocked": False,
                "equity": "5000",
                "cash": "5000",
            }
        if path == "/clock":
            return {
                "timestamp": self.now,
                "is_open": True,
                "next_open": self.now + timedelta(days=1),
                "next_close": self.now.replace(hour=20, minute=0, second=0),
            }
        if path == "/calendar":
            return [{"date": day(self.now), "open": "09:30", "close": "16:00"}]
        if path == "/positions":
            return []
        if path == "/orders":
            return [dict(x) for x in self.rows]
        if path in ("/orders:by_client_order_id", "/orders/" + ORDER):
            return dict(self.rows[0])
        if path == "/assets/TSLA":
            return dict(
                id=ASSET,
                symbol="TSLA",
                status="active",
                exchange="NASDAQ",
                tradable=True,
                marginable=False,
                shortable=False,
                fractionable=False,
                **{"class": "us_equity"},
            )
        raise AssertionError("Unexpected GET")

    def post(self, path, data, **kw):
        self.route(path, "POST")
        require(path == "/orders" and not self.rows, "Unexpected mock POST")
        require(
            data["qty"] == 1
            and data["order_class"] == "bracket"
            and data["type"] == "limit"
            and data["side"] == "buy"
            and data["time_in_force"] == "day"
            and not data.get("extended_hours")
            and data["take_profit"]["limit_price"] == 370.04
            and data["stop_loss"]["stop_price"] == 358.32,
            "Serialized SDK fields differ",
        )
        row = dict(
            data,
            id=ORDER,
            asset_id=ASSET,
            asset_class="us_equity",
            status="new",
            qty="1",
            filled_qty="0",
            created_at=self.now,
            updated_at=self.now,
            submitted_at=self.now,
            extended_hours=False,
        )
        self.rows.append(row)
        return dict(row)

    def delete(self, path, **kw):
        self.route(path, "DELETE")
        require(path == "/orders/" + ORDER, "Unexpected mock cancellation")
        self.rows[0].update(status="canceled", updated_at=self.now)


def lifecycle():
    sdk = SDKReplay()
    adapter = AlpacaPaper(sdk, lambda: sdk.now)
    cid = "fp-20261019-tsla-demo"
    trace = [
        "OFFLINE MOCK ONLY    /    No connection or account activity",
        "This checks SDK serialization and paper order tracking, independently of the strategy.",
    ]
    with TemporaryDirectory() as folder:
        j = Journal(Path(folder) / "mock.sqlite3", "mock")
        try:

            def observe():
                s = adapter.snapshot()
                j.sync(s, 1)
                return s

            s = observe()
            require(
                s.cash == 5000 and not s.positions and not s.orders and s.session,
                "Snapshot mismatch",
            )
            trace.append(
                "1. Mock cash, positions, order history, market clock and calendar verified."
            )
            order = {
                "symbol": "TSLA",
                "qty": 1,
                "side": "buy",
                "order_class": "bracket",
                "type": "limit",
                "time_in_force": "day",
                "limit_price": 364.18,
                "stop_loss_stop_price": 358.32,
                "take_profit_limit_price": 370.04,
            }
            j.reserve(cid, "buy", "TSLA", sdk.now, 1, 364.18, 5.86, 358.32, 370.04, {})
            adapter.submit(cid, order)
            trace.append(
                "2. SDK serialized a one-share TSLA limit bracket and submitted it to the in-memory mock."
            )
            sdk.now += timedelta(seconds=1)
            s = observe()
            x = s.orders[0]
            require(x.status == "new" and x.open and x.filled == 0, "Unexpected acknowledgment")
            by_id = sdk.get_order_by_client_id(cid)
            require(str(sdk.get_order_by_id(by_id.id).id) == x.oid, "Incorrect lookup")
            trace.append(
                "3. Poll and order-ID lookup confirmed status "
                + x.status
                + " with zero filled shares."
            )
            adapter.cancel(x.oid)
            trace.append("4. Requested cancellation on the mock broker.")
            sdk.now += timedelta(seconds=1)
            s = observe()
            require(
                s.orders[0].status == "canceled"
                and not s.orders[0].open
                and not s.positions
                and j.intents()[0]["status"] == "canceled"
                and not j.trades(),
                "Cancellation not reconciled",
            )
            trace.append(
                "5. Final status "
                + s.orders[0].status
                + ". Zero fills, zero positions, zero completed trades."
            )
            trace.append("No Alpaca dashboard order exists. Mock state discarded.")
        finally:
            j.close()
    return "\n".join(trace)
