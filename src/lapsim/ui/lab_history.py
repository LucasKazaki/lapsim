"""Read-only history for a saved, replayed four-wheel experiment."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from heapq import nlargest
from math import degrees, isfinite
from os import scandir
from pathlib import Path
import re
import stat
import tkinter as tk
from tkinter import filedialog, font, ttk
from typing import TYPE_CHECKING

from lapsim.experiments.dynamics_record import default_dynamics_run_directory
from .lab_cursor import cursor_text
from .lab_grip_view import GripMap


if TYPE_CHECKING:
    from .dynamics_lab import ManeuverSettings


_ID = re.compile(r"[0-9a-f]{64}")
_SERIES = (("A", "#125d99", ()), ("B", "#b34200", (7, 4)))


def _directory() -> Path:
    directory = default_dynamics_run_directory().absolute()
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise ValueError("Not a local run directory")
    return directory


def _stamp(path: Path) -> int | None:
    """Filter names without opening any records. The reader checks again."""
    if path.suffix != ".json" or not _ID.fullmatch(path.stem):
        return None
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        return None
    return info.st_mtime_ns


def _recent_runs(directory: Path) -> list[tuple[int, str]]:
    """The 50 newest local names, with the same tie-break as Latest."""
    def candidates():
        with scandir(directory) as files:
            for item in files:
                path = directory / item.name
                try:
                    stamp = _stamp(path)
                except FileNotFoundError:  # Removed during enumeration.
                    continue
                if stamp is not None:
                    yield stamp, path.stem

    return nlargest(50, candidates())


def _id_font(master: tk.Misc) -> font.Font:
    """Fit a full digest without changing the desktop's named fonts."""
    fixed = font.nametofont("TkFixedFont", root=master).copy()
    if fixed.measure("0" * 64) > 576:
        fixed.configure(size=-14)
    return fixed


class _RecentPicker:
    """A bounded, keyboard-accessible list of local names, never file contents."""

    def __init__(
        self, window: tk.Toplevel, runs: list[tuple[int, str]], use: Callable[[int, str], None],
    ) -> None:
        self.window = window
        window.title("LapSim · Recent four-wheel comparisons")
        window.geometry("920x300+24+40")
        self._fixed = _id_font(window)
        panel = tk.Frame(window, padx=12, pady=10)
        panel.pack(fill="both", expand=True)
        panel.columnconfigure(0, weight=1)
        panel.rowconfigure(1, weight=1)
        tk.Label(
            panel, text="Up to 50 most recent comparisons · newest first", font="TkHeadingFont",
        ).grid(row=0, column=0, sticky="w", pady=(0, 6))
        self.listbox = tk.Listbox(
            panel, selectmode="browse", exportselection=False, takefocus=True,
            font=self._fixed, width=87, height=min(10, max(4, len(runs))),
        )
        self.listbox.grid(row=1, column=0, sticky="nsew")
        down = tk.Scrollbar(panel, command=self.listbox.yview)
        down.grid(row=1, column=1, sticky="ns")
        across = tk.Scrollbar(panel, orient="horizontal", command=self.listbox.xview)
        across.grid(row=2, column=0, sticky="ew")
        self.listbox.configure(yscrollcommand=down.set, xscrollcommand=across.set)
        for stamp, run_id in runs:
            try:
                local = datetime.fromtimestamp(stamp // 1_000_000_000).isoformat(" ")
            except (OSError, OverflowError, ValueError):
                local = "Time unavailable"
            self.listbox.insert("end", f"{local:19}  {run_id}")
        self.listbox.selection_set(0)
        self.listbox.activate(0)

        def accept(_event=None):
            selected = self.listbox.curselection()
            if selected:
                use(*runs[selected[0]])
            return "break"

        footer = tk.Frame(panel)
        footer.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        self.use_button = tk.Button(footer, text="Use ID", command=accept)
        self.use_button.pack(side="right")
        self.cancel_button = tk.Button(footer, text="Cancel", command=window.destroy)
        self.cancel_button.pack(side="right", padx=6)
        tk.Label(
            footer, text="Local modification time · Press Enter to fill the ID, then Verify and plot.",
        ).pack(side="left")
        self.listbox.bind("<Return>", accept)
        self.listbox.bind("<KP_Enter>", accept)
        window.bind("<Escape>", lambda _event: window.destroy())
        self.listbox.focus_set()


def _limits(values: list[float]) -> tuple[float, float]:
    if not all(isfinite(v) for v in values):
        raise ValueError("Nonfinite plot coordinates")
    lo, hi = min(values), max(values)
    if lo == hi:
        pad = max(0.001, abs(lo) * 0.05)
        lo, hi = lo - pad, hi + pad
    if not isfinite(hi - lo):
        raise ValueError("Plot span is too large")
    return lo, hi


def _traces(data: dict, tag: str) -> dict[str, list[tuple[float, float]]]:
    """Use all saved boundaries, including t=0 and both final states."""
    series = {}
    for side in ("A", "B"):
        run = data["runs"][side]
        points = [
            (state["x_m"], state["y_m"]) if tag == "path"
            else (time_s, degrees(state["yaw_rate_rad_s"]))
            for time_s, state in zip(run["times_s"], run["states"], strict=True)
        ]
        if len(points) < 2:
            raise ValueError("Not enough saved states")
        series[side] = points
    return series


def _plot(canvas: tk.Canvas, data: dict, unit: int) -> None:
    canvas.create_rectangle(0, 0, 46 * unit, 13 * unit, fill="#f3f7fb", outline="")
    for column, (tag, title) in enumerate((
        ("path", "Trajectory · Y (m) vs X (m)"),
        ("yaw", "Yaw rate (°/s) vs time (s)"),
    )):
        series = _traces(data, tag)
        x0, x1 = _limits([x for points in series.values() for x, _ in points])
        y0, y1 = _limits([y for points in series.values() for _, y in points])
        left = (4.5 + column * 23) * unit
        right = left + 17 * unit
        top, bottom = 2.3 * unit, 10.8 * unit
        canvas.create_text(
            left, unit, text=title, anchor="w", fill="#132f47", font="TkHeadingFont",
        )
        for y, label in ((top, y1), ((top + bottom) / 2, y0 + (y1 - y0) / 2), (bottom, y0)):
            canvas.create_line(left, y, right, y, fill="#ccd9e3")
            canvas.create_text(
                left - 6, y, text=f"{label:.4g}", anchor="e",
                fill="#405668", font="TkSmallCaptionFont",
            )
        for x, label in ((left, x0), (right, x1)):
            canvas.create_line(x, top, x, bottom, fill="#ccd9e3")
            canvas.create_text(
                x, bottom + unit, text=f"{label:.4g}", anchor="w" if x == left else "e",
                fill="#405668", font="TkSmallCaptionFont",
            )
        for side, color, dash in _SERIES:
            coords = [
                (left + (x - x0) / (x1 - x0) * (right - left),
                 bottom - (y - y0) / (y1 - y0) * (bottom - top))
                for x, y in series[side]
            ]
            canvas.create_line(
                *coords, fill=color, width=2, dash=dash, tags=(f"{tag}_{side}",),
            )


def _readout(parent: tk.Frame, text: str, *, table: bool = False) -> tk.Text:
    view = tk.Text(
        parent, width=74, height=12, wrap="none" if table else "word", font="TkFixedFont",
        padx=8, pady=6, exportselection=False,
    )
    view.insert("1.0", text)
    view.configure(state="disabled")
    if table:
        across = tk.Scrollbar(parent, orient="horizontal", command=view.xview)
        view.configure(xscrollcommand=across.set)
        across.pack(side="bottom", fill="x")
    scroll = tk.Scrollbar(parent, command=view.yview)
    view.configure(yscrollcommand=scroll.set)
    scroll.pack(side="right", fill="y")
    view.pack(fill="both", expand=True)
    return view


class _Cursor:
    """Inspect the exact state boundaries on one verified page."""

    def __init__(self, page: tk.Frame, canvas: tk.Canvas, text: str, data: dict) -> None:
        # Freeze just the readouts and rendered points. A replacement page is
        # still hidden here, so a bad boundary cannot displace the old results.
        count = len(data["runs"]["A"]["states"])
        self._rows = tuple(cursor_text(data, i) for i in range(count))
        self._canvas = canvas
        self._tracks = []
        for plot in ("path", "yaw"):
            for side, color, _ in _SERIES:
                tag = f"{plot}_{side}"
                points = tuple(canvas.coords(tag))
                if len(points) != 2 * count:
                    raise ValueError("Saved plots do not share the same sample count")
                marker = canvas.create_oval(
                    0, 0, 0, 0, fill=color, outline="white", tags=(f"cursor_{tag}",),
                )
                # Concentric markers keep both runs visible at a shared state.
                self._tracks.append((marker, 6 if side == "A" else 3, points))

        legend = tk.Frame(page)
        legend.pack(fill="x")
        self.clock = tk.StringVar(page)
        self._fixed = _id_font(page)
        self.clock_label = tk.Label(legend, textvariable=self.clock, font=self._fixed)
        self.clock_label.pack(side="left")
        self.change_note = tk.StringVar(page)
        self.change_label = tk.Label(
            legend, textvariable=self.change_note, anchor="e", justify="right", wraplength=352,
        )
        self.change_label.pack(side="right", padx=(6, 0))

        bar = tk.Frame(page)
        bar.pack(fill="x", pady=(1, 4))
        self._index = tk.IntVar(page, 0)
        self.previous_change_button = tk.Button(
            bar, text="Previous change", command=lambda: self._jump(-1),
        )
        self.previous_change_button.pack(side="left", padx=(0, 4))
        self.previous_button = tk.Button(bar, text="Previous", command=lambda: self._step(-1))
        self.previous_button.pack(side="left")
        self.next_change_button = tk.Button(
            bar, text="Next change", command=lambda: self._jump(1),
        )
        self.next_change_button.pack(side="right", padx=(4, 0))
        self.next_button = tk.Button(bar, text="Next", command=lambda: self._step(1))
        self.next_button.pack(side="right")
        self.scale = tk.Scale(
            bar, orient="horizontal", from_=0, to=count - 1, resolution=1,
            variable=self._index, showvalue=False, takefocus=True,
        )
        self.scale.pack(side="left", fill="x", expand=True, padx=8)

        self.tabs = ttk.Notebook(page)
        summary = tk.Frame(self.tabs)
        forces = tk.Frame(self.tabs)
        self.tabs.add(summary, text="Summary")
        self.tabs.add(forces, text="Wheel forces")
        self.grip = GripMap(self.tabs, data)
        self.tabs.add(self.grip, text="Grip map")
        self.report = _readout(summary, text)
        self.details = _readout(forces, "", table=True)
        self.tabs.select(0)
        self.tabs.pack(fill="both", expand=True)
        self._refresh()
        # Synchronous changes avoid queued slider commands outliving a page.
        self._trace = self._index.trace_add("write", self._refresh)
        self.scale.bind("<Destroy>", self._disconnect, add="+")

    def _disconnect(self, _event: tk.Event) -> None:
        self._index.trace_remove("write", self._trace)

    def _step(self, delta: int) -> None:
        self.scale.set(self.scale.get() + delta)

    def _jump(self, direction: int) -> None:
        changes = self.grip.changes
        find = changes.previous if direction < 0 else changes.next
        destination = find(self._index.get())
        if destination is not None:
            # The existing scale trace owns all updates, including on hidden tabs.
            self.scale.set(destination)
            self.grip.details.yview_moveto(0)

    def _refresh(self, *_args: str) -> None:
        index = self._index.get()
        clock, text = self._rows[index]
        for marker, radius, points in self._tracks:
            x, y = points[2 * index:2 * index + 2]
            self._canvas.coords(marker, x - radius, y - radius, x + radius, y + radius)
        self.clock.set(clock)
        self.previous_button.configure(state="normal" if index else "disabled")
        self.next_button.configure(state="normal" if index + 1 < len(self._rows) else "disabled")
        changes = self.grip.changes
        self.previous_change_button.configure(
            state="disabled" if changes.previous(index) is None else "normal"
        )
        self.next_change_button.configure(
            state="disabled" if changes.next(index) is None else "normal"
        )
        self.details.configure(state="normal")
        self.details.replace("1.0", "end", text)
        self.details.configure(state="disabled")
        self.change_note.set(self.grip.show(index))


class LabHistory:
    """The lab owns the worker. Choosing a filename only fills in the run ID."""

    def __init__(
        self, parent: tk.Toplevel, submit: Callable[[str], None],
        open_draft: Callable[[tuple[str, ManeuverSettings]], bool] | None = None,
    ) -> None:
        self._submit = submit
        self._cancel: Callable[[], bool] | None = None
        self._open_draft = open_draft
        self._draft: tuple[str, ManeuverSettings] | None = None
        self._busy = False
        self.choosing = False
        self.picker: _RecentPicker | None = None
        self._shown = ""
        self.window = tk.Toplevel(parent)
        self.window.title("LapSim · Verify four-wheel history")
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        linespace = font.nametofont("TkDefaultFont", root=parent).metrics("linespace")
        # Reserve room below the plots for the cursor, tabs and 154 px contact
        # map even when the interpreter uses larger point sizes.
        self._unit = min(17, max(16, linespace))
        self.window.geometry("960x650+16+12")
        self.window.minsize(920, 640)
        self._fixed = _id_font(self.window)
        panel = tk.Frame(self.window, padx=12, pady=5)
        panel.pack(fill="both", expand=True)
        panel.columnconfigure(1, weight=1)
        panel.rowconfigure(4, weight=1)
        tk.Label(panel, text="Run ID").grid(row=0, column=0, sticky="w")
        self.entry = tk.Entry(
            panel, width=65, font=self._fixed, validate="key", validatecommand=self._edit,
        )
        self.entry.grid(row=0, column=1, sticky="ew", padx=8)
        self.latest_button = tk.Button(panel, text="Latest", command=self._latest)
        self.latest_button.grid(row=0, column=2)
        # Give the ID field a dedicated row with Latest. A narrower entry can
        # otherwise hide the end of a 64-character ID during verification.
        actions = tk.Frame(panel)
        actions.grid(row=1, column=0, columnspan=3, sticky="ew", pady=3)
        self.recent_button = tk.Button(actions, text="Recent…", command=self._recent)
        self.recent_button.pack(side="left", padx=(0, 6))
        self.browse_button = tk.Button(actions, text="Browse…", command=self._browse)
        self.browse_button.pack(side="left", padx=(0, 6))
        self.verify_button = tk.Button(actions, text="Verify and plot", command=self._verify)
        self.verify_button.pack(side="left")
        self.copy_button = tk.Button(actions, text="Copy ID", command=self._copy)
        self.copy_button.pack(side="left", padx=8)
        self.cancel_button = tk.Button(
            actions, text="Cancel", command=self._request_cancel, state="disabled",
        )
        self.status = tk.StringVar(self.window, "Choose a saved comparison or paste its full ID.")
        self.status_label = tk.Label(
            actions, textvariable=self.status, anchor="w", justify="left", wraplength=370,
        )
        self.status_label.pack(side="left", fill="x", expand=True)
        self.report_title = tk.StringVar(self.window, "Four-wheel comparison")
        heading = tk.Frame(panel)
        heading.grid(row=2, rowspan=2, column=0, columnspan=3, sticky="ew", pady=(0, 3))
        self.draft_button = tk.Button(
            heading, text="New comparison", state="disabled", command=self._new_comparison,
        )
        if open_draft is not None:
            self.draft_button.pack(side="right", padx=(6, 0))
        self.title_label = tk.Label(
            heading, textvariable=self.report_title, anchor="w", font="TkHeadingFont",
        )
        self.title_label.pack(fill="x")
        self.legend_label = tk.Label(
            heading, text="A · solid blue     B · dashed orange     Independent axis scales · synthetic model",
            anchor="w",
        )
        self.legend_label.pack(fill="x")
        self._holder = tk.Frame(panel)
        self._holder.grid(row=4, column=0, columnspan=3, sticky="nsew")
        self._holder.columnconfigure(0, weight=1)
        self._holder.rowconfigure(0, weight=1)
        self._page = tk.Frame(self._holder)
        self.canvas, self.report, self.cursor = self._render(self._page, "", None)
        self._page.grid(row=0, column=0, sticky="nsew")

    def _render(
        self, page: tk.Frame, text: str, data: dict | None,
    ) -> tuple[tk.Canvas, tk.Text, _Cursor | None]:
        canvas = tk.Canvas(
            page, width=46 * self._unit, height=13 * self._unit, highlightthickness=0, bd=0,
        )
        canvas.pack(pady=(0, 3))
        if data is None:
            canvas.create_rectangle(
                0, 0, 46 * self._unit, 13 * self._unit, fill="#f3f7fb", outline="",
            )
            canvas.create_text(
                23 * self._unit, 6 * self._unit, fill="#405668",
                text="Verify a saved run to see both trajectories and yaw rates.",
                font="TkHeadingFont",
            )
            return canvas, _readout(page, text), None
        _plot(canvas, data, self._unit)
        cursor = _Cursor(page, canvas, text, data)
        return canvas, cursor.report, cursor

    def present(self) -> None:
        if not self.choosing:
            self.window.deiconify()
            self.window.lift()
            if not self._busy:
                self.entry.focus_set()

    def close(self) -> None:
        if not self._busy and not self.choosing:
            self.window.destroy()

    def _controls(self) -> None:
        state = "disabled" if self._busy or self.choosing else "normal"
        for widget in (self.entry, self.latest_button, self.recent_button, self.browse_button,
                       self.verify_button, self.copy_button):
            widget.configure(state=state)
        self.draft_button.configure(state=state if self._draft else "disabled")

    def _previous(self, message: str) -> None:
        self._draft = None
        self.draft_button.configure(state="disabled")
        if self._shown:
            self.report_title.set(f"Previous verified comparison · {self._shown}")
        self.status.set(message)

    def _edit(self) -> bool:
        if self.choosing or self._busy:
            return False
        self._previous("Verify this ID to update the plots and report.")
        return True

    def _select(self, run_id: str) -> None:
        self.entry.delete(0, "end")
        self.entry.insert(0, run_id)
        self.entry.xview_moveto(0)

    def _latest(self) -> None:
        if self._busy or self.choosing:
            return
        try:
            newest = max(
                ((stamp, p.stem) for p in _directory().iterdir()
                 if (stamp := _stamp(p)) is not None),
                default=None,
            )
        except FileNotFoundError:
            newest = None
        except (OSError, ValueError):
            self._previous("Cannot list local comparisons. Check the saved runs folder.")
            return
        if newest is None:
            self._previous("No saved comparisons found. Run A/B in the lab first.")
        else:
            self._select(newest[1])
            self._previous("Latest file by modification time. Verify to view it.")

    def _recent(self) -> None:
        if self._busy or self.choosing:
            return
        try:
            directory = _directory()
            runs = _recent_runs(directory)
        except FileNotFoundError:
            self._previous("No saved comparisons found. Run A/B in the lab first.")
            return
        except (OSError, ValueError):
            self._previous("Cannot list local comparisons. Check the saved runs folder.")
            return
        if not runs:
            self._previous("No saved comparisons found. Run A/B in the lab first.")
            return

        def choose(stamp: int, run_id: str) -> None:
            if self._busy or self.picker is None or self.picker.window is not window:
                return
            try:
                eligible = _directory() == directory and _stamp(directory / (run_id + ".json")) == stamp
            except (OSError, ValueError):
                eligible = False
            window.destroy()
            if not self._live():
                return
            if not eligible:
                self._previous("That file changed or is unavailable. Open Recent again.")
                return
            self._select(run_id)
            self._previous("Selected a local comparison. Verify and plot to view it.")
            self.verify_button.focus_set()

        def closed(event: tk.Event) -> None:
            if event.widget is window:
                self.picker = None
                self.choosing = False
                # Lab shutdown can destroy the controls before this child.
                if self._live() and self.entry.winfo_exists():
                    self._controls()
                    self.recent_button.focus_set()

        window = tk.Toplevel(self.window)
        window.bind("<Destroy>", closed)
        self.choosing = True
        self._controls()
        try:
            window.transient(self.window)
            self.picker = _RecentPicker(window, runs, choose)
        except tk.TclError:
            window.destroy()
            if self._live():
                self._previous("Cannot show recent comparisons. Browse or paste a full ID.")

    def _live(self) -> bool:
        try:
            return bool(self.window.winfo_exists())
        except tk.TclError:  # The parent closed while a native dialog was active.
            return False

    def _browse(self) -> None:
        if self._busy or self.choosing:
            return
        self.choosing = True
        try:
            self._controls()
            directory = _directory()
            name = filedialog.askopenfilename(
                parent=self.window, initialdir=str(directory), title="Choose a four-wheel comparison",
                filetypes=(("Saved comparisons", "*.json"),),
            )
            if not name or not self._live():
                return
            # Reject foreign paths before checking metadata. Only the ID leaves this window.
            chosen = Path(name)
            if (chosen.parent != directory or _directory() != directory
                    or _stamp(directory / chosen.name) is None):
                self._previous("Choose a local JSON file named with its full run ID.")
                return
        except (OSError, ValueError, tk.TclError):
            if self._live():
                self._previous("Cannot browse saved comparisons. Check the folder or paste the full ID.")
            return
        finally:
            self.choosing = False
            if self._live():
                self._controls()
        if self._live():
            self._select(chosen.stem)

    def _id(self) -> str | None:
        if self._busy or self.choosing:
            return None
        run_id = self.entry.get()
        if not _ID.fullmatch(run_id):
            self._previous("Enter the full run ID using 64 lowercase hexadecimal characters.")
            return None
        return run_id

    def _new_comparison(self) -> None:
        draft = self._draft
        if draft is None or self._open_draft is None or self._id() != draft[0]:
            return
        # Keep one owner across nested Tk callbacks during window creation.
        self.choosing = True
        self._controls()
        try:
            opened = self._open_draft(draft)
        except (ValueError, RuntimeError, tk.TclError):
            opened = False
        finally:
            self.choosing = False
            if self._live():
                self._controls()
        if self._live():
            self.status.set("Copy opened in a new lab." if opened else
                            "Cannot open a new lab right now. Try again.")

    def _verify(self) -> None:
        if run_id := self._id():
            self._submit(run_id)

    def _copy(self) -> None:
        if run_id := self._id():
            try:
                self.window.clipboard_clear()
                self.window.clipboard_append(run_id)
            except tk.TclError:
                self.status.set("Could not copy. Select the ID in its field to copy it manually.")
            else:
                self.status.set("Copied the run ID from the entry.")

    def busy(self, active: bool, cancel: Callable[[], bool] | None = None) -> None:
        self._busy = active
        self._cancel = cancel if active else None
        self._controls()
        if active:
            self._previous("Checking saved comparison…")
        if self._cancel is not None:
            self.cancel_button.configure(state="normal")
            self.cancel_button.pack(side="left", before=self.status_label, padx=(0, 8))
        else:
            self.cancel_button.configure(state="disabled")
            self.cancel_button.pack_forget()

    def show_progress(self, side: str, completed: int, total: int) -> None:
        if self._cancel is not None and self._live():
            self.status.set(f"Verifying {side} · {completed}/{total} steps")

    def _request_cancel(self) -> None:
        cancel = self._cancel
        if cancel is not None:
            self._cancel = None
            self.cancel_button.configure(state="disabled")
            if cancel():
                self.status.set("Cancelling verification…")

    def cancelled(self) -> None:
        self._previous("Verification cancelled.")

    def finish(self, result: tuple[str, dict] | None, error: str | None) -> bool:
        if not self._live():
            return False
        if self._busy:
            self.busy(False)
        if error is not None or result is None:
            self._previous("Verification failed. " + (error or "No record returned."))
            return False
        # Build a hidden result page synchronously. A plotting or text failure
        # must never pair new statistics with a previous comparison's paths.
        page = None
        try:
            text, data = result
            run_id = data["run_id"]
            if (
                not run_id or run_id != self._id()
                or not text.startswith(f"Four-wheel replay verified\nRun ID: {run_id}\n")
            ):
                raise ValueError("Wrong replay identity")
            page = tk.Frame(self._holder)
            canvas, report, cursor = self._render(page, text, data)
            covered = data["validity"]["both_runs_within_declared_road_domain"]
            page.grid(row=0, column=0, sticky="nsew")
        except (ArithmeticError, AttributeError, LookupError, RuntimeError, TypeError,
                ValueError, tk.TclError):
            if page is not None:
                page.destroy()
            self._previous("Could not display this replay. Check the ID and retry.")
            return False
        self._page.destroy()
        self._page, self.canvas, self.report, self.cursor = page, canvas, report, cursor
        self._shown = run_id[:12] if covered else f"{run_id[:12]} · INVALID ROAD DOMAIN"
        self.report_title.set(f"Verified comparison · {self._shown}")
        self.status.set("Four-wheel replay verified." if covered else
                        "Invalid road domain. Replay verified, ranking withheld.")
        if self._open_draft is not None:
            from .lab_draft import draft_settings

            # Pin the immutable inputs from the exact successful render.
            # Editing or rejecting an ID leaves the plots, never this action.
            try:
                self._draft = (run_id, draft_settings(data))
            except ValueError:
                self._draft = None
                if covered:
                    self.status.set("Verified · view only. Settings exceed the lab controls.")
            self._controls()
        return True
