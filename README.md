# Day Trader

**Northflank preparation** · [Connect the private repository and build without deploying](NORTHFLANK.md). The Docker image checks its runtime and exits by default. It cannot place orders.

A local paper-only trading engine for long US equities. The stable branch is `main`. The separate `cloud-deployment` branch contains the Northflank build and operator guide.

## Safe starting point

A fresh checkout contains no profile, history, active approval or credentials. The local Windows helper uses the dedicated Windows Credential Manager target `DayTraderCheckout/AlpacaPaper/v1`. It does not import credentials or state from a previous installation. Use a single authoritative worker per paper account. Leave this checkout offline while another worker is responsible for the account.

The only broker origin is [Alpaca Paper](https://paper-api.alpaca.markets). The adapter requires the SDK sandbox, verifies TLS, blocks redirects and checks each approved order against the journal. There is no live endpoint setting. Market data comes from Alpaca IEX, with news, SEC financial research and a separate public S&P 500 price benchmark. No AI session is required.

## Repository map

| Location | Purpose |
|---|---|
| `app/` | Engine, broker transport, authorization, SQLite journal, reports, control panel, credential helpers and offline integration tests |
| `skills/` | Eleven reviewed Python skills, their Codex instructions and examples |
| `config/strategy.json` | Paper-only strategy settings, copied from the safe example after confirming they match the approved limits |
| `installed-sha256.json` | Checksums of the packaged Python skill files |
| `tests/` | Skill compatibility suite and offline fixtures, including pseudonymized disclosure examples |
| `app/requirements.lock` | Exact runtime versions for Python 3.11 |

The scanner looks for a confirmed 15-minute opening-range breakout. The engine runs news and financial checks, an exit plan, historical and Monte Carlo replay, sizing, independent risk evaluation and ticket validation. Optional disclosure analysis is context only. The offline broker simulator and historical replays do not generate forward fills or returns.

## Test offline

Use an isolated Python 3.11 environment with the pinned packages. The desktop tests additionally require Windows and Tk. Windows installations that provide a separate private reader should place its Python environment at `reader/`. The reader uses `certifi` and `tzdata` from the pinned versions and does not need the broker SDK.

```text
python -m pip install -r app/requirements.lock
python -I -B -X utf8 app/cloud_entry.py --check
python -I -B -X utf8 validate_skills.py
python -I -B -X utf8 app/validate.py
python -I -B -X utf8 app/validate_setup.py
```

Tests use fixtures and isolated data. Validation summaries under `verification/` are ignored. The adapted skill suite excludes the upstream distribution layout checks and obsolete desktop broker flows. Current broker and approval behavior is covered by the app tests. Historical tests use their fixture date. A bundled PDF text extractor or an installed `pdftotext` is only needed for optional PDF extraction.

## Windows controls

Start the panel with `python -I -B -X utf8 app/main.py panel`. A standalone paper verification is available without saving credentials. Saving a profile and starting the worker are separate actions. The CLI cannot approve trading. Keep the panel disarmed until you explicitly decide to allow simulated execution. The desktop's legacy OCI placement guard only applies to a previously migrated installation.

- **Pause entries** stops new entries and keeps exit management running.
- **Stop and close** requests cancellation and flattening and removes approval when flat.
- **Emergency stop** latches independently of the trading strategy. Check Alpaca Paper directly if disconnected. Orders already in flight can still fill. Never replay an uncertain order.
- **View journal** and **Daily reports** show recorded activity, completed trades, modeled costs and matched benchmark sessions. Incomplete sessions are marked. Missing observations are never invented.

## Limits and state

| Guard | Limit |
|---|---:|
| Virtual strategy allocation | $5,000 |
| Maximum planned risk per entry | $50 |
| Daily planned risk | $150 |
| New entries per New York session | 3 |
| Concurrent positions | 1 |

The engine accepts whole shares and cash only, with no borrowing, options, short selling or extended hours. It checks the calendar, stale data, exposure and working orders. A bracket stop cannot guarantee a loss cap. Partial fills and ambiguous acknowledgements require reconciliation. The initial qualifying forward entries are restricted to one share until a round trip closes.

SQLite and its WAL files live under `state/`. Reports live under `reports/`. Both directories are private and ignored. Never commit settings with credentials, personal profiles, logs, deployment tokens, active approvals or database backups. Rotate compromised credentials at their provider.

## Attribution

The skills are adapted from [day-trader-skill](https://github.com/Jakeschincariol/day-trader-skill) under the [MIT license](LICENSE). Keep the original copyright notice. This is educational software. Paper fills and historical results do not establish future performance.
