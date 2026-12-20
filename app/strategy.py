"""Use installed Python skills directly. No model calls, browser automation or local ledger writes."""

import datetime as dt
import hashlib
import importlib.util
import json
import re
from dataclasses import dataclass
from types import SimpleNamespace as Args
from typing import Protocol

from policy import (
    NY,
    ROOT,
    SKILLS,
    day,
    eastern,
    fresh,
    naive,
    number,
    parse_time,
    require,
)

TOOLS = {
    "scanner": "scan",
    "news": "news",
    "analyst": "facts",
    "pelosi": "ptr",
    "entry": "entry",
    "exit": "exit",
    "timemachine": "timemachine",
    "budget": "size",
    "risk": "check",
    "broker": "ticket",
    "alerts": "alerts",
}


def load_tools(pack=SKILLS, manifest=ROOT / "installed-sha256.json"):
    verified = json.loads(manifest.read_text(encoding="utf8"))
    loaded = {}
    for key, f in TOOLS.items():
        name = "trader-" + key
        path = pack / name / (f + ".py")
        require(
            hashlib.sha256(path.read_bytes()).hexdigest() == verified[name][path.name],
            "Skill changed. Revalidate before starting.",
        )
        spec = importlib.util.spec_from_file_location("dt_" + key, path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        loaded[key] = mod
    return Args(**loaded)


@dataclass(frozen=True)
class Candidate:
    symbol: str
    plan: dict
    evidence: dict
    price: float
    quoted: dt.datetime
    triggered: dt.datetime


class MarketFeed(Protocol):
    def symbols(self) -> dict: ...
    def quote(self, symbol: str) -> tuple[float, dt.datetime]: ...
    def benchmark(self, date: str) -> tuple[float, float] | None: ...


class FileFeed:
    """Local immutable snapshots for a future approved data producer. Never requests a brokerage URL."""

    def __init__(self, folder):
        self.folder = folder

    def read(self):
        f = self.folder / "market.json"
        require(f.is_file() and f.stat().st_size <= 128 * 1024 * 1024, "No bounded market snapshot")
        return json.loads(f.read_text(encoding="utf8"))

    def symbols(self):
        records = self.read()["symbols"]
        require(isinstance(records, dict) and len(records) <= 1000, "Invalid universe")
        return records

    def quote(self, symbol):
        q = self.read()["symbols"][symbol]["quote"]
        return number(q["price"]), parse_time(q["at"])

    def benchmark(self, date):
        path = self.folder / "sp500.json"
        if not path.exists():
            return None
        levels = json.loads(path.read_text(encoding="utf8"))
        require(levels["series"] == "S&P 500 price index", "Wrong benchmark")
        pair = levels["sessions"].get(date)
        if pair is None:
            return None
        require(
            isinstance(pair, list) and len(pair) == 2 and all(number(x) > 0 for x in pair),
            "Invalid benchmark pair",
        )
        return tuple(map(float, pair))


def scan(tools, universe, now, cfg):
    sc = tools.scanner
    data = {}
    for ticker, rec in universe.items():
        if not re.fullmatch("[A-Z]{1,5}([.-][A-Z]{1,2})?", ticker):
            continue
        q = rec["quote"]
        if not fresh(q["at"], now, 60) or number(q["price"]) <= 0:
            continue
        chart = rec["intraday"]
        meta = chart["chart"]["result"][0]["meta"]
        if meta["symbol"] != ticker.replace(".", "-") or meta["dataGranularity"] != "5m":
            continue
        data[ticker] = sc.parse_chart(chart, ticker)
    if not data:
        return []
    d, cut = sc.orb_window(naive(now), None, 15, sc.parse_hhmm(cfg["no_entries_after"]))
    hits, _counts, failures = sc.scan_orb(data, sorted(data), d, cut, 15, min_price=5)
    return [r["symbol"] for r in hits if r["symbol"] not in failures]


def research(tools, symbol, rec, now):
    require(fresh(rec["news_at"], now, 900), "Stale news snapshot")
    n = tools.news
    items = n.parse_rss(rec["rss"].encode("utf8"), symbol)
    if rec.get("filings"):
        items += n.parse_sec_atom(rec["filings"].encode("utf8"), symbol)
    require(any(i["time"] and i["time"] <= now for i in items), "No dated research available")
    stories = n.select(
        n.tag(n.dedupe([i for i in items if i["time"] and i["time"] <= now]), {symbol: ""}),
        {},
        now,
        12,
        True,
    )
    tags = sorted({tag for story in stories for tag in story.get("tags", [])})
    require(fresh(rec["facts_at"], now, 7 * 86400), "Stale financial snapshot")
    require(
        rec["facts_symbol"] == symbol and int(rec["issuer_cik"]) == int(rec["facts"]["cik"]) > 0,
        "Mismatched issuer",
    )
    facts = tools.analyst.metrics_row(symbol, tools.analyst.analyse(rec["facts"]))
    require(
        facts.get("period_end") and facts.get("revenue_ttm") is not None,
        "Insufficient financial history",
    )
    end = dt.date.fromisoformat(facts["period_end"])
    require(0 <= (eastern(now).date() - end).days <= 190, "Stale filing period")
    # Disclosures are public, delayed context. Never an entry signal or a recommendation.
    disclosures = []
    for report in rec.get("disclosures", []):
        if dt.date.fromisoformat(report["filed"]) > eastern(now).date():
            continue
        parsed = tools.pelosi.parse_ptr_text(report["text"], filed=report["filed"])
        for row in parsed.get("rows", []):
            if row.get("ticker") == symbol:
                disclosures.append(report["filed"])
    return {
        "headline_count": len(stories),
        "tags": tags,
        "period_end": facts["period_end"],
        "revenue_ttm": facts["revenue_ttm"],
        "net_income_ttm": facts["net_income_ttm"],
        "delayed_public_filings": disclosures,
    }


def analyze(tools, symbol, rec, s, cfg):
    ev = research(tools, symbol, rec, s.now)
    now = naive(s.now)
    chart = tools.entry.parse_chart(json.dumps(rec["intraday"]), symbol)
    result = tools.entry.evaluate(chart, now, cfg=cfg)
    require(result["status"] == "triggered", "No closed-bar trigger")
    inp = tools.entry.entry_doc(result, now)
    tm = result["trigger"]["close_time"]
    triggered = dt.datetime.fromisoformat(inp["date"] + "T" + tm).replace(tzinfo=NY)
    require(fresh(triggered, s.now, 120), "Old or future breakout")
    r = inp["opening_range"]
    until = eastern(s.flat_by(cfg)).strftime("%H:%M")
    a = Args(
        symbol=symbol,
        entry=inp["price"],
        time=inp["time"],
        entry_bar=inp["bar_index"],
        from_path=None,
        side="buy",
        date=inp["date"],
        interval="5m",
        or_high=r["high"],
        or_low=r["low"],
        or_minutes=15,
        setup="orb",
        config=str(ROOT / "config" / "strategy.json"),
        flat_by=until,
        stop="or-mid",
        target="1R",
        now=None,
        offline=None,
    )
    plan, warnings = tools.exit.build_plan(a, now)
    require(not warnings, "Exit plan warnings")
    meta = rec["history"]["chart"]["result"][0]["meta"]
    require(
        meta["symbol"] == symbol.replace(".", "-") and meta["dataGranularity"] == "5m",
        "Wrong replay instrument or frequency",
    )
    history = tools.timemachine.time_machine(
        json.dumps(rec["history"]),
        tools.timemachine.normalize_plan(plan),
        now,
        10000,
        19,
        2,
        until,
        "snapshot",
    )
    require(not history.get("warnings"), "Inconsistent replay data")
    mc, hist = history["mc"], history["history"]
    ev.update(
        seed=19,
        replays=10000,
        sessions=mc["pool_sessions"],
        mc_R=mc["avg_R"],
        historical_R=hist.get("avg_R"),
        prior_signals=len(hist.get("trades", [])),
    )
    return Candidate(
        symbol, plan, ev, number(rec["quote"]["price"]), parse_time(rec["quote"]["at"]), triggered
    )


def qualifies(c):
    e = c.evidence
    # Conservative research defaults. Historical performance never guarantees future results.
    return (
        not set(e["tags"]).intersection({"halt", "risk", "earnings", "regulatory", "legal", "deal"})
        and e["prior_signals"] >= 10
        and e["mc_R"] is not None
        and number(e["mc_R"]) > 0
        and e["historical_R"] is not None
        and number(e["historical_R"]) > 0
    )


def budget(tools, c, s, cfg, available):
    require(fresh(c.quoted, s.now, 60) and fresh(c.triggered, s.now, 120), "Stale signal or quote")
    require(
        day(s.now) == c.plan["date"] and c.symbol == c.plan["symbol"] and c.plan["side"] == "buy",
        "Invalid plan",
    )
    # A limit at the planned entry bounds the cost. Never chase a higher quote.
    require(c.plan["stop"] < c.price <= c.plan["entry"] < c.plan["target"], "Outside entry limits")
    sizing = tools.budget.size_trade(
        c.plan, cfg, limit=c.plan["entry"], cash=available, today=day(s.now)
    )
    o = tools.budget.bracket_order(sizing)
    require(o and not sizing["refusal"], "Sizing declined")
    return o


def risk_check(tools, order, s, cfg, state, cash, price, quoted=None):
    sym = order["symbol"]
    portfolio = {
        "cash": cash,
        "positions": [{"ticker": t, "shares": n, "price": price} for t, n in s.positions.items()],
    }
    prices = {sym: price} if price else {}
    risk = tools.risk.check(
        [order],
        cfg,
        portfolio,
        prices,
        state,
        day(s.now),
        naive(s.now),
        {sym: naive(quoted or s.now)},
    )
    rv = risk["results"][0]
    require(risk["paper"] and not risk["block"] and rv["verdict"] == "PASS", "Risk engine veto")
    require(rv["fingerprint"] == tools.broker.fingerprint(order), "Ticket fingerprint mismatch")
    # Broker skill only formats and validates a proposal. It never records a simulated local fill here.
    ticket = tools.broker.ticket_json(order, 1, cfg, risk, state, day(s.now))
    require(
        ticket["paper"] and ticket["ready"] and ticket["fingerprint"] == rv["fingerprint"],
        "Unverified ticket",
    )
    return rv, ticket["tool_input"]


def signals(tools, plan, s, price):
    now = naive(s.now)
    rules = tools.alerts.rules_from_plan(plan)
    status = tools.alerts.market_status(now)
    quotes = {plan["symbol"]: {"price": price}} if price else {}
    rings, _ = tools.alerts.evaluate(rules, quotes, status, {}, now)
    return [r["id"] for r in rings]
