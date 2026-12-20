"""Single-writer paper engine. All entry and exit decisions are deterministic."""

import datetime as dt
import json
from dataclasses import replace
from decimal import Decimal

import strategy
from policy import (
    BUDGET,
    SafetyError,
    config,
    connection_release,
    day,
    eastern,
    fresh,
    naive,
    number,
    require,
    whole,
)


class Engine:
    def __init__(self, journal, broker, feed, tools, clock, fee_bps=1.0):
        if journal.scope == "forward":
            from alpaca_link import AlpacaPaper
            from authorization import PaperGate

            if (
                type(broker) is not AlpacaPaper
                or type(broker.gate) is not PaperGate
                or broker.gate.j is not journal
            ):
                connection_release()
            broker.origin()
        else:
            require(getattr(broker, "test_only", False) is True, "Only test doubles in mock scope")
        self.j = journal
        self.b = broker
        self.feed = feed
        self.tools = tools
        self.clock = clock
        self.bps = fee_bps

    def mode(self):
        if self.j.get("emergency") == "1":
            return "emergency"
        return self.j.get("mode", "off")

    def control(self, cmd):
        require(cmd in ("start", "pause", "stop", "emergency"), "Unknown control")
        if cmd == "emergency":
            self.j.set("emergency", "1")
        elif cmd == "start":
            if self.j.scope == "forward":
                connection_release()
            require(self.mode() != "emergency", "Emergency latched")
            self.j.set("mode", "active")
        elif self.mode() != "off" and self.mode() != "emergency":
            self.j.set("mode", "paused" if cmd == "pause" else "stopping")
        self.j.event("control", self.mode(), self.clock())

    def refresh(self):
        known = self.j.intents()
        needed = [
            x["cid"]
            for x in known
            if x["status"] not in ("filled", "expired", "canceled", "rejected")
            or (x["side"] == "buy" and x["symbol"] in self.j.holdings())
        ]
        s = self.b.snapshot(needed)
        require(fresh(s.now, self.clock(), 15), "Broker clock stale")
        self.j.sync(s, self.bps)
        owned = self.j.owned()
        # An ambiguous response is never an invitation to resubmit.
        require(
            set(needed).issubset({o.client for o in s.orders if not o.parent}),
            "Missing broker acknowledgement",
        )
        require(self.j.holdings() == s.positions, "Position reconciliation needed")
        require(
            all(
                o.oid in owned
                for o in s.orders
                if o.open or (o.filled and day(o.updated) == day(s.now))
            ),
            "Outside activity in paper account",
        )
        require(len(s.positions) <= 1, "Unexpected additional exposure")
        if s.opens:
            self.j.session(day(s.now))
        return s

    def commissioning(self):
        return self.j.scope == "forward" and (self.j.get("one_shot") == "1" or not self.j.trades())

    def cash(self, s, cfg):
        closed = self.j.trades()
        net = sum(t["net"] for t in closed)
        # Never increase the strategy allocation based on the larger paper balance.
        return max(0, min(s.cash, s.equity, cfg["budget"], cfg["budget"] + net, BUDGET))

    def entry_window(self, s, cfg):
        local = eastern(s.now).time()
        state = self.tools.alerts.market_status(naive(s.now))
        return (
            s.session
            and s.now >= s.opens + dt.timedelta(minutes=20)
            and state["calendar_known"]
            and state["open"]
            and dt.time.fromisoformat(cfg["no_entries_before"])
            <= local
            <= dt.time.fromisoformat(cfg["no_entries_after"])
            and s.now <= s.closes - dt.timedelta(minutes=30)
            and s.now < s.flat_by(cfg)
        )

    def submit_entry(self, c):
        # Refresh after potentially expensive research. Never trust a cached PASS.
        cfg = config()
        s = self.refresh()
        require(self.mode() == "active" and self.entry_window(s, cfg), "Entries disabled")
        require(
            not s.positions and not any(o.open for o in s.orders), "Position or order already open"
        )
        require(strategy.qualifies(c), "No qualifying setup")
        require(c.symbol not in cfg["blocked"], "Blocked symbol")
        require(self.b.eligible(c.symbol), "Not an active tradable US equity")
        price, asof = self.feed.quote(c.symbol)
        require(
            fresh(asof, self.clock(), 60)
            and fresh(c.quoted, s.now, 60)
            and fresh(c.triggered, self.clock(), 120)
            and asof >= c.quoted,
            "Stale market data",
        )
        require(c.plan["stop"] < c.price <= c.plan["entry"] and price > 0, "Chased entry")
        c = replace(c, price=price, quoted=asof)
        cash = self.cash(s, cfg)
        sized_at = replace(s, now=self.clock())
        require(self.entry_window(sized_at, cfg), "Entry time expired")
        order = strategy.budget(self.tools, c, sized_at, cfg, cash)
        # Test actual execution only for a qualifying strategy signal. Never size up.
        if self.commissioning():
            require(whole(order["qty"]) >= 1, "No affordable share")
            order["qty"] = "1"
        rv, wire = strategy.risk_check(
            self.tools, order, sized_at, cfg, self.j.risk_state(), cash, price, asof
        )
        qty = whole(wire["qty"])
        limit, stop, target = [
            Decimal(str(wire[k]))
            for k in ("limit_price", "stop_loss_stop_price", "take_profit_limit_price")
        ]
        loss = qty * (limit - stop)
        cost = qty * limit
        require(
            (limit, stop, target)
            == tuple(Decimal(str(c.plan[k])) for k in ("entry", "stop", "target")),
            "Ticket differs from confirmed exit plan",
        )
        d = day(s.now)
        today = [a for a in self.j.intents() if a["session"] == d]
        buys = [a for a in today if a["side"] == "buy"]
        reserved = sum((Decimal(str(a["risk"])) for a in buys), Decimal(0))
        realized = sum(Decimal(str(t["net"])) for t in self.j.trades() if t["date"] == d)
        require(
            max(reserved, -realized) + loss <= Decimal(str(cfg["max_daily_loss_usd"])),
            "Daily loss capacity exhausted",
        )
        # Independent hard limits even if a skill returns an erroneous quantity.
        require(
            wire["symbol"] == c.symbol
            and wire["side"] == "buy"
            and wire["order_class"] == "bracket"
            and wire["type"] == "limit"
            and wire["time_in_force"] == "day"
            and qty > 0
            and stop > 0
            and stop < limit < target,
            "Unsupported entry type",
        )
        require(
            0 < loss <= min(50, cfg["max_loss_per_trade_usd"])
            and reserved + loss <= min(150, cfg["max_daily_loss_usd"])
            and (target - limit) / (limit - stop) >= Decimal(str(cfg["min_reward_risk"])),
            "Hard risk limit",
        )
        require(
            len(buys) < min(3, cfg["max_trades_per_day"])
            and len(today) < cfg["max_orders_per_day"]
            and all(a["symbol"] != c.symbol for a in buys),
            "Daily or duplicate limit",
        )
        require(
            float(cost)
            <= min(
                3750,
                cash * cfg["max_position_pct"] / 100,
                cfg["max_order_usd"],
                cash - cfg["budget"] * cfg["cash_buffer_pct"] / 100,
                s.cash,
            )
            and float(cost) >= cfg["min_order_usd"],
            "Cash or concentration violation",
        )
        cid = "fp-" + d.replace("-", "") + "-" + c.symbol.lower().replace(".", "-") + "-buy"
        detail = {
            "one_share_trial": self.commissioning(),
            "plan": c.plan,
            "evidence": c.evidence,
            "fingerprint": rv["fingerprint"],
            "quote": price,
            "max_loss": float(loss),
            "reward_risk": rv["reward_risk"],
            "warnings": rv.get("warnings", []),
        }
        require(
            self.mode() == "active"
            and fresh(s.now, self.clock(), 15)
            and fresh(asof, self.clock(), 60)
            and fresh(c.triggered, self.clock(), 120),
            "Entry interlock",
        )
        self.j.reserve(
            cid,
            "buy",
            c.symbol,
            s.now,
            qty,
            float(limit),
            float(loss),
            float(stop),
            float(target),
            detail,
        )
        if self.mode() != "active":
            self.j.abort_unsent(cid)
            raise SafetyError("Entry stopped")
        self.b.submit(cid, wire)
        self.j.event("submitted", cid, s.now)
        if self.j.get("one_shot") == "1":
            self.j.set("mode", "stopping")
        return "submitted"

    def cancel(self, o):
        if o.status == "pending_cancel":
            return "waiting for cancel"
        self.b.cancel(o.oid)
        self.j.event("cancel requested", o.symbol, self.clock())
        return "cancel requested"

    def close_position(self, s, sym, price, cfg):
        # Only after every working exit has been observed terminal and a new
        # broker snapshot confirms that there are shares left to sell.
        s = self.refresh()
        if not s.positions:
            return "flat"
        require(
            s.session and self.mode() in ("active", "paused", "stopping", "emergency"),
            "Exit disabled",
        )
        require(not any(o.open for o in s.orders), "Still awaiting cancellation")
        qty = whole(s.positions.get(sym, 0))
        require(qty > 0 and self.j.holdings() == {sym: qty}, "Cannot sell unowned shares")
        exits = [
            x
            for x in self.j.intents()
            if x["side"] == "sell" and x["symbol"] == sym and x["session"] == day(s.now)
        ]
        require(
            len(exits) < 2 and all(x["status"] in ("canceled", "expired") for x in exits),
            "Exit rejected or unresolved. Operator review required.",
        )
        order = {
            "symbol": sym,
            "side": "sell",
            "type": "market",
            "time_in_force": "day",
            "qty": str(qty),
        }
        rv, wire = strategy.risk_check(
            self.tools, order, s, cfg, self.j.risk_state(), self.cash(s, cfg), price
        )
        require(
            rv["kind"] == "exit"
            and wire["side"] == "sell"
            and wire["symbol"] == sym
            and wire["type"] == "market"
            and whole(wire["qty"]) == qty,
            "Unsafe exit",
        )
        cid = (
            "fp-"
            + day(s.now).replace("-", "")
            + "-"
            + sym.lower().replace(".", "-")
            + "-exit-"
            + str(len(exits) + 1)
        )
        self.j.reserve(cid, "sell", sym, s.now, qty, price, 0, 0, 0, {"warnings": rv["warnings"]})
        self.b.submit(cid, wire)
        self.j.event("closing", cid, s.now)
        return "closing"

    def manage(self, s, cfg):
        mode = self.mode()
        if not s.session:
            if mode == "stopping" and not s.positions and not any(o.open for o in s.orders):
                from authorization import disarm_flat

                disarm_flat(self.j)
            if s.positions:
                self.j.event("position outside hours", "operator attention", s.now)
            return "market closed"
        entries = [o for o in s.orders if o.open and o.side == "buy"]
        if entries:
            o = entries[0]
            row = next(a for a in self.j.intents() if a["cid"] == o.client)
            if (
                self.j.scope == "forward"
                and mode == "active"
                and not o.filled
                and o.status == "new"
                and json.loads(row["details"]).get("one_share_trial")
                and not self.j.get("cancel_trial")
            ):
                self.j.set("cancel_trial", o.client)
                return self.cancel(o)
            # A partial entry has no guaranteed active stop. Cancel the balance
            # and liquidate only confirmed residual shares after reconciliation.
            if (
                mode != "active"
                or o.filled
                or not fresh(row["created"], s.now, 60)
                or not self.entry_window(s, cfg)
            ):
                return self.cancel(o)
            return "pending entry"
        if not s.positions:
            if any(o.open for o in s.orders):
                return self.cancel(next(o for o in s.orders if o.open))
            if mode == "stopping":
                from authorization import disarm_flat

                disarm_flat(self.j)
            return "flat"
        sym, qty = next(iter(s.positions.items()))
        row = next(
            a for a in reversed(self.j.intents()) if a["symbol"] == sym and a["side"] == "buy"
        )
        plan = json.loads(row["details"])["plan"]
        legs = [o for o in s.orders if o.symbol == sym and o.open]
        if any(o.side == "sell" and not o.parent for o in legs):
            return "pending exit"
        protective = [
            o
            for o in legs
            if o.active
            and o.parent == row["broker_id"]
            and o.side == "sell"
            and o.kind in ("stop", "stop_limit")
            and o.stop >= row["stop"]
            and o.qty - o.filled == qty
        ]
        target = [
            o
            for o in legs
            if o.active
            and o.parent == row["broker_id"]
            and o.side == "sell"
            and o.kind == "limit"
            and abs(o.limit - row["target"]) < 0.005
            and o.qty - o.filled == qty
        ]
        px = None
        try:
            value, at = getattr(self.feed, "exit_quote", self.feed.quote)(sym)
            if fresh(at, self.clock(), 60) and number(value) > 0:
                px = value
        except Exception:
            self.j.event("quote unavailable", sym, s.now)
        try:
            rings = strategy.signals(self.tools, plan, s, px)
        except Exception:
            # Advisory alerts must never prevent emergency drains.
            rings = []
            self.j.event("alerts unavailable", sym, s.now)
        if rings:
            code = ",".join(rings)
            if self.j.get("last_alert") != code:
                self.j.event("alert", code, s.now)
                self.j.set("last_alert", code)
        drain = (
            mode in ("stopping", "emergency")
            or s.now >= s.flat_by(cfg)
            or row["session"] != day(s.now)
            or not (protective and target)
            or len(legs) != 2
        )
        if not drain:
            return "protected"
        # Avoid racing an in-flight stop / target with a new sell.
        if legs:
            if any(o.status == "pending_cancel" for o in legs):
                return "waiting for cancel"
            return self.cancel(legs[0])
        return self.close_position(s, sym, px, cfg)

    def tick(self):
        mode = self.mode()
        if mode == "off":
            return "off"
        if self.j.scope == "forward":
            self.b.gate.authorized()
        s = self.refresh()
        cfg = config()
        if self.j.get("one_shot") == "1" and mode in ("active", "paused"):
            if (
                mode == "paused"
                or not s.session
                or not fresh(self.j.get("one_shot_at"), self.clock(), 300)
                or sum(r["side"] == "buy" for r in self.j.intents())
                > int(self.j.get("one_shot_count"))
            ):
                self.j.set("mode", "stopping")
                mode = "stopping"
        observed = self.j.observed_session(s)
        if not s.session:
            if observed and not s.positions and not any(o.open for o in s.orders):
                self.j.session(day(s.now), complete=True)
                if self.j.scope != "forward":
                    level = self.feed.benchmark(day(s.now))
                    self.j.session(day(s.now), *(level or (None, None)), complete=True)
            return self.manage(s, cfg)
        if mode != "active" or s.positions or any(o.open for o in s.orders):
            return self.manage(s, cfg)
        if self.j.scope == "forward" and (
            self.j.get("data_ready") != "1" or self.j.get("validated") != "1"
        ):
            return "checking feeds"
        if not self.entry_window(s, cfg):
            return "entry window closed"
        token = eastern(s.now).strftime("%Y-%m-%d %H:") + str(eastern(s.now).minute // 5)
        if self.j.get("scan_slot") == token:
            return "already scanned"
        used = {
            r["symbol"]
            for r in self.j.intents()
            if r["side"] == "buy" and r["session"] == day(s.now)
        }
        if len(used) >= cfg["max_trades_per_day"]:
            return "daily entry cap"
        universe = self.feed.symbols()
        s = replace(s, now=self.clock())
        if not self.entry_window(s, cfg):
            return "entry window closed"
        hits = [
            t
            for t in strategy.scan(self.tools, universe, s.now, cfg)
            if t not in used and t not in cfg["blocked"]
        ]
        if hits or eastern(s.now).minute % 5 >= 2:
            self.j.set("scan_slot", token)
        self.j.event("scan", str(len(hits)), s.now)
        for sym in hits:
            if self.mode() != "active" or not fresh(s.now, self.clock(), 90):
                break
            stage = "quotes and bars"
            try:
                rec = universe[sym]
                if hasattr(self.feed, "enrich"):
                    stage = "news, filings or price data"
                    rec = self.feed.enrich(sym, rec)
                later = replace(s, now=self.clock())
                if not self.entry_window(later, cfg):
                    return "entry window closed"
                stage = "entry, research or simulation"
                candidate = strategy.analyze(self.tools, sym, rec, later, cfg)
            except Exception as e:
                self.j.event("skip / " + stage + " / " + type(e).__name__, sym, s.now)
                continue
            if not strategy.qualifies(candidate):
                evidence = candidate.evidence
                reason = (
                    "risk news tag"
                    if set(evidence["tags"]).intersection(
                        {"halt", "risk", "earnings", "regulatory", "legal", "deal"}
                    )
                    else "too few signals"
                    if evidence["prior_signals"] < 10
                    else "replay or history nonpositive"
                )
                self.j.event("rejected / " + reason, sym, s.now)
                continue
            prior = len(self.j.intents())
            try:
                return self.submit_entry(candidate)
            except SafetyError as error:
                if len(self.j.intents()) != prior:
                    raise
                safe = {
                    "Stale market data",
                    "Chased entry",
                    "Outside entry limits",
                    "Risk engine veto",
                    "Sizing declined",
                    "Daily loss capacity exhausted",
                    "Hard risk limit",
                    "Daily or duplicate limit",
                    "Cash or concentration violation",
                    "Entry interlock",
                    "Not an active tradable US equity",
                    "Stale signal or quote",
                    "Blocked symbol",
                }
                reason = str(error) if str(error) in safe else "pre-submit safety checks"
                self.j.event("rejected / " + reason, sym, self.clock())
                return "entry declined by safety checks"
        return "no qualifying setup"
