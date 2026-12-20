"""Isolated review, manual consent and one-time verification. No trading or journal imports."""

import math
import queue
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import ttk

sys.path.insert(0, str(Path(__file__).resolve().parent))
import paper_check as check
import paper_verify as verify

INK = "#183542"
DARK = "#102d38"
LIGHT = "#f0f5f4"
TEAL = "#096b59"


class MaskedInputs:
    """Masked entry. Clipboard access only on explicit user actions in the approved form."""

    def __init__(self, parent, *, private=False, session=None):
        self.session = session
        if private:
            if not isinstance(session,verify.OneCheck):
                raise check.Disconnected("Approval required")
            session.require_entry()
        self.private = private
        self.entries = []
        self.markers = []
        for column, title in enumerate(("Paper API key ID", "Paper API secret")):
            frame = tk.Frame(parent, bg=LIGHT)
            frame.grid(row=0, column=column, sticky="ew", padx=(0, 10))
            parent.columnconfigure(column, weight=1, uniform="inputs")
            tk.Label(frame, text=title, font=("Segoe UI", 10, "bold"), bg=LIGHT, fg=INK).pack(
                anchor="w"
            )
            item = tk.Entry(
                frame,
                show="●",
                exportselection=False,
                font=("Segoe UI", 13),
                relief="solid",
                bd=1,
                disabledbackground="#e3ebe8",
                disabledforeground=TEAL,
            )
            if not private:
                marker = tk.StringVar(master=parent)
                self.markers.append(marker)
                item.configure(state="disabled", takefocus=0, textvariable=marker)
            for event in ("<<Cut>>", "<<PasteSelection>>", "<Button-2>"):
                item.bind(event, lambda e: "break")
            if private:
                item.bind("<<Copy>>", lambda e: self.copy(e.widget))
                item.bind("<<Paste>>", lambda e: self.paste(e.widget))
                item.bind("<Button-3>", self.popup)
            else:
                for event in ("<<Copy>>","<<Paste>>","<Button-3>"):
                    item.bind(event,lambda e:"break")
            item.pack(fill="x", ipady=4, pady=(3, 0))
            self.entries.append(item)

    def copy(self, item):
        self.session.require_entry()
        if item.selection_present():
            first,last=item.index("sel.first"),item.index("sel.last")
            item.clipboard_clear()
            item.clipboard_append(item.get()[first:last])
        return "break"

    def paste(self, item):
        self.session.require_entry()
        try:
            value=item.clipboard_get()
        except tk.TclError:
            return "break"
        self.session.require_entry()
        if value:
            if item.selection_present():
                item.icursor("sel.first")
                item.delete("sel.first","sel.last")
            item.insert("insert",value)
            item.xview("insert")
        return "break"

    def popup(self,event):
        self.session.require_entry()
        item=event.widget
        item.focus_set()
        menu=tk.Menu(item,tearoff=False)
        menu.add_command(label="Copy selection",accelerator="Ctrl+C",
                         state="normal" if item.selection_present() else "disabled",
                         command=lambda:self.copy(item))
        menu.add_command(label="Paste",accelerator="Ctrl+V",command=lambda:self.paste(item))
        menu.add_separator()
        menu.add_command(label="Select all",accelerator="Ctrl+A",command=lambda:item.selection_range(0,"end"))
        menu.tk_popup(event.x_root,event.y_root)
        return "break"

    def stage(self):
        if self.private:
            raise check.SafetyError("Rehearsal only")
        for var, mark in zip(self.markers, (check.ID_MARK, check.SECRET_MARK), strict=True):
            var.set(mark)

    def read_id(self):
        if self.private:
            self.session.require_entry()
        return self.entries[0].get()

    def read_secret(self):
        if self.private:
            self.session.require_entry()
        return self.entries[1].get()

    def clear(self):
        for var in self.markers:
            var.set("")
        if self.private:
            for item in self.entries:
                item.delete(0, tk.END)


class ReviewWindow:
    def __init__(self, root):
        self.root = root
        self.flow = check.Rehearsal()
        self.timer = None
        self.wire = None
        root.title("Day Trader   /   Paper account setup")
        root.geometry("784x677")
        root.minsize(720, 640)
        root.configure(bg=LIGHT)
        top = tk.Frame(root, bg=DARK, padx=24, pady=15)
        top.pack(fill="x")
        tk.Label(
            top, text="Paper account setup", bg=DARK, fg="white", font=("Segoe UI", 19, "bold")
        ).pack(anchor="w")
        tk.Label(
            top,
            text="OFFLINE REHEARSAL     /     Separate approval required for a paper check",
            bg=DARK,
            fg="#9cead1",
            font=("Segoe UI", 10, "bold"),
        ).pack(anchor="w", pady=(4, 0))
        body = tk.Frame(root, bg=LIGHT, padx=24, pady=14)
        body.pack(fill="both", expand=True)

        def note(text, bold=False):
            item = tk.Label(
                body,
                text=text,
                font=("Segoe UI", 12 if bold else 10, "bold" if bold else "normal"),
                bg=LIGHT,
                fg=INK,
                anchor="w",
                justify="left",
                wraplength=660,
            )
            item.pack(anchor="w", fill="x", pady=(3, 3))
            return item

        note("1    Review the private prompt", True)
        note(
            "Both fields are disabled. Load the built-in markers to rehearse the steps. Do not enter credentials."
        )
        container = tk.Frame(body, bg=LIGHT)
        container.pack(fill="x", pady=(4, 6))
        self.fields = MaskedInputs(container)
        controls = tk.Frame(body, bg=LIGHT)
        controls.pack(fill="x", pady=(5, 9))

        def btn(parent, name, fn=None):
            b = ttk.Button(parent, text=name, command=fn)
            if not fn:
                b.configure(state="disabled")
            b.pack(side="left", padx=(0, 9))
            return b

        self.stage_button = btn(controls, "Load mock inputs", self.stage)
        self.forget_button = btn(controls, "Clear session", self.clear)
        note("2    Rehearse a single read-only check", True)
        note(
            "The check reads cash and equity, positions, up to 20 recent orders, market clock and calendar. The worker receives nothing."
        )
        row = tk.Frame(body, bg=LIGHT)
        row.pack(fill="x", pady=(5, 8))
        self.scenario = ttk.Combobox(row, state="readonly", width=21, values=check.SCENARIOS)
        self.scenario.current(0)
        self.scenario.pack(side="left", padx=(0, 9))
        self.run_button = btn(row, "Run mock check", self.run)
        self.output = tk.Label(
            body,
            bg="white",
            fg=INK,
            anchor="w",
            justify="left",
            padx=12,
            pady=8,
            font=("Segoe UI", 10),
            height=4,
            wraplength=640,
        )
        self.output.pack(fill="x", pady=(0, 8))
        note("3    Review the optional paper connection", True)
        note(
            "Opening the review sends nothing. Only your separate approval, manual entry and click on Verify can start a paper account check."
        )
        end = tk.Frame(body, bg=LIGHT)
        end.pack(fill="x", pady=(8, 0))
        self.review_button = btn(end, "Review one-time check", self.review)
        btn(end, "Scope and steps", self.guide)
        btn(end, "Test results", self.report)
        btn(end, "Close", self.close)
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.bind("<Escape>", lambda _: self.close())
        root.report_callback_exception = self.on_error
        self.clear()

    def review(self):
        self.clear()
        for child in self.root.winfo_children():
            if isinstance(child, tk.Toplevel):
                child.destroy()
        self.root.withdraw()
        self.dialog = PrivateWindow(self.root)

    def guide(self):
        return self.show_local("Scope and approval", Path(__file__).with_name("PAPER-SETUP.txt"))

    def report(self):
        return self.show_local(
            "Setup tests",
            Path(__file__).resolve().parents[1] / "verification" / "paper-setup-tests.txt",
        )

    def show_local(self, title, path):
        from tkinter.scrolledtext import ScrolledText

        dlg = tk.Toplevel(self.root)
        dlg.title("Paper setup   /   " + title)
        doc = ScrolledText(
            dlg, wrap="word", width=84, height=31, font=("Segoe UI", 11), padx=18, pady=12
        )
        doc.pack(fill="both", expand=True)
        doc.insert(
            "1.0",
            path.read_text(encoding="utf8")
            if path.is_file()
            else "No report yet. Run validate_setup.py from the app folder.",
        )
        doc.configure(state="disabled")
        return dlg

    def clear(self):
        if self.timer is not None:
            self.root.after_cancel(self.timer)
            self.timer = None
        self.flow.forget(self.fields)
        self.run_button.configure(state="disabled")
        self.wire = None
        self.output.config(
            text="No inputs held. Choose Load mock inputs to begin.\nThe paper account remains unverified."
        )

    def expire(self):
        self.timer = None
        self.clear()
        self.output.config(text="Session expired and cleared. No information was sent.")

    def stage(self):
        self.clear()
        self.fields.stage()
        self.flow.stage()
        self.timer = self.root.after(check.TIMEOUT * 1000, self.expire)
        self.run_button.configure(state="normal")
        self.output.config(
            text="Mock markers loaded. Select a scenario and run the check.\nOnly in-memory test data will be used."
        )

    def run(self):
        if self.timer is not None:
            self.root.after_cancel(self.timer)
            self.timer = None
        self.run_button.configure(state="disabled")
        self.wire = check.MockReadOnly(self.scenario.get())
        result = self.flow.check(self.fields, self.wire)
        msg = "MOCK ONLY    /    " + result.message
        s = result.summary
        if s:
            msg += f"\nFictional cash  \u0024{s.cash:,.2f}     Equity  \u0024{s.equity:,.2f}     Market  {'open' if s.market_open else 'closed'}"
            msg += f"\nPositions  {s.positions}     Recent orders  {s.recent_orders}"
        self.output.config(text=msg + "\nFields cleared. Real account unverified. Trading locked.")

    def on_error(self, *_):
        if hasattr(self, "dialog"):
            self.dialog.close()
            return
        self.clear()
        self.output.config(text="The rehearsal stopped. Inputs cleared. No broker access.")

    def close(self):
        self.clear()
        self.root.destroy()


def run_once(session, outbox):
    # No references to the window, widgets, journal or execution engine.
    try:
        result = session.run()
    except Exception:
        session.cancel()
        result = verify.Outcome("The check stopped. No retry.")
    outbox.put(result)


class PrivateWindow:
    """This window has one approval, one Verify action and no return to entry."""

    def __init__(self, root):
        self.root = root
        self.session = verify.OneCheck()
        self.timer = None
        self.fields = None
        self.outbox = queue.SimpleQueue()
        self.closed = False
        self.window = tk.Toplevel(root)
        self.window.title("Day Trader   /   One-time paper check")
        self.window.geometry("740x574")
        self.window.minsize(695, 550)
        self.window.configure(bg=LIGHT)
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        self.window.bind("<Escape>", lambda _: self.close())
        self.root.report_callback_exception = self.on_error
        top = tk.Frame(self.window, bg=DARK, padx=22, pady=16)
        top.pack(fill="x")
        tk.Label(
            top,
            text="One-time paper account check",
            font=("Segoe UI", 18, "bold"),
            bg=DARK,
            fg="white",
        ).pack(anchor="w")
        tk.Label(
            top,
            text=check.HOST + "     /     GET only     /     Trading locked",
            font=("Segoe UI", 10, "bold"),
            bg=DARK,
            fg="#9cead1",
        ).pack(anchor="w", pady=(4, 0))
        self.body = tk.Frame(self.window, bg=LIGHT, padx=22, pady=14)
        self.body.pack(fill="both", expand=True)
        self.title("Review before approving")
        self.note(
            "The next screen asks for your paper credentials locally. Only clicking Verify there sends them to the host above. No other service receives them."
        )
        self.note(
            "1.  USD account status, cash and equity\n2.  Current positions\n3.  Up to 20 recent orders, including attached orders\n4.  Market clock\n5.  Today’s exchange calendar in New York time"
        )
        self.note(
            "The key itself may have wider permissions. This helper cannot trade. It saves no credentials, approval or account result. Closing cancels this session."
        )
        self.consent = tk.BooleanVar(master=self.window, value=False)
        self.box = tk.Checkbutton(
            self.body,
            text="I authorize one read-only check of my Alpaca paper account.",
            variable=self.consent,
            command=self.toggle,
            bg=LIGHT,
            activebackground=LIGHT,
            fg=INK,
            font=("Segoe UI", 10, "bold"),
            anchor="w",
            padx=0,
        )
        self.box.pack(fill="x", pady=10)
        self.approve_button = self.buttons("Approve once", self.approve)
        self.approve_button.configure(state="disabled")

    def title(self, text):
        tk.Label(self.body, text=text, bg=LIGHT, fg=INK, font=("Segoe UI", 14, "bold")).pack(
            anchor="w", pady=(0, 5)
        )

    def note(self, text):
        item = tk.Label(
            self.body,
            text=text,
            anchor="w",
            justify="left",
            font=("Segoe UI", 11),
            wraplength=628,
            fg=INK,
            bg=LIGHT,
        )
        item.pack(fill="x", pady=6)
        return item

    def buttons(self, label, fn):
        row = tk.Frame(self.body, bg=LIGHT)
        row.pack(fill="x", pady=(12, 0))
        self.cancel_button = ttk.Button(row, text="Cancel and close", command=self.close)
        self.cancel_button.pack(side="left")
        if fn:
            trigger = ttk.Button(row, text=label, command=fn)
            trigger.pack(side="right")
            return trigger
        self.cancel_button.configure(text=label)
        return None

    def toggle(self):
        self.approve_button.configure(state="normal" if self.consent.get() else "disabled")

    def reset_body(self):
        if self.timer is not None:
            self.window.after_cancel(self.timer)
            self.timer = None
        if self.fields is not None:
            self.fields.clear()
            self.fields = None
        for widget in self.body.winfo_children():
            widget.destroy()

    def approve(self):
        if not self.consent.get() or self.session.phase != "locked":
            return
        self.session.approve(True)
        self.consent.set(False)
        self.reset_body()
        self.title("Enter your paper credentials privately")
        self.note(
            "Confirm that your dashboard shows the intended paper account. Use only its paper key ID and secret. Stop screen sharing or recording first."
        )
        self.note(
            "Use Ctrl+V or right-click to paste. Ctrl+C copies selected text in full. Windows clipboard history may retain it. Only Verify sends the request."
        )
        row = tk.Frame(self.body, bg=LIGHT)
        row.pack(fill="x", pady=10)
        self.fields = MaskedInputs(row, private=True, session=self.session)
        self.time_label = self.note("")
        self.verify_button = self.buttons("Verify", self.verify)
        self.fields.entries[0].focus_set()
        self.tick()

    def verify(self):
        if self.fields is None or self.session.phase != "entry":
            return
        self.verify_button.configure(state="disabled")
        try:
            self.session.take_fields(self.fields)
        except check.Disconnected:
            self.finish(verify.Outcome("Entry expired or invalid. No request was sent."))
            return
        self.reset_body()
        self.title("Checking the paper account")
        self.note(
            "The masked fields were cleared. Cancel stops remaining reads. It cannot recall a request already sent."
        )
        self.time_label = self.note("")
        self.buttons("Cancel and close", None)
        threading.Thread(target=run_once, args=(self.session, self.outbox), daemon=True).start()
        self.tick()

    def tick(self):
        self.timer = None
        if self.closed:
            return
        try:
            result = self.outbox.get_nowait()
        except queue.Empty:
            pass
        else:
            self.finish(result)
            return
        left = self.session.remaining()
        if self.session.phase in ("entry", "queued", "reading") and left <= 0:
            self.session.cancel()
            self.finish(verify.Outcome("Session expired. Inputs cleared. No retry."))
            return
        self.time_label.configure(text=f"Time remaining    {math.ceil(left)} seconds")
        self.timer = self.window.after(120, self.tick)

    def finish(self, result):
        self.session.cancel()
        self.reset_body()
        s = result.summary
        self.title("Paper account summary" if s else "Check stopped")
        if result.code:
            tk.Label(self.body,text="Diagnostic code    "+result.code,bg=LIGHT,
                     fg=TEAL,font=("Consolas",14,"bold")).pack(anchor="w",pady=(0,5))
            if result.passed:
                self.note("Earlier checks passed    " + "   ·   ".join(result.passed))
        self.note(result.message)
        if result.code:
            self.note("For troubleshooting, share only the diagnostic code. Keep your credentials and account details private.")
        if s:
            self.note(
                f"Cash   USD {s.cash:,.2f}       Equity   USD {s.equity:,.2f}\n"
                f"Positions   {s.positions}       Recent orders   {s.recent_orders} of up to 20\n"
                f"Market   {'open' if s.market_open else 'closed'}       "
                f"Account restrictions   {'reported' if s.restricted else 'none reported'}"
            )
            self.note(
                "Compare these totals with your paper dashboard. No trading permission was granted."
            )
        self.note(
            "This check has ended. Inputs cleared. Nothing was saved to the journal. The window closes automatically in two minutes."
        )
        self.buttons("Close", None)
        self.timer = self.window.after(check.TIMEOUT * 1000, self.close)

    def on_error(self, *_):
        self.close()

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            self.session.cancel()
            self.reset_body()
        finally:
            self.root.destroy()


def main():
    if len(sys.argv) != 1:
        return 2
    root = tk.Tk()
    ReviewWindow(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
