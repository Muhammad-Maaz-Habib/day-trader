"""Interactive opt-in to storing one paper profile. No trading client or order routes."""

import sys
import tkinter as tk
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import paper_setup as ui
import paper_verify as verify
import vault
from policy import require


class Enrollment(verify.OneCheck):
    def __init__(self):
        super().__init__()
        self.account = None
        self.writing = False
        self.saved = False

    def _get(self, path, date, ctx):
        data = super()._get(path, date, ctx)
        if path == verify.check.ACCOUNT:
            self.account = vault.binding(data["id"])
        return data

    def _read_five(self):
        summary = super()._read_five()
        with self._lock:
            self._require("reading")
            require(self.account is not None, "No account binding")
            self.writing = True
            vault.store(self.account, self._pair._first, self._pair._second)
            self.saved = True
        return summary


class SaveWindow(ui.PrivateWindow):
    def __init__(self, root):
        super().__init__(root)
        self.window.title("Day Trader   /   Save Alpaca paper credentials")
        self.window.geometry("760x625")
        self.session = Enrollment()
        self.reset_body()
        self.title("Save a paper profile on this PC")
        self.note(
            "Use only the paper account you verified. This screen stores both values in Windows Credential Manager for this Windows user on this PC."
        )
        self.note(
            "After verification, the worker may read account data and use data.alpaca.markets for stock prices and news. It can place simulated orders only after you enable paper automation separately in the control panel."
        )
        self.note(
            "The previous one-time check remains separate. The new profile replaces any previous Day Trader paper entry. Other software running under your Windows account may also access this entry."
        )
        self.note(
            "Select Start private entry when ready. You will have two minutes. Saving does not enable trading."
        )
        self.approve_button = self.buttons("Start private entry", self.approve)

    def approve(self):
        if self.session.phase != "locked":
            return
        self.session.approve(True)
        self.reset_body()
        self.title("Alpaca paper credentials")
        self.note(
            "Confirm your Alpaca dashboard is in Paper mode. Both fields are masked. Ctrl+V pastes. Clear clipboard history yourself after use."
        )
        self.note(
            "Verify and save performs five read-only paper checks, then saves the pair for the worker. Trading stays off."
        )
        row = tk.Frame(self.body, bg=ui.LIGHT)
        row.pack(fill="x", pady=10)
        self.fields = ui.MaskedInputs(row, private=True, session=self.session)
        self.time_label = self.note("")
        self.verify_button = self.buttons("Verify and save", self.verify)
        self.fields.entries[0].focus_set()
        self.tick()

    def finish(self, result):
        self.session.cancel()
        self.reset_body()
        if self.session.saved:
            self.title("Paper profile saved")
            self.note(
                "Alpaca paper checks passed. Windows Credential Manager confirmed storage. Day Trader can now use the profile. Trading has not been enabled."
            )
            self.note(
                "Close this window. Use the updated Day Trader Paper panel to review the worker and decide when to enable automation."
            )
        elif self.session.writing:
            self.title("Storage could not be confirmed")
            self.note(
                "Check that automation is off and that the same paper account is selected. If needed, review the entry in Windows Credential Manager. No trading was enabled."
            )
        else:
            self.title("Profile not saved")
            self.note(result.code + "   " + result.message)
        self.note("Local input fields cleared. No credentials are printed or added to the journal.")
        self.buttons("Close", None)
        self.timer = self.window.after(180000, self.close)


if __name__ == "__main__":
    if len(sys.argv) != 1:
        raise SystemExit(2)
    root = tk.Tk()
    root.withdraw()
    window = SaveWindow(root)
    window.window.lift()
    window.window.attributes("-topmost", True)
    window.window.after(600, lambda: window.window.attributes("-topmost", False))
    root.mainloop()
