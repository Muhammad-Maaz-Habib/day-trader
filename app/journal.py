"""Durable intents, broker fill deltas and performance. No sampled performance data."""

import json
import math
import sqlite3
import statistics
from pathlib import Path

from policy import BUDGET, VERSION, day, dt, number, parse_time, require, utcnow


def stamp(t):
    return parse_time(t).isoformat()


SCHEMA = """
CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY,v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events(at TEXT,kind TEXT,detail TEXT);
CREATE TABLE IF NOT EXISTS intents(
 cid TEXT PRIMARY KEY, session TEXT, created TEXT, symbol TEXT, side TEXT, qty INTEGER,
 risk REAL, reference REAL, stop REAL,target REAL,strategy TEXT, status TEXT, broker_id TEXT,
 details TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS one_buy ON intents(session,symbol) WHERE side='buy';
CREATE TABLE IF NOT EXISTS observations(
 oid TEXT PRIMARY KEY, owner TEXT NOT NULL, symbol TEXT, side TEXT,status TEXT,qty INTEGER,filled INTEGER,
 notional REAL,updated TEXT,kind TEXT);
CREATE TABLE IF NOT EXISTS fills(
 seq INTEGER PRIMARY KEY,oid TEXT,cumulative INTEGER,owner TEXT,at TEXT,session TEXT,symbol TEXT,side TEXT,
 qty INTEGER,price REAL,cost REAL,slippage REAL,strategy TEXT,UNIQUE(oid,cumulative));
CREATE TABLE IF NOT EXISTS sessions(
 day TEXT PRIMARY KEY,benchmark REAL,complete INTEGER DEFAULT 0,previous REAL);
CREATE TABLE IF NOT EXISTS snapshots(
 at TEXT PRIMARY KEY,cash REAL,equity REAL,positions TEXT,open_orders INTEGER);
"""


def connect(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=5)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=FULL")
    db.executescript(SCHEMA)
    return db


class Journal:
    def __init__(self, path, scope):
        self.db = connect(path)
        require(scope in ("mock", "forward"), "Invalid journal scope")
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO settings VALUES('scope',?)", (scope,))
        if self.get("scope") != scope:
            self.db.close()
            require(False, "Cannot mix paper and mock journals")
        self.scope = scope

    def close(self):
        self.db.close()

    def get(self, k, default=""):
        row = self.db.execute("SELECT v FROM settings WHERE k=?", (k,)).fetchone()
        return row[0] if row else default

    def set(self, k, v):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (k, str(v)))

    def event(self, kind, detail="", t=None):
        # Only codes, counts and instrument names belong here. Never store exception text.
        with self.db:
            self.db.execute(
                "INSERT INTO events VALUES(?,?,?)", (stamp(t or utcnow()), kind, detail)
            )

    def intents(self):
        return [dict(x) for x in self.db.execute("SELECT * FROM intents ORDER BY created,cid")]

    def reserve(
        self, cid, side, symbol, t, qty, reference, risk, stop, target, details, strategy=VERSION
    ):
        # Commit before the broker call. Never replay a POST after an uncertain response.
        with self.db:
            self.db.execute(
                "INSERT INTO intents VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    cid,
                    day(t),
                    stamp(t),
                    symbol,
                    side,
                    qty,
                    risk,
                    reference,
                    stop,
                    target,
                    strategy,
                    "uncertain",
                    "",
                    json.dumps(details, allow_nan=False, sort_keys=True),
                ),
            )

    def abort_unsent(self, cid):
        # Only used if the operator interlock fires before calling the broker.
        with self.db:
            self.db.execute(
                "UPDATE intents SET status='canceled' WHERE cid=? AND status='uncertain' AND broker_id=''",
                (cid,),
            )

    def sync(self, s, fee_bps):
        require(0 <= number(fee_bps) <= 100, "Invalid cost assumption")
        db = self.db
        intents = {a["cid"]: a for a in self.intents()}
        owners = {x["broker_id"]: x["cid"] for x in intents.values() if x["broker_id"]}
        for o in s.orders:
            if o.client in intents:
                require(not o.parent, "Unexpected bracket client identifier")
                require(
                    not intents[o.client]["broker_id"] or intents[o.client]["broker_id"] == o.oid,
                    "Order identity changed",
                )
                owners[o.oid] = o.client
        with db:
            db.execute("INSERT OR IGNORE INTO settings VALUES('account_binding',?)", (s.account,))
            require(self.get("account_binding") == s.account, "Different paper account")
            # Parse every fill cumulatively so polling and restarts cannot count it twice.
            for o in sorted(s.orders, key=lambda x: (x.updated, x.side != "buy")):
                cid = owners.get(o.parent or o.oid)
                if not cid:
                    continue
                a = intents[cid]
                require(
                    a["symbol"] == o.symbol
                    and (
                        o.side == "sell" if o.parent else a["side"] == o.side and a["qty"] == o.qty
                    ),
                    "Unrecognized broker order",
                )
                if not o.parent:
                    require(
                        (
                            o.side == "buy"
                            and o.kind == "limit"
                            and abs(o.limit - a["reference"]) < 0.005
                        )
                        or (o.side == "sell" and o.kind == "market"),
                        "Broker order differs from recorded intent",
                    )
                    db.execute(
                        "UPDATE intents SET status=?,broker_id=? WHERE cid=?",
                        (o.status, o.oid, cid),
                    )
                prior = db.execute("SELECT * FROM observations WHERE oid=?", (o.oid,)).fetchone()
                count = prior["filled"] if prior else 0
                prev = prior["notional"] if prior else 0
                value = o.avg * o.filled
                require(
                    o.filled >= count and o.filled <= o.qty and (not o.filled or o.avg > 0),
                    "Invalid cumulative fill",
                )
                if o.filled > count:
                    n = o.filled - count
                    px = (value - prev) / n
                    require(number(px) > 0, "Invalid fill price")
                    ref = (o.stop or o.limit) if o.parent else a["reference"]
                    slip = (px - ref) * n * (1 if o.side == "buy" else -1) if ref else None
                    db.execute(
                        "INSERT INTO fills(oid,cumulative,owner,at,session,symbol,side,qty,price,cost,slippage,strategy) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            o.oid,
                            o.filled,
                            cid,
                            stamp(o.updated),
                            day(o.updated),
                            o.symbol,
                            o.side,
                            n,
                            px,
                            px * n * fee_bps / 10000,
                            slip,
                            a["strategy"],
                        ),
                    )
                else:
                    require(
                        abs(prev - value) < 0.005, "Broker corrected a fill. Reconciliation needed."
                    )
                db.execute(
                    "INSERT OR REPLACE INTO observations VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        o.oid,
                        cid,
                        o.symbol,
                        o.side,
                        o.status,
                        o.qty,
                        o.filled,
                        value,
                        stamp(o.updated),
                        o.kind,
                    ),
                )
            db.execute(
                "INSERT OR REPLACE INTO snapshots VALUES(?,?,?,?,?)",
                (
                    stamp(s.now),
                    s.cash,
                    s.equity,
                    json.dumps(s.positions),
                    sum(1 for o in s.orders if o.open),
                ),
            )
            db.execute("DELETE FROM snapshots WHERE at < ?", (stamp(s.now - dt.timedelta(days=8)),))

    def owned(self):
        return {
            row["oid"]: row["owner"]
            for row in self.db.execute("SELECT oid,owner FROM observations")
        }

    def holdings(self):
        return {
            r[0]: r[1]
            for r in self.db.execute(
                "SELECT symbol,SUM(CASE side WHEN 'buy' THEN qty ELSE -qty END) n FROM fills GROUP BY symbol HAVING n!=0"
            )
        }

    def risk_state(self):
        orders = [
            {
                "date": i["session"],
                "symbol": i["symbol"],
                "side": i["side"],
                "qty": str(i["qty"]),
                "kind": "entry" if i["side"] == "buy" else "exit",
                "status": "placed",
                "max_loss": i["risk"],
            }
            for i in self.intents()
        ]
        # Broker-managed bracket sales also count when evaluating prior round trips.
        legs = self.db.execute("""SELECT f.session,f.symbol,SUM(f.qty) n FROM fills f
            JOIN intents i ON i.cid=f.owner WHERE f.side='sell' AND i.side='buy'
            GROUP BY f.session,f.symbol,f.oid""")
        orders.extend(
            {
                "date": r["session"],
                "symbol": r["symbol"],
                "side": "sell",
                "qty": str(r["n"]),
                "kind": "exit",
                "status": "filled",
                "max_loss": 0,
            }
            for r in legs
        )
        return {"orders": orders}

    def observed_session(self, s):
        # Never extrapolate an unobserved day to a zero return. Count only
        # days observed within two minutes of each bell and without large gaps.
        if not s.opens or not s.closes or s.now < s.opens:
            return False
        d = day(s.now)
        key = "coverage:" + d
        prior = json.loads(self.get(key, "{}"))
        if s.session:
            gap = (s.now - parse_time(prior["at"] if prior else s.opens)).total_seconds()
            ok = prior.get("ok", True) and 0 <= gap <= 120
            self.set(key, json.dumps({"at": stamp(s.now), "ok": ok}))
            return False
        return bool(
            prior.get("ok")
            and s.now >= s.closes
            and 0 <= (s.closes - parse_time(prior["at"])).total_seconds() <= 120
        )

    def session(self, d, level=None, previous=None, complete=False):
        if level is not None:
            require(number(level) > 0 and number(previous) > 0, "Invalid S&P 500 index prices")
        with self.db:
            self.db.execute(
                """INSERT INTO sessions VALUES(?,?,?,?) ON CONFLICT(day) DO UPDATE SET
               benchmark=COALESCE(excluded.benchmark,benchmark),previous=COALESCE(excluded.previous,previous),
               complete=MAX(excluded.complete,complete)""",
                (d, level, int(complete), previous),
            )

    def trades(self):
        # Each trade is one cycle from flat to long and back to flat. No short ledger.
        opened = {}
        closed = []
        for r in self.db.execute(
            "SELECT * FROM fills ORDER BY at, CASE side WHEN 'buy' THEN 0 ELSE 1 END,seq"
        ):
            ticker = r["symbol"]
            pos = opened.setdefault(
                ticker,
                {
                    "symbol": ticker,
                    "opened": r["at"],
                    "strategy": r["strategy"],
                    "held": 0,
                    "qty": 0,
                    "basis": 0.0,
                    "proceeds": 0.0,
                    "cost": 0.0,
                    "slippage": 0.0,
                },
            )
            if r["side"] == "buy":
                pos["held"] += r["qty"]
                pos["qty"] += r["qty"]
                pos["basis"] += r["qty"] * r["price"]
            else:
                pos["held"] -= r["qty"]
                pos["proceeds"] += r["qty"] * r["price"]
                require(pos["held"] >= 0, "Unreconciled sale")
            pos["cost"] += r["cost"]
            if pos["slippage"] is not None:
                pos["slippage"] = None if r["slippage"] is None else pos["slippage"] + r["slippage"]
            if pos["held"] == 0:
                pos.update(closed=r["at"], date=r["session"], gross=pos["proceeds"] - pos["basis"])
                pos["net"] = pos["gross"] - pos["cost"]
                closed.append(opened.pop(ticker))
        return closed

    def report(self, through=None):
        closed = [r for r in self.trades() if not through or r["date"] <= through]

        def metrics(trades):
            vals = [t["net"] for t in trades]
            wins = [v for v in vals if v > 0]
            losses = [v for v in vals if v < 0]
            return {
                "trades": len(vals),
                "win_rate": len(wins) / len(vals) if vals else None,
                "average_win": statistics.mean(wins) if wins else None,
                "average_loss": statistics.mean(losses) if losses else None,
                "profit_factor": sum(wins) / -sum(losses) if losses else None,
                "expectancy": statistics.mean(vals) if vals else None,
                "gross": sum(t["gross"] for t in trades) if vals else None,
                "net": sum(vals) if vals else None,
                "modeled_costs": sum(t["cost"] for t in trades) if vals else None,
                "adverse_slippage": sum(t["slippage"] for t in trades)
                if vals and all(t["slippage"] is not None for t in trades)
                else None,
            }

        sessions = {
            s["day"]: dict(s)
            for s in self.db.execute("SELECT * FROM sessions ORDER BY day")
            if not through or s["day"] <= through
        }
        days = {d: 0.0 for d, s in sessions.items() if s["complete"]}
        equity = peak = BUDGET
        draw = 0
        for t in closed:
            days[t["date"]] = days.get(t["date"], 0) + t["net"]
            equity += t["net"]
            peak = max(equity, peak)
            draw = max(draw, 1 - equity / peak)
        running = BUDGET
        cumulative = {}
        rets = []
        bench = 1.0
        paired = 1.0
        count = 0
        for d, v in sorted(days.items()):
            change = v / running if running > 0 else None
            running += v
            cumulative[d] = running - BUDGET
            session = sessions.get(d, {})
            if session.get("complete") and change is not None:
                rets.append(change)
                if session.get("benchmark") and session.get("previous"):
                    bench *= session["benchmark"] / session["previous"]
                    paired *= 1 + change
                    count += 1
        sharpe = None
        if len(rets) >= 30 and statistics.stdev(rets) > 1e-12:
            sharpe = math.sqrt(252) * statistics.mean(rets) / statistics.stdev(rets)
        return dict(
            scope=self.scope,
            **metrics(closed),
            daily_net=dict(sorted(days.items())),
            cumulative_net=cumulative,
            max_drawdown_closed=draw if closed else None,
            sharpe=sharpe,
            complete_days=len(rets),
            benchmark="S&P 500 price index",
            benchmark_days=count,
            benchmark_return=bench - 1 if count else None,
            matched_return=paired - 1 if count else None,
            excess_return=paired - bench if count else None,
            strategies={
                name: metrics([t for t in closed if t["strategy"] == name])
                for name in sorted({t["strategy"] for t in closed})
            },
            open_quantities=self.holdings()
            if not through
            else {
                r[0]: r[1]
                for r in self.db.execute(
                    "SELECT symbol,SUM(CASE side WHEN 'buy' THEN qty ELSE -qty END) n FROM fills WHERE session<=? GROUP BY symbol HAVING n!=0",
                    (through,),
                )
            },
            closed_trades=closed,
        )
