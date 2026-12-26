"""World-aligned wheel footprints on one verified four-wheel history page."""

from __future__ import annotations

from math import cos, degrees, hypot, isfinite, sin
import tkinter as tk
from tkinter import font, ttk

from .lab_grip import Box, Car, GripFrame, grip_frames
from .lab_grip_changes import GripChanges, change_line


_WIDTH, _HEIGHT = 384, 154
_CENTERS = (95, 289)
_CY = 87


def _scale(frame: GripFrame) -> float:
    """Fit both cars at one scale. Translate each view without rotating it."""
    radius = max(
        hypot(w.x - car.x, w.y - car.y)
        for car in frame.cars for w in car.contacts
    )
    if radius <= 0 or not isfinite(radius) or not isfinite(43 / radius):
        raise ValueError("Cannot project the saved wheel footprint")
    return 43 / radius


def _number(value: float) -> str:
    # Rounding a patch edge can put an adjacent contact on the wrong side.
    return str(value).removesuffix(".0")


def _bounds(name: str, box: Box) -> list[str]:
    return [
        f"{name} X [{_number(box.xmin)}, {_number(box.xmax)}] m",
        f"{name} Y [{_number(box.ymin)}, {_number(box.ymax)}] m",
    ]


def _affected(frame: GripFrame, zone: str) -> str:
    names = [", ".join(w.label for w in car.contacts if w.zone == zone) for car in frame.cars]
    if not any(names):
        return ""
    return f"A {names[0] or 'none'}   B {names[1] or 'none'}"


def _change_note(frame: GripFrame, changes: GripChanges) -> str:
    """Keep a short guide next to the clock, including on the other tabs."""
    if frame.final:
        return "Final state · no grip sample."
    if not changes.indices:
        return "No grip changes recorded."
    group = changes.at(frame.index)
    if not group:
        count = len(changes.indices)
        return f"Grip map · {count} sample{'s' if count != 1 else ''} with changes"
    first = group[0]
    if all(c.before == first.before and c.after == first.after for c in group):
        if len(group) <= 2:
            wheels = ", ".join(f"{c.side} {c.wheel}" for c in group) + " ·"
        else:
            wheels = f"{len(group)} wheels"
        values = f"{_number(first.before)}× → {_number(first.after)}×"
        note = f"Grip map · {wheels} {first.direction} · {values}"
        if len(note) <= 42:
            return note
    up = sum(c.direction == "up" for c in group)
    count = len(group)
    return f"Grip map · {count} change{'s' if count != 1 else ''} ({up} up, {count - up} down)"


def _readout(frame: GripFrame, changes: GripChanges) -> str:
    kind = "final state" if frame.final else "interval start"
    lines = [
        f"Run ID: {frame.run_id}",
        f"Sample {frame.index} · {frame.time_s} s · {kind}",
    ]
    if frame.final:
        lines.append("Final state only. No grip or forces at this boundary.")
    else:
        outside = _affected(frame, "outside")
        if outside:
            lines.append(f"Outside road domain   {outside}")
        group = changes.at(frame.index)
        if group:
            lines.append("Grip changes since the previous sample")
            lines.extend("• " + change_line(change) for change in group)
        elif not changes.indices:
            lines.append("No grip changes recorded.")
        if frame.patch is None:
            lines.append("No grip patch.")
        elif frame.multiplier is not None:
            note = f"Shaded area · {_number(frame.multiplier)}× grip"
            if not outside:
                note += f"   Base road · {_number(frame.base)}×"
            lines.append(note)
            on_patch = _affected(frame, "patch")
            if on_patch:
                lines.append(f"On patch   {on_patch}")
            else:
                lines.append("No valid patch contacts." if outside else "All wheels clear of patch.")
    header = f"Wheel{'X (m)':>10} {'Y (m)':>10} "
    lines.append(header + ("Position" if frame.final else "Zone    Grip ×"))
    for car in frame.cars:
        for w in car.contacts:
            row = f"{car.side} {w.label} {w.x:+10.7g} {w.y:+10.7g} "
            lines.append(row + ("state" if frame.final else f"{w.zone:<7} {w.grip:.7g}"))
    lines.extend((
        "",
        "The maps follow each car at the same scale.",
        "World X points right and Y points up.",
        "The arrow shows heading, positive counterclockwise.",
        "FL/FR are front left/right, RL/RR rear left/right.",
    ))
    if not frame.final:
        lines.extend((
            "Changes compare consecutive valid interval starts.",
            "Circles show the base road.",
            f"Base multiplier: {_number(frame.base)}",
        ))
        if frame.patch is not None and frame.multiplier is not None:
            lines.extend((
                "Squares mark contacts on the shaded patch.",
                f"Patch multiplier: {_number(frame.multiplier)}",
                *_bounds("Patch", frame.patch),
            ))
        if frame.domain is not None:
            lines.extend((
                "Red crosses are outside the road domain.",
                "Changes skip both sides of an outside reading.",
                "Dashed red lines show its visible edges.",
                *_bounds("Domain", frame.domain),
            ))
    return "\n".join(lines)


def _clip(box: Box, car: Car, cx: int, scale: float):
    """Return the visible fill and only real edges, even for oversized boxes."""
    left = cx + (box.xmin - car.x) * scale
    right = cx + (box.xmax - car.x) * scale
    top = _CY - (box.ymax - car.y) * scale
    bottom = _CY - (box.ymin - car.y) * scale
    x0, x1 = max(left, cx - 94), min(right, cx + 94)
    y0, y1 = max(top, 22), min(bottom, 152)
    fill = (x0, y0, x1, y1) if x0 < x1 and y0 < y1 else None
    edges = {}
    for end, x in (("xmin", left), ("xmax", right)):
        if x0 <= x <= x1 and y0 < y1:
            edges[end] = (x, y0, x, y1)
    for end, y in (("ymin", bottom), ("ymax", top)):
        if y0 <= y <= y1 and x0 < x1:
            edges[end] = (x0, y, x1, y)
    return fill, edges


class GripMap(tk.Frame):
    """Only frozen geometry belongs to this tab. Moving the cursor is read-only."""

    def __init__(self, parent: ttk.Notebook, data: dict) -> None:
        super().__init__(parent)
        frames = grip_frames(data)
        self.changes = GripChanges(frames)
        self._pages = tuple(
            (f, _scale(f), _readout(f, self.changes), _change_note(f, self.changes))
            for f in frames
        )
        self._label = font.nametofont("TkDefaultFont", root=self).copy()
        self._label.configure(size=-12, weight="bold")
        self._fixed = font.nametofont("TkFixedFont", root=self).copy()
        self._fixed.configure(size=-13)
        self.canvas = tk.Canvas(
            self, width=_WIDTH, height=_HEIGHT, highlightthickness=0, borderwidth=0,
            scrollregion=(0, 0, _WIDTH, _HEIGHT),
        )
        self.canvas.pack(side="left", anchor="n")
        pan = tk.Scrollbar(self, command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=pan.set)
        pan.pack(side="left", fill="y", padx=(0, 6))
        self.details = tk.Text(
            self, width=40, height=9, font=self._fixed, wrap="char", padx=6, pady=4,
            state="disabled", exportselection=False,
        )
        scroll = tk.Scrollbar(self, command=self.details.yview)
        self.details.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.details.pack(fill="both", expand=True)

    def show(self, index: int) -> str:
        frame, scale, text, note = self._pages[index]
        self.canvas.delete("all")
        for car, cx in zip(frame.cars, _CENTERS, strict=True):
            self._panel(frame, car, cx, scale)
        self.details.configure(state="normal")
        self.details.replace("1.0", "end", text)
        self.details.configure(state="disabled")
        return note

    def _panel(self, frame: GripFrame, car: Car, cx: int, scale: float) -> None:
        canvas = self.canvas
        ink = "#125d99" if car.side == "A" else "#a23e09"
        canvas.create_rectangle(cx - 94, 0, cx + 94, 152, fill="#f2f6fa", outline="")
        canvas.create_text(
            cx - 88, 11, anchor="w", font=self._label, fill=ink,
            text=f"{car.side} · heading {degrees(car.heading):+.2f}°",
            tags=(f"title_{car.side}",),
        )
        canvas.create_text(cx + 89, 11, anchor="e", font=self._label, fill="#33495b", text="X→ Y↑")
        if not frame.final:
            for name, box in (("patch", frame.patch), ("domain", frame.domain)):
                if box is None:
                    continue
                tag = f"{name}_{car.side}"
                area, edges = _clip(box, car, cx, scale)
                if name == "patch" and area:
                    canvas.create_rectangle(*area, fill="#cbf1e7", outline="", tags=(tag,))
                for end, coords in edges.items():
                    canvas.create_line(
                        *coords, fill="#167567" if name == "patch" else "#b62234",
                        dash=() if name == "patch" else (4, 3), tags=(f"{tag}_{end}",),
                    )
        points = [
            (cx + (w.x - car.x) * scale, _CY - (w.y - car.y) * scale)
            for w in car.contacts
        ]
        for left, right in (points[:2], points[2:]):
            canvas.create_line(left, right, fill="#718697", width=2)
        canvas.create_oval(cx - 2, _CY - 2, cx + 2, _CY + 2, fill=ink, outline="")
        canvas.create_line(
            cx, _CY, cx + 22 * cos(car.heading), _CY - 22 * sin(car.heading),
            arrow="last", fill=ink, width=2, tags=(f"heading_{car.side}",),
        )
        for w, (x, y) in zip(car.contacts, points, strict=True):
            zone = "state" if frame.final else w.zone
            suffix = f"{car.side}_{w.label}"
            tags = (f"grip_{suffix}", zone)
            bounds = (x - 5, y - 5, x + 5, y + 5)
            if zone == "outside":
                canvas.create_rectangle(*bounds, fill="white", outline="#b62234", tags=tags)
                for dy in (-5, 5):
                    canvas.create_line(x - 5, y - dy, x + 5, y + dy, fill="#b62234", width=2)
            elif zone == "patch":
                canvas.create_rectangle(*bounds, fill="#007365", outline="#004c44", tags=tags)
            else:
                canvas.create_oval(
                    *bounds, fill="" if frame.final else ink, outline=ink, width=2, tags=tags,
                )
            distance = hypot(x - cx, y - _CY) or 1
            canvas.create_text(
                x + 19 * (x - cx) / distance, y + 13 * (y - _CY) / distance,
                text=w.label, fill="#153047", font=self._label, tags=(f"label_{suffix}",),
            )
