"""Nonmodal viewer for a pair of local lap records. The desktop owns replay."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
import re
from stat import S_ISREG
import tkinter as tk
from tkinter import filedialog

from lapsim.experiments import default_run_directory


_RUN_ID = re.compile(r"[0-9a-f]{64}")


class ComparisonView:
    """Only submit full run IDs. An earlier report survives edits and refusals."""

    def __init__(
        self, root: tk.Tk, submit: Callable[[str, str], None],
        initial: tuple[str, str] | None = None,
    ) -> None:
        self._submit = submit
        self._busy = False
        self.choosing = False
        self._has_report = False
        self.window = tk.Toplevel(root)
        self.window.title("LapSim · Open comparison")
        self.window.minsize(520, 360)
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        panel = tk.Frame(self.window, padx=16, pady=14)
        panel.pack(fill="both", expand=True)
        panel.columnconfigure(1, weight=1)
        panel.rowconfigure(6, weight=1)
        tk.Label(
            panel, text="Choose two local Centerline laps or paste their full run IDs. "
            "Differences are B minus A.", anchor="w", justify="left", wraplength=500,
        ).grid(row=0, column=0, columnspan=3, sticky="ew", pady=(0, 10))

        self.entries: list[tk.Entry] = []
        self.browse_buttons: list[tk.Button] = []
        for index, (letter, value) in enumerate(zip("AB", initial or ("", ""), strict=True)):
            row = index + 1
            tk.Label(panel, text=f"Run {letter} ID").grid(row=row, column=0, sticky="w")
            entry = tk.Entry(panel, width=66, font="TkFixedFont")
            entry.insert(0, value)
            entry.configure(validate="key", validatecommand=self._edited)
            entry.grid(row=row, column=1, sticky="ew", padx=8, pady=4)
            browse = tk.Button(
                panel, text=f"Browse {letter}…", command=lambda i=index: self._browse(i),
            )
            browse.grid(row=row, column=2, sticky="ew")
            self.entries.append(entry)
            self.browse_buttons.append(browse)

        actions = tk.Frame(panel)
        actions.grid(row=3, column=0, columnspan=3, sticky="ew", pady=8)
        self.verify_button = tk.Button(actions, text="Verify both", command=self._verify)
        self.verify_button.pack(side="left")
        self.copy_button = tk.Button(actions, text="Copy IDs", command=self._copy)
        self.copy_button.pack(side="left", padx=8)
        self.status = tk.StringVar(self.window, "Verify both laps to compare saved results.")
        tk.Label(
            panel, textvariable=self.status, anchor="w", justify="left", wraplength=500,
        ).grid(row=4, column=0, columnspan=3, sticky="ew")
        self.report_title = tk.StringVar(self.window, "Comparison report")
        tk.Label(
            panel, textvariable=self.report_title, anchor="w", font="TkHeadingFont",
        ).grid(row=5, column=0, columnspan=3, sticky="ew", pady=(12, 4))
        body = tk.Frame(panel)
        body.grid(row=6, column=0, columnspan=3, sticky="nsew")
        self.report = tk.Text(
            body, width=70, height=17, wrap="word", font="TkFixedFont",
            padx=8, pady=6, state="disabled", exportselection=False,
        )
        scroll = tk.Scrollbar(body, command=self.report.yview)
        self.report.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.report.pack(fill="both", expand=True)

    def present(self) -> None:
        self.window.deiconify()
        self.window.lift()
        if not self._busy and not self.choosing:
            self.entries[0].focus_set()

    def close(self) -> None:
        if not self._busy and not self.choosing:
            self.window.destroy()

    def _controls(self) -> None:
        state = "disabled" if self._busy or self.choosing else "normal"
        for widget in (*self.entries, *self.browse_buttons, self.verify_button, self.copy_button):
            widget.configure(state=state)

    def _previous(self, message: str) -> None:
        if self._has_report:
            self.report_title.set("Previous verified comparison")
        self.status.set(message)

    def _edited(self) -> bool:
        if self._busy or self.choosing:
            return False
        self._previous("Run IDs changed. Verify both laps to update the report.")
        return True

    def _browse(self, index: int) -> None:
        if self._busy or self.choosing:
            return
        letter = "AB"[index]
        self.choosing = True
        self._controls()
        try:
            directory = default_run_directory().resolve(strict=True)
            name = filedialog.askopenfilename(
                parent=self.window, initialdir=str(directory), title=f"Choose saved run {letter}",
                filetypes=(("LapSim runs", "*.json"),),
            )
            if not name:
                return
            # Reject other directories lexically. Never resolve a user-supplied
            # path or open the selection. The reader will recheck the local file.
            chosen = Path(name)
            if (chosen.parent != directory or chosen.suffix != ".json"
                    or not _RUN_ID.fullmatch(chosen.stem)
                    or not S_ISREG((directory / chosen.name).lstat().st_mode)):
                self._previous(f"Run {letter} needs a local JSON file named with its full run ID.")
                return
        except (OSError, RuntimeError, tk.TclError):
            self._previous(f"Cannot browse run {letter}. Check your saved laps or paste the full ID.")
            return
        finally:
            self.choosing = False
            self._controls()
        entry = self.entries[index]
        entry.delete(0, "end")
        entry.insert(0, chosen.stem)

    def _ids(self) -> tuple[str, str] | None:
        if self._busy or self.choosing:
            return None
        a, b = (entry.get().strip() for entry in self.entries)
        for letter, value in (("A", a), ("B", b)):
            if not _RUN_ID.fullmatch(value):
                self._previous(f"Run {letter} needs its full 64-character lowercase hexadecimal ID.")
                return None
        return a, b

    def _verify(self) -> None:
        ids = self._ids()
        if ids is not None:
            self._submit(*ids)

    def _copy(self) -> None:
        ids = self._ids()
        if ids is None:
            return
        try:
            self.window.clipboard_clear()
            self.window.clipboard_append("\n".join(ids))
        except tk.TclError:
            self.status.set("Could not copy. Select each ID in its field to copy it separately.")
        else:
            self.status.set("Copied the two run IDs, A first and B second.")

    def busy(self, active: bool) -> None:
        self._busy = active
        self._controls()
        if active:
            self._previous("Checking and replaying both saved laps…")

    def finish(self, report: str | None, error: str | None) -> None:
        if error is not None or not report:
            self._previous("Verification failed. " + (error or "No report was returned."))
            return
        self.report.configure(state="normal")
        self.report.delete("1.0", "end")
        self.report.insert("1.0", report)
        self.report.configure(state="disabled")
        self.report.yview_moveto(0)
        self._has_report = True
        self.report_title.set("Verified comparison")
        self.status.set("Both saved laps verified. Select text below to copy the report.")
