"""Local background host and Windows control panel for Codex Day Trader."""

import argparse
import datetime as dt
import json
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from engine import Engine
from journal import Journal, stamp
from policy import (
    BASE,
    HERE,
    ROOT,
    VERSION,
    Disconnected,
    SafetyError,
    config,
    connection_release,
    day,
    fresh,
    require,
    utcnow,
)
from strategy import load_tools

DATA = BASE / "state"
FEE_BPS = 1.0
BUILD = "Alpaca paper only / explicit activation"


@contextmanager
def singleton(folder):
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "worker.lock").open("a+b") as f:
        f.seek(0)
        if os.name == "nt":
            import msvcrt

            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as e:
                raise SafetyError("Worker lock unavailable") from e
        else:
            import fcntl

            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def host(j, provider=None):
    from placement import location

    location(j)
    if j.scope != "forward" or not j.get("profile_version"):
        connection_release()
    from alpaca_link import new_connection
    from authorization import PaperGate
    from market import ContinuousFeed, MarketClient

    if provider is None:
        from vault import FLAG, read_paper

        if not FLAG.is_file():
            connection_release()
        provider = read_paper
    config()
    tools = load_tools()
    version = j.get("profile_version")
    identity = provider()
    try:
        gate = PaperGate(j, identity.account, version)
        broker = new_connection(gate, identity)
        feed = ContinuousFeed(MarketClient(identity))
        return Engine(j, broker, feed, tools, utcnow, FEE_BPS)
    finally:
        identity.clear()


def operator(j, action):
    if action == "enable":
        connection_release()
    elif action == "emergency":
        j.set("emergency", "1")
    elif action in ("pause", "stop"):
        if j.get("mode", "off") in ("active", "paused") and j.get("emergency") != "1":
            j.set("mode", "paused" if action == "pause" else "stopping")
    elif action == "shutdown":
        pending = [
            r
            for r in j.intents()
            if r["status"] not in ("canceled", "filled", "expired", "rejected")
        ]
        require(
            j.get("mode", "off") == "off" and not j.holdings() and not pending,
            "Use stop and reconcile first",
        )
        j.set("shutdown", "1")
    else:
        raise SafetyError("Invalid action")
    j.event("operator", action)


def status(j):
    ts = j.get("heartbeat")
    alive = bool(
        ts
        and 0 <= (utcnow() - dt.datetime.fromisoformat(ts)).total_seconds() < 45
        and j.get("worker") == "running"
    )
    verified = bool(
        alive
        and not j.get("cloud_lock")
        and j.get("validated") == "1"
        and j.get("verified_at")
        and j.get("profile_version")
        and j.get("profile_version") == j.get("verified_version")
        and fresh(j.get("verified_at"), utcnow(), 80)
    )
    return {
        "build": BUILD,
        "worker": "running" if alive else "stopped / stale",
        "last_heartbeat": ts or None,
        "mode": j.get("mode", "off"),
        "emergency": j.get("emergency") == "1",
        "strategy": VERSION,
        "state": j.get("result", "No broker data"),
        "verified": verified,
        "ready": verified
        and not getattr(j, "observer_only", False)
        and j.get("data_ready") == "1"
        and j.get("shutdown") != "1"
        and j.get("mode", "off") in ("off", "paused")
        and j.get("emergency") != "1",
        "armed": j.get("armed") == "1",
        "market": j.get("market", "unknown"),
        "feeds": j.get("data_probes", "pending"),
        "orders_seen": j.db.execute(
            "SELECT COUNT(*) FROM observations WHERE side='buy'"
        ).fetchone()[0],
        "canceled": j.db.execute(
            "SELECT COUNT(*) FROM observations WHERE status='canceled' AND side='buy'"
        ).fetchone()[0],
        "fills": j.db.execute("SELECT COUNT(*) FROM fills").fetchone()[0],
        "round_trips": len(j.trades()),
        "benchmark": j.get("benchmark_status", "pending"),
        "last_report": j.get("last_report", "pending first session"),
        "journal": str(DATA / "forward.sqlite3"),
        "paper_budget": config()["budget"],
    }


def pulse(j, engine):
    if engine is None:
        return "Offline. Save a verified paper profile."
    if j.scope != "forward":
        return engine.tick()
    from authorization import disarm_flat

    gate = engine.b.gate
    gate.connected()
    j.set("stage", "account and reconciliation")
    armed = j.get("armed") == "1"
    from policy import observer_only

    if observer_only(j):
        require(not armed and j.get("mode", "off") == "off", "Unexpected cloud approval state")
    if armed:
        result = engine.tick()
        s = engine.b.last
        require(s is not None and result != "off", "Conflicting operator state")
        if engine.mode() == "emergency" and not s.positions and not any(o.open for o in s.orders):
            disarm_flat(j)
            result = "Emergency stop latched / flat"
    else:
        s = engine.refresh()
        result = "Read-only / paper orders locked"
    j.set("market", "open" if s.session else "closed")
    j.set("verified_version", gate.version)
    j.set("verified_at", stamp(s.now))
    j.set("validated", "1")
    if s.opens:
        j.set("close:" + day(s.now), stamp(s.closes))
    # Do not delay position management for research or index requests.
    if (
        not s.positions
        and not any(o.open for o in s.orders)
        and result not in ("submitted", "closing")
    ):
        if not armed or j.get("data_ready") != "1" or s.session:
            j.set("stage", "IEX bars, news and quotes")
            try:
                engine.feed.preflight()
                j.set("data_ready", "1")
            except Exception:
                j.set("data_ready", "0")
                raise
            finally:
                j.set("data_probes", " / ".join(sorted(engine.feed.probes)) or "pending")
        if not s.session or not armed:
            from reporting import prices, publish

            if not j.get("aux_at") or not fresh(j.get("aux_at"), utcnow(), 1800):
                j.set("aux_at", stamp(utcnow()))
                j.set("stage", "public research")
                try:
                    engine.feed.company("AAPL")
                    j.set("data_probes", " / ".join(sorted(engine.feed.probes)))
                except Exception:
                    j.event("SEC", "research pending")
                try:
                    values = prices()
                    j.set("benchmark_status", "S&P 500 through " + max(values))
                except Exception:
                    values = {}
                    j.set("benchmark_status", "index pending")
                try:
                    publish(j, s.now, source=lambda: values)
                except Exception:
                    j.event("report", "retry scheduled")
    j.set("stage", "idle")
    return result


def dispose(engine):
    if engine is not None and engine.j.scope == "forward":
        engine.feed.close()
        engine.b.sdk._session.close()
        engine.b.sdk._api_key = engine.b.sdk._secret_key = None


def worker(j, once=False, provider=None):
    with singleton(DATA):
        from placement import location

        location(j)
        j.set("shutdown", "0")
        j.set("result", "Checking paper profile and market data")
        j.set("worker", "running")
        j.event("worker", "started")
        engine = None
        failures = 0
        version = None
        if j.scope == "forward":
            for k, v in (
                ("validated", "0"),
                ("data_ready", "0"),
                ("data_probes", "pending"),
                ("aux_at", ""),
            ):
                j.set(k, v)
        try:
            while j.get("shutdown") != "1":
                j.set("heartbeat", stamp(utcnow()))
                control = (j.get("emergency"), j.get("mode"), j.get("profile_version"))
                try:
                    if version != control[2] or engine is None:
                        dispose(engine)
                        engine = None
                        version = control[2]
                        j.set("stage", "profile initialization")
                        try:
                            engine = host(j, provider)
                        except Disconnected:
                            pass
                    result = pulse(j, engine)
                    failures = 0
                    delay = 5 if engine else 12
                    if j.scope == "forward" and engine:
                        delay = (
                            30
                            if j.get("market") == "closed"
                            else (5 if j.get("armed") == "1" else 20)
                        )
                except Exception as e:
                    # Only constant local stage names and exception types. Never log raw errors.
                    result = "Retry / " + j.get("stage", "reconcile") + " / " + type(e).__name__
                    if j.scope == "forward":
                        j.set("validated", "0")
                    failures += 1
                    delay = min(30, 2 ** min(failures, 5))
                    if failures >= 3 and j.get("mode") == "active":
                        j.set("mode", "paused")
                if j.get("result") != result:
                    j.event("worker", result)
                    j.set("result", result)
                if once:
                    break
                j.set("heartbeat", stamp(utcnow()))
                for _ in range(delay):
                    time.sleep(1)
                    if j.get("shutdown") == "1" or control != (
                        j.get("emergency"),
                        j.get("mode"),
                        j.get("profile_version"),
                    ):
                        break
        finally:
            j.set("worker", "stopped")
            j.set("validated", "0")
            j.event("worker", "stopped")
            dispose(engine)


def supervise(j):
    # One Windows user-session supervisor. A normal stop, duplicate instance
    # or administrative refusal must never restart the child.
    with singleton(DATA / "supervisor"):
        crashes = 0
        while True:
            started = time.monotonic()
            proc = subprocess.run(
                [sys.executable, "-I", "-B", "-X", "utf8", str(HERE / "main.py"), "worker"],
                cwd=BASE,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                check=False,
            )
            if proc.returncode in (0, 2) or j.get("shutdown") == "1":
                return
            crashes = 1 if time.monotonic() - started > 120 else crashes + 1
            if crashes >= 3 and j.get("mode") == "active":
                j.set("mode", "paused")
            j.event("supervisor", "unexpected exit / retry")
            for _ in range(min(60, 2 ** min(6, crashes))):
                time.sleep(1)
                if j.get("shutdown") == "1":
                    return


def spawn_worker():
    py = Path(sys.executable)
    flags = 0
    if os.name == "nt":
        py = py.with_name("pythonw.exe")
        flags = subprocess.CREATE_NO_WINDOW
    subprocess.Popen(
        [str(py), "-I", "-B", "-X", "utf8", str(HERE / "main.py"), "supervise"],
        cwd=BASE,
        env={
            k: os.environ[k]
            for k in (
                "SystemRoot",
                "WINDIR",
                "TEMP",
                "TMP",
                "USERPROFILE",
                "LOCALAPPDATA",
                "APPDATA",
            )
            if k in os.environ
        }
        if os.name == "nt"
        else None,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=flags,
        start_new_session=os.name != "nt",
    )


def open_setup_review(save=False):
    # No arguments from the user, no journal handle or control pipe to the helper.
    py = BASE / "reader" / "Scripts" / "pythonw.exe"
    require(os.name == "nt" and py.is_file(), "Independent Windows reader required")
    # Pass only OS paths needed by the Windows runtime and Tk. No full
    # environment copy, settings, or broker configuration are passed.
    allowed = ("SystemRoot", "WINDIR", "TEMP", "TMP", "USERPROFILE", "LOCALAPPDATA")
    env = {k: os.environ[k] for k in allowed if k in os.environ} if os.name == "nt" else None
    return subprocess.Popen(
        [
            str(py),
            "-I",
            "-B",
            "-X",
            "utf8",
            str(HERE / ("vault_window.py" if save else "paper_setup.py")),
        ],
        cwd=HERE,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )


def panel(j):
    import tkinter as tk
    from tkinter import messagebox, ttk

    root = tk.Tk()
    root.title("Day Trader   /   Alpaca Paper")
    root.geometry("910x730")
    root.minsize(830, 650)
    root.configure(bg="#eef3f1")
    top = tk.Frame(root, bg="#112d38", padx=24, pady=20)
    top.pack(fill="x")
    tk.Label(
        top,
        text="Day Trader     /     Alpaca Paper",
        font=("Segoe UI", 20, "bold"),
        fg="#ffffff",
        bg="#112d38",
    ).pack(anchor="w")
    tk.Label(
        top,
        text="PAPER ONLY     •     US equities     •     IEX     •     No live trading route",
        fg="#9cead1",
        bg="#112d38",
        font=("Segoe UI", 11),
    ).pack(anchor="w", pady=(5, 0))
    body = tk.Frame(root, bg="#eef3f1", padx=22, pady=14)
    body.pack(fill="both", expand=True)

    def label(parent, text, size=11, bold=False):
        item = tk.Label(
            parent,
            text=text,
            fg="#163540",
            bg=parent["bg"],
            font=("Segoe UI", size, "bold" if bold else "normal"),
            anchor="w",
            justify="left",
        )
        item.pack(fill="x", pady=3)
        return item

    label(body, "Strategy limits", 13, True)
    label(
        body,
        "$5,000 allocation     /     $50 per trade     /     $150 per day     /     3 entries     /     Long only",
    )
    live = label(body, "", 11, True)
    detail = label(body, "")
    sources = label(body, "", 10)
    reports = label(body, "", 10)
    controls = tk.Frame(body, bg=body["bg"])
    controls.pack(fill="x", pady=8)

    def finished(proc):
        if proc.poll() is None:
            root.after(500, lambda: finished(proc))
            return
        if proc.returncode == 0:
            messagebox.showinfo(
                "Offline verification",
                "Passed. See Mock demo for the one-share cancellation trace.",
            )
        else:
            messagebox.showwarning(
                "Verification failed",
                "Review verification/last-run.txt. Offline tests do not affect the worker.",
            )

    def handle(name):
        try:
            if name == "service":
                from placement import location

                location(j)
                if status(j)["worker"] != "running":
                    spawn_worker()
            elif name == "show":
                import tkinter.scrolledtext as st

                dlg = tk.Toplevel(root)
                dlg.title("Paper journal  /  available observations only")
                field = st.ScrolledText(dlg, width=72, height=26)
                field.pack(fill="both", expand=True)
                field.insert("1.0", json.dumps(j.report(), indent=2))
                field.config(state="disabled")
            elif name == "demo":
                path = BASE / "verification" / "mock-lifecycle.txt"
                if path.is_file():
                    messagebox.showinfo(
                        "SDK replay   /   Offline only", path.read_text(encoding="utf8")
                    )
                else:
                    messagebox.showinfo("SDK replay", "Run offline tests to generate the demo.")
            elif name == "setup":
                open_setup_review()
            elif name == "save":
                require(
                    j.get("mode", "off") == "off"
                    and j.get("armed") != "1"
                    and j.get("worker") != "running",
                    "Stop the worker before replacing the profile",
                )
                open_setup_review(True)
            elif name == "forget":
                if messagebox.askyesno(
                    "Forget local profile",
                    "Delete Day Trader’s saved paper credentials on this PC? The journal remains. To revoke the key itself, rotate it in Alpaca.",
                    default="no",
                ):
                    from vault import forget

                    forget(j)
                    j.set("result", "Profile removed. Save a paper profile to reconnect.")
            elif name == "reports":
                (BASE / "reports").mkdir(exist_ok=True)
                os.startfile(str(BASE / "reports"))
            elif name == "reset":
                require(
                    j.get("emergency") == "1"
                    and status(j)["verified"]
                    and j.get("armed") != "1"
                    and j.get("mode", "off") == "off",
                    "Wait for a verified, flat account",
                )
                if messagebox.askyesno(
                    "Clear emergency latch",
                    "Confirm you reviewed the account and all orders. Clear the latch and keep trading off?",
                    default="no",
                ):
                    from authorization import disarm_flat

                    disarm_flat(j)
                    j.set("emergency", "0")
                    j.event("operator", "emergency cleared / off")
            elif name == "guide":
                os.startfile(str(ROOT / "README.md"))
            elif name == "test":
                proc = subprocess.Popen(
                    [
                        str(Path(sys.executable).with_name("pythonw.exe")),
                        "-I",
                        "-B",
                        "-X",
                        "utf8",
                        str(HERE / "validate.py"),
                    ],
                    cwd=HERE,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                finished(proc)
            elif name == "oci":
                launch_oci(j)
            elif name == "files":
                os.startfile(str(BASE))
            elif name == "emergency":
                operator(j, name)
            elif name == "enable":
                if messagebox.askyesno(
                    "Autonomous PAPER only",
                    "Enable unattended Alpaca PAPER entries, cancellations and exits for this saved account?\n\n"
                    "Approval continues across worker restarts until Stop and close finishes. Keep the PC awake and the paper account dedicated to this app.\n\n"
                    "The first qualifying trades use one share until a round trip closes. The worker will try to cancel the first unfilled trial. A fill can win that race.\n\n"
                    "$5,000 cash allocation. Planned risk up to $50 per trade and $150 per day. At most 3 entries. Fills may exceed planned risk. No live trading.",
                    default="no",
                ):
                    from authorization import permit

                    permit(j, True)
            else:
                operator(j, name)
            refresh(False)
        except SafetyError:
            messagebox.showwarning(
                "Action blocked",
                "Check the account, worker and approval state. To change saved credentials, stop automation, wait until flat, then stop the worker.",
            )
        except Exception as e:
            messagebox.showerror("Action blocked", "The action was blocked. " + type(e).__name__)

    def button(parent, text, name, disabled=False):
        b = ttk.Button(parent, text=text, command=lambda: handle(name))
        b.pack(side="left", padx=(0, 6), pady=2)
        if disabled:
            b.configure(state="disabled")
        return b

    button(controls, "Start worker", "service")
    button(controls, "Stop worker", "shutdown")
    button(controls, "View journal", "show")
    button(controls, "Run offline tests", "test")
    button(controls, "Mock demo", "demo")
    button(controls, "OCI dashboard", "oci", not bool(j.get("cloud_lock")))
    extras = tk.Frame(body, bg=body["bg"])
    extras.pack(fill="x", pady=(0, 4))
    button(extras, "Open folder", "files")
    button(extras, "Setup guide", "guide")
    button(extras, "Paper account setup", "setup")
    button(extras, "Save profile", "save")
    button(extras, "Forget profile", "forget")
    button(extras, "Daily reports", "reports")
    button(extras, "Reset latch", "reset")
    row = tk.Frame(body, bg=body["bg"])
    row.pack(fill="x", pady=(2, 8))
    enable = button(row, "Enable autonomous paper", "enable", True)
    button(row, "Pause entries", "pause")
    button(row, "Stop and close", "stop")
    tk.Button(
        row,
        text="Emergency stop",
        command=lambda: handle("emergency"),
        font=("Segoe UI", 10, "bold"),
        bg="#982d2a",
        fg="white",
        padx=10,
    ).pack(side="right")
    label(
        body,
        "Pause blocks entries. Stop requests closure. Emergency latches until reviewed.\nClosing this window leaves the worker running. Keep this PC awake and signed in.",
        10,
    )
    label(body, "Forward results", 13, True)
    totals = label(body, "")
    observed = label(body, "", 10)
    label(body, "Worker activity", 13, True)
    activity = tk.Text(
        body, height=7, font=("Consolas", 10), bg="white", relief="flat", padx=10, pady=8
    )
    activity.pack(fill="both", expand=True)

    def refresh(periodic=True):
        s = status(j)
        live.config(
            text="Worker   "
            + s["worker"]
            + "       |       Mode   "
            + s["mode"]
            + "       |       Emergency   "
            + ("LATCHED" if s["emergency"] else "clear")
        )
        enable.configure(state="normal" if s.get("ready") else "disabled")
        permission = "Approved" if s.get("armed") else "Locked"
        detail.config(
            text=f"Orders   {permission}       |       Market   {s.get('market', 'unknown')}       |       {s['state']}"
        )
        sources.config(
            text=f"Verified account   {'yes' if s.get('verified') else 'pending'}       |       Data checks   {s.get('feeds', 'pending')}"
        )
        reports.config(
            text=f"Benchmark   {s.get('benchmark', 'pending')}       |       Daily report   {s.get('last_report', 'pending')}"
        )
        metrics = j.report()
        totals.config(
            text="No completed paper trades. Performance is unavailable."
            if not metrics["trades"]
            else f"{metrics['trades']} closed trades    /    Net USD {metrics['net']:.2f}    /    Win rate {metrics['win_rate']:.1%}"
        )
        observed.config(
            text=f"Broker observations      /      Entries   {s.get('orders_seen', 0)}      /      Canceled entries   {s.get('canceled', 0)}      /      Fill updates   {s.get('fills', 0)}      /      Round trips   {s.get('round_trips', 0)}"
        )
        activity.config(state="normal")
        activity.delete("1.0", "end")
        for r in j.db.execute("SELECT * FROM events ORDER BY rowid DESC LIMIT 12"):
            activity.insert("end", f"{r['at'][:19]} UTC    {r['kind']}    {r['detail']}\n")
        activity.config(state="disabled")
        if periodic:
            root.after(2500, refresh)

    refresh()
    root.mainloop()


def launch_oci(j):
    import ipaddress
    import re

    folder = DATA / "oci"
    lock = j.get("cloud_lock")
    require(
        os.name == "nt"
        and re.fullmatch("[a-f0-9]{32}", lock)
        and (folder / "verified.json").is_file(),
        "Cloud handoff required",
    )
    info = json.loads((folder / "verified.json").read_text(encoding="ascii"))
    ip = ipaddress.IPv4Address(info["address"])
    require(
        ip.is_global
        and info["deployment"] == lock
        and (folder / "known_hosts").is_file()
        and (folder / "operator").is_file(),
        "Unverified host",
    )
    ssh = Path(os.environ["SystemRoot"]) / "System32" / "OpenSSH" / "ssh.exe"
    known = (folder / "known_hosts").as_posix()
    subprocess.Popen(
        [
            str(ssh),
            "-F",
            "none",
            "-tt",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            'UserKnownHostsFile="' + known + '"',
            "-o",
            "GlobalKnownHostsFile=none",
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "PasswordAuthentication=no",
            "-o",
            "ForwardAgent=no",
            "-o",
            "ServerAliveInterval=15",
            "-i",
            str(folder / "operator"),
            "ubuntu@" + str(ip),
            "sudo /usr/local/sbin/daytrader-host dashboard",
        ],
        creationflags=subprocess.CREATE_NEW_CONSOLE,
    )


class ControlParser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "Invalid control command. Use --help for available actions.\n")


def main():
    parser = ControlParser()
    parser.add_argument(
        "command",
        nargs="?",
        default="panel",
        choices=[
            "panel",
            "supervise",
            "worker",
            "start",
            "once",
            "shutdown",
            "status",
            "report",
            "enable",
            "pause",
            "stop",
            "emergency",
            "verify",
            "setup",
        ],
    )
    arg = parser.parse_args().command
    if arg == "setup":
        open_setup_review()
        return 0
    if arg == "verify":
        # Isolated from execution and the journal, including after future approval.
        from paper_check import verify_account

        try:
            verify_account()
        except Disconnected:
            print(
                "CLI verification locked. Use Paper account setup for private review.",
                file=sys.stderr,
            )
            return 2
        return 0
    j = Journal(DATA / "forward.sqlite3", "forward")
    try:
        if arg == "panel":
            if j.get("cloud_lock"):
                try:
                    launch_oci(j)
                except Exception:
                    from tkinter import messagebox

                    messagebox.showerror(
                        "OCI handoff",
                        "Local trading is locked. The remote dashboard could not open. Check the server and verified SSH profile. Use Alpaca Paper to review exposure.",
                    )
                return 0
            panel(j)
        elif arg == "supervise":
            supervise(j)
        elif arg in ("worker", "once"):
            worker(j, arg == "once")
        elif arg == "start":
            if status(j)["worker"] != "running":
                spawn_worker()
        elif arg == "report":
            print(json.dumps(j.report(), indent=2))
        elif arg == "status":
            print(json.dumps(status(j), indent=2))
        else:
            operator(j, arg)
    except SafetyError:
        print("Blocked. Check the paper interlock and worker status.", file=sys.stderr)
        return 2
    except Exception as e:
        print("Worker stopped safely. " + type(e).__name__, file=sys.stderr)
        return 1
    finally:
        j.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
