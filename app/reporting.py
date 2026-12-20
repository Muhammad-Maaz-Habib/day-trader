"""Closed-session reports. Missing measurements always remain missing."""

import csv
import datetime as dt
import io
import json

from policy import BASE, BUDGET, UTC, day, number, parse_time, require


def pairs(series):
    result = {}
    prev = None
    for d, value in sorted(series.items()):
        date = dt.date.fromisoformat(d)
        if value is None:
            prev = None
            continue
        level = number(value)
        require(level > 0, "Invalid index close")
        if prev and 1 <= (date - prev[0]).days <= 4:
            result[d] = (level, prev[1])
        prev = (date, level)
    require(result, "Missing index close")
    return result


def prices():
    from market import fetch, session

    with session() as client:
        try:
            record = fetch(
                client,
                "https://query1.finance.yahoo.com/v8/finance/chart/%5EGSPC",
                {"interval": "1d", "range": "3mo"},
            )["chart"]["result"][0]
            require(record["meta"]["symbol"] == "^GSPC", "Wrong index")
            close = record["indicators"]["quote"][0]["close"]
            return pairs(
                {
                    day(dt.datetime.fromtimestamp(t, UTC)): v
                    for t, v in zip(record["timestamp"], close, strict=True)
                }
            )
        except Exception:
            raw = fetch(
                client,
                "https://fred.stlouisfed.org/graph/fredgraph.csv",
                {"id": "SP500"},
                timeout=10,
                as_text=True,
            )
            rows = csv.DictReader(io.StringIO(raw))
            return pairs(
                {
                    r.get("observation_date") or r["DATE"]: r["SP500"]
                    for r in rows
                    if r["SP500"] not in ("", ".")
                }
            )


def performance(j, row):
    d = row["day"]
    r = j.report(through=d)
    net = r["daily_net"].get(d)
    starting = BUDGET + sum(v for date, v in r["daily_net"].items() if date < d)
    index = row["benchmark"] / row["previous"] - 1 if row["benchmark"] and row["previous"] else None
    complete = bool(row["complete"]) and not r["open_quantities"]
    change = net / starting if complete and starting > 0 and net is not None else None
    return dict(
        date=d,
        complete=complete,
        realized_net=net,
        strategy_return=change,
        sp500_return=index,
        excess=change - index if change is not None and index is not None else None,
        through_close=r,
    )


def render(j, row):
    v = performance(j, row)
    r = v["through_close"]

    def val(x, fmt=",.2f"):
        return format(x, fmt) if x is not None else "unavailable"

    def pct(x):
        return val(x, ".3%")

    today = [t for t in r["closed_trades"] if t["date"] == v["date"]]
    text = [
        f"# Day Trader  /  {j.scope.upper()}  /  {v['date']}",
        "",
        "Complete regular session."
        if v["complete"]
        else "Partial or inactive session. No full-day strategy return inferred.",
        "",
        "| Daily results | Value |",
        "|---|---:|",
        f"| Closed trades | {len(today)} |",
        f"| Realized net P&L, USD | {val(v['realized_net'])} |",
        f"| Strategy | {pct(v['strategy_return'])} |",
        f"| S&P 500 price index | {pct(v['sp500_return'])} |",
        f"| Strategy less index | {pct(v['excess'])} |",
        "",
        "## Since inception",
        "",
        "| Metric | Value |",
        "|---|---:|",
        f"| Closed trades | {r['trades']} |",
        f"| Net P&L, USD | {val(r['net'])} |",
        f"| Win rate | {pct(r['win_rate'])} |",
        f"| Average win / loss, USD | {val(r['average_win'])} / {val(r['average_loss'])} |",
        f"| Expectancy, USD per trade | {val(r['expectancy'])} |",
        f"| Profit factor | {val(r['profit_factor'])} |",
        f"| Maximum closed equity drawdown | {pct(r['max_drawdown_closed'])} |",
        f"| Annualized Sharpe | {val(r['sharpe'])} |",
        f"| Modeled costs, USD | {val(r['modeled_costs'])} |",
        f"| Signed adverse slippage, USD | {val(r['adverse_slippage'])} |",
        f"| Paired sessions | {r['benchmark_days']} |",
        f"| Strategy / index, paired days | {pct(r['matched_return'])} / {pct(r['benchmark_return'])} |",
        "",
        "## Trades closed today",
        "",
    ]
    text += [
        f"- {t['symbol']} · {t['qty']} shares · {t['strategy']} · net USD {t['net']:.2f}"
        for t in today
    ] or ["No closed trades recorded."]
    text += [
        "",
        "Open quantities at last observation — "
        + (str(r["open_quantities"]) if r["open_quantities"] else "none recorded"),
        "",
        "Net results use observed fills and a modeled 1 bp per side. Slippage is measured against order references and already reflected in fill prices. Open P&L is excluded.",
        "",
        "Daily return uses opening strategy equity. The benchmark uses consecutive S&P 500 closes without dividends. Missing comparisons are retried. Sharpe uses at least 30 complete days and a zero risk-free rate.",
        "",
    ]
    return "\n".join(text), v


def publish(j, now, folder=None, source=prices):
    folder = folder or BASE / "reports"
    rows = list(j.db.execute("SELECT * FROM sessions ORDER BY day"))
    due = []
    for row in rows:
        d = row["day"]
        dt.date.fromisoformat(d)
        close = j.get("close:" + d)
        if d < day(now) or (close and now >= parse_time(close) + dt.timedelta(minutes=20)):
            due.append(d)
    if not due:
        return
    folder.mkdir(exist_ok=True, parents=True)
    missing = [row["day"] for row in rows if row["day"] in due and not row["benchmark"]]
    if missing:
        try:
            values = source()
        except Exception:
            values = {}
        for d in missing:
            if d in values:
                j.session(d, *values[d])
    for d in due:
        row = j.db.execute("SELECT * FROM sessions WHERE day=?", (d,)).fetchone()
        text, data = render(j, row)
        for ext, doc in [("md", text), ("json", json.dumps(data, indent=2, allow_nan=False))]:
            target = folder / ("PAPER-" + d + "." + ext)
            if not target.exists() or target.read_text(encoding="utf8") != doc:
                tmp = target.with_suffix("." + ext + ".tmp")
                tmp.write_text(doc, encoding="utf8")
                tmp.replace(target)
        j.set("last_report", d + (" / S&P 500" if row["benchmark"] else " / index pending"))
