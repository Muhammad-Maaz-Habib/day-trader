"""Continuous IEX polling and on-demand, point-in-time research for the installed skills."""

import datetime as dt
import email.utils
import re
import time
import xml.etree.ElementTree as ET
from urllib.parse import urlsplit

import requests

from policy import UTC, day, eastern, fresh, number, parse_time, require, utcnow

# Stable starter universe. SEC submissions must independently confirm each mapping.
ISSUERS = {
    "AAPL": 320193,
    "MSFT": 789019,
    "TSLA": 1318605,
    "NVDA": 1045810,
    "AMD": 2488,
    "AMZN": 1018724,
    "GOOGL": 1652044,
    "META": 1326801,
    "JPM": 19617,
    "NFLX": 1065280,
    "CRM": 1108524,
    "PLTR": 1321655,
}
DATA = "https://data.alpaca.markets"
PATHS = {"/v2/stocks/bars", "/v2/stocks/quotes/latest", "/v1beta1/news"}
PUBLIC = {
    "data.sec.gov": r"/(api/xbrl/companyfacts|submissions)/CIK[0-9]{10}\.json",
    "query1.finance.yahoo.com": r"/v8/finance/chart/%5EGSPC",
    "fred.stlouisfed.org": r"/graph/fredgraph.csv",
}


def session():
    s = requests.Session()
    s.trust_env = False
    s.headers["User-Agent"] = "CodexDayTrader/1.0 (individual research; local Windows client)"
    return s


def fetch(s, url, params, headers=None, timeout=8, as_text=False):
    parsed = urlsplit(url)
    require(
        parsed.scheme == "https" and not parsed.fragment and not parsed.query,
        "Fixed HTTPS routes only",
    )
    if headers is None:
        require(
            parsed.netloc in PUBLIC and re.fullmatch(PUBLIC[parsed.netloc], parsed.path),
            "Unsupported public source",
        )
    else:
        require(
            parsed.netloc == "data.alpaca.markets" and parsed.path in PATHS,
            "Invalid market-data host",
        )
    require(not s.trust_env, "No ambient credentials")
    with s.get(
        url,
        params=params,
        headers=headers,
        timeout=(4, timeout),
        allow_redirects=False,
        verify=True,
    ) as r:
        require(r.status_code == 200 and len(r.content) < 50_000_000, "Data unavailable")
        return r.text if as_text else r.json()


class MarketClient:
    def __init__(self, identity):
        self.s = session()
        self._key = identity.key
        self._secret = identity.secret

    def get(self, path, **params):
        require(path in PATHS, "Market route refused")
        return fetch(
            self.s,
            DATA + path,
            params,
            {"APCA-API-KEY-ID": self._key, "APCA-API-SECRET-KEY": self._secret},
        )

    def close(self):
        self._key = self._secret = ""
        self.s.close()


def chart(symbol, bars, now):
    by_time = {}
    for b in bars:
        stamp = parse_time(b["t"])
        t = eastern(stamp).time()
        if not dt.time(9, 30) <= t < dt.time(16) or stamp + dt.timedelta(minutes=5) > now:
            continue
        require(int(stamp.timestamp()) % 300 == 0, "Off-grid bar")
        o, h, l, c, vol = (number(b[k]) for k in ("o", "h", "l", "c", "v"))
        require(0 < l <= min(o, c) <= max(o, c) <= h and vol >= 0, "Invalid bar")
        by_time[int(stamp.timestamp())] = (o, h, l, c, int(vol))
    require(by_time, "No closed bars")
    ts = sorted(by_time)
    q = {
        k: [by_time[i][n] for i in ts]
        for n, k in enumerate(("open", "high", "low", "close", "volume"))
    }
    return {
        "chart": {
            "result": [
                {
                    "meta": {
                        "symbol": symbol,
                        "dataGranularity": "5m",
                        "regularMarketTime": int(now.timestamp()),
                        "regularMarketPrice": q["close"][-1],
                        "regularMarketVolume": sum(q["volume"]),
                    },
                    "timestamp": ts,
                    "indicators": {"quote": [q]},
                }
            ],
            "error": None,
        }
    }


def news_xml(symbol, stories, now):
    rss = ET.Element("rss")
    channel = ET.SubElement(rss, "channel")
    count = 0
    for item in stories:
        when = parse_time(item["created_at"])
        if symbol not in item["symbols"] or when > now or not item.get("headline"):
            continue
        article = ET.SubElement(channel, "item")
        for k, v in [
            ("title", item["headline"]),
            ("link", item.get("url") or "urn:news:" + str(item["id"])),
            ("description", item.get("summary") or ""),
            ("pubDate", email.utils.format_datetime(when)),
        ]:
            ET.SubElement(article, k).text = str(v)
        count += 1
    require(count > 0, "No research evidence")
    return ET.tostring(rss, encoding="unicode")


def iso(t):
    return t.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class ContinuousFeed:
    def __init__(self, client, clock=utcnow):
        self.client = client
        self.clock = clock
        self.public = session()
        self.facts = {}
        self.histories = {}
        self.latest = {}
        self.current = {}
        self.last_sec = 0.0
        self.probes = set()

    def close(self):
        self.client.close()
        self.public.close()

    def quotes(self, symbols):
        require(symbols and all(sym in ISSUERS for sym in symbols), "Outside universe")
        raw = self.client.get("/v2/stocks/quotes/latest", symbols=",".join(symbols), feed="iex")[
            "quotes"
        ]
        values = {}
        for name, q in raw.items():
            if name not in symbols or not q:
                continue
            bid, ask = number(q["bp"]), number(q["ap"])
            at = parse_time(q["t"])
            if 0 < bid <= ask:
                values[name] = {"price": ask, "bid": bid, "at": at}
        require(values, "No two-sided IEX quotes")
        self.latest.update(values)
        self.probes.add("quotes")
        return values

    def quote(self, symbol):
        q = self.quotes([symbol])[symbol]
        return q["price"], q["at"]

    def exit_quote(self, symbol):
        q = self.quotes([symbol])[symbol]
        return q["bid"], q["at"]

    def bars(self, symbols, start, end):
        require(symbols and all(t in ISSUERS for t in symbols), "Outside universe")
        out = {sym: [] for sym in symbols}
        opts = dict(
            symbols=",".join(symbols),
            timeframe="5Min",
            feed="iex",
            adjustment="split",
            start=iso(start),
            end=iso(end),
            sort="asc",
            limit=10000,
        )
        for _ in range(8):
            data = self.client.get("/v2/stocks/bars", **opts)
            for symbol, rows in (data["bars"] or {}).items():
                require(symbol in out, "Unexpected bar symbol")
                out[symbol].extend(rows)
            token = data.get("next_page_token")
            if not token:
                if any(out.values()):
                    self.probes.add("bars")
                return out
            require(type(token) is str and len(token) < 2048, "Bad continuation")
            opts["page_token"] = token
        raise ValueError("Truncated historical bars")

    def symbols(self):
        now = self.clock()
        start = eastern(now).replace(hour=9, minute=30, second=0, microsecond=0)
        rows = self.bars(list(ISSUERS), start, now)
        quotes = self.quotes(list(ISSUERS))
        now = self.clock()
        out = {}
        for name, q in quotes.items():
            if not rows[name] or not fresh(q["at"], now, 60):
                continue
            try:
                doc = chart(name, rows[name], now)
            except (ValueError, KeyError):
                continue
            out[name] = {"quote": q, "intraday": doc}
        self.current = rows
        return out

    def news(self, sym):
        now = self.clock()
        items = self.client.get(
            "/v1beta1/news",
            symbols=sym,
            start=iso(now - dt.timedelta(days=7)),
            end=iso(now),
            limit=50,
            sort="desc",
            include_content="false",
        )["news"]
        xml = news_xml(sym, items, self.clock())
        self.probes.add("news")
        return xml

    def sec(self, path):
        time.sleep(max(0, 0.35 - (time.monotonic() - self.last_sec)))
        self.last_sec = time.monotonic()
        return fetch(self.public, "https://data.sec.gov" + path, {}, timeout=18)

    def company(self, sym):
        now = self.clock()
        old = self.facts.get(sym)
        if old and fresh(old[0], now, 86400):
            return old
        cik = ISSUERS[sym]
        name = f"CIK{cik:010d}.json"
        issuer = self.sec("/submissions/" + name)
        require(sym in issuer["tickers"] and int(issuer["cik"]) == cik, "SEC symbol mismatch")
        data = self.sec("/api/xbrl/companyfacts/" + name)
        require(int(data["cik"]) == cik, "SEC facts mismatch")
        self.facts[sym] = (self.clock(), data)
        self.probes.add("financials")
        return self.facts[sym]

    def history(self, sym):
        now = self.clock()
        key = (day(now), sym)
        if key not in self.histories:
            midnight = eastern(now).replace(hour=0, minute=0, second=0, microsecond=0)
            rows = self.bars([sym], midnight - dt.timedelta(days=87), midnight)[sym]
            require(rows, "No replay history")
            self.histories = {k: v for k, v in self.histories.items() if k[0] == key[0]}
            self.histories[key] = rows
        return self.histories[key]

    def enrich(self, sym, record):
        history = self.history(sym)
        retrieved, facts = self.company(sym)
        rss = self.news(sym)
        now = self.clock()
        q = self.quotes([sym])[sym]
        return dict(
            record,
            history=chart(sym, history + self.current[sym], now),
            facts=facts,
            facts_symbol=sym,
            facts_at=retrieved,
            issuer_cik=ISSUERS[sym],
            rss=rss,
            news_at=now,
            quote=q,
        )

    def preflight(self):
        self.quotes(list(ISSUERS))
        if "bars" not in self.probes:
            history = self.history("AAPL")
            chart("AAPL", history, self.clock())
        if "news" not in self.probes:
            self.news("AAPL")
        return True

    def benchmark(self, date):
        from reporting import prices

        return prices().get(date)
