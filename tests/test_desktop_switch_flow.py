"""Exercise desktop controls and replay the saved baseline and Garage comparison."""

from __future__ import annotations

from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import traceback
import time


# Keep the timed roles' samples in memory. Relay only a completed child's
# fixed labels and durations after the supervisor's existing custody checks.
_STARTUP = ("tk_import", "tk_create", "desktop_imports", "inputs", "desktop_init")
_PHASE_ORDER = {
    "child": _STARTUP + (
        "first_idle", "opening_layout", "settings", "run_ui", "saved_checks",
        "local_receipts", "moved_receipts", "step_stop", "step_holds", "resume_ui",
        "switch_back", "lab_open", "short_save_ui", "lab_resize_close", "long_open",
        "long_save_ui", "pending_open", "pending_close", "cleanup",
    ),
    "paired": _STARTUP + (
        "first_update", "pair_open", "verify_ab", "report_checks", "refuse_incompatible",
        "refuse_damaged", "reverse_setup", "verify_ba", "history_open", "first_history",
        "refusals", "second_history", "cancel_a", "cancel_b", "journey_replay_ui",
        "navigation", "draft_saves", "history_close", "cleanup",
    ),
    "draft-reopen": _STARTUP + (
        "first_update", "lab_open", "history_open", "verify_match_ui", "inspect_match",
        "verify_edit_ui", "inspect_edit", "cleanup",
    ),
}
_TIMED_CHILD = (
    __name__ == "__main__" and len(sys.argv) > 1
    and sys.argv[1].startswith("--") and sys.argv[1][2:] in _PHASE_ORDER
)
_CLOCKS: list[tuple[str, int, int, int]] = []


_LONG_CLOCKS: list[tuple[str, int, int]] = []
_LONG_STEPS = (
    "launch", "prepare_a", "solve_a", "prepare_b", "solve_b", "before_capture",
    "validate_a", "replay_a", "validate_b", "replay_b", "finish_capture", "before_save",
    "save", "worker_tail", "exit_observed", "before_draw", "draw", "present_tail", "ui_tail",
)


@contextmanager
def _time_long_save(lab):
    """Partition only the installed 800-step pair, with no progress hooks or extra solves."""
    if not _TIMED_CHILD:
        yield
        return
    from contextlib import ExitStack
    from unittest.mock import patch

    from lapsim.experiments import dynamics_record
    from lapsim.ui import dynamics_lab

    def mark(label):
        _LONG_CLOCKS.append((label, time.monotonic_ns(), time.process_time_ns()))

    def observe(owner, name, *intervals):
        original = getattr(owner, name)
        calls = iter(intervals)

        def measured(*args, **kwargs):
            if name == "_draw_results" and not kwargs.get("immediate"):
                return original(*args, **kwargs)
            start, end = next(calls, ("unexpected", "unexpected"))
            if name == "_present_comparison" and (args[0].worker is None or args[0].worker.is_alive()):
                start = "unretired"
            mark(start)
            result = original(*args, **kwargs)
            mark(end)
            return result

        stack.enter_context(patch.object(owner, name, measured))

    # The worker's run() returns before the thread exits. The next observation
    # is at presentation on Tk's thread, after the usual poll sees it dead.
    with ExitStack() as stack:
        observe(dynamics_lab._ComparisonJob, "run", ("launch", "worker_tail"))
        observe(dynamics_lab, "run_planar_dynamics", ("prepare_a", "solve_a"), ("prepare_b", "solve_b"))
        observe(dynamics_lab, "capture_dynamics_comparison", ("before_capture", "finish_capture"))
        observe(dynamics_record, "run_planar_dynamics", ("validate_a", "replay_a"), ("validate_b", "replay_b"))
        observe(dynamics_record.DynamicsComparisonRecord, "save", ("before_save", "save"))
        observe(lab, "_present_comparison", ("exit_observed", "present_tail"))
        # Immediate draw includes the synchronous canvas.draw(), not a physical paint observation.
        observe(lab, "_draw_results", ("before_draw", "draw"))
        yield


def _phase(label: str) -> None:
    # Process CPU includes worker threads. Intervals that pump Tk include
    # rendering, waits and checks; no inference of physical paint or focus.
    if _TIMED_CHILD:
        wall = time.monotonic_ns()
        cpu = time.process_time_ns()
        _CLOCKS.append((label, wall, cpu, time.monotonic_ns() - wall))


def _publish_phases(role: str, output: str, started: float) -> None:
    # Python 3.11+ on Windows and Linux shares the monotonic clock between
    # processes. CPU deltas are strictly within the child and can exceed wall.
    end = time.monotonic_ns()
    prefix = "_DESKTOP_CLOCKS="
    packet, = (line[len(prefix):] for line in output.splitlines() if line.startswith(prefix))
    assert len(packet) <= 4096
    samples = json.loads(packet)
    labels = ("origin", *_PHASE_ORDER[role])
    assert isinstance(samples, list) and len(samples) == len(labels)
    for sample, expected in zip(samples, labels, strict=True):
        assert isinstance(sample, list) and len(sample) == 4 and sample[0] == expected
        assert all(type(value) is int and 0 <= value < 2**63 for value in sample[1:])

    def ms(ns: int) -> float:
        assert ns >= 0
        return round(ns / 1_000_000, 3)

    rows = [
        [label, ms(wall - prior[1]), ms(cpu - prior[2])]
        for prior, (label, wall, cpu, _) in zip(samples[:-1], samples[1:], strict=True)
    ]
    # launch includes interpreter and script startup. tail includes shutdown,
    # pipe drain and custody checks. clock estimates sampling only (included
    # in elapsed time); packet formatting and relay are not subtracted.
    print("DESKTOP_PHASES=" + json.dumps(dict(
        role=role, rows=rows, clock_ms=ms(sum(sample[3] for sample in samples)),
        launch_ms=ms(samples[0][1] - round(started * 1_000_000_000)),
        tail_ms=ms(end - samples[-1][1]),
    ), separators=(",", ":")), flush=True)
    if role == "child":
        prefix = "_LONG_CLOCKS="
        packet, = (line[len(prefix):] for line in output.splitlines() if line.startswith(prefix))
        assert len(packet) <= 2048
        detail = json.loads(packet)
        assert isinstance(detail, list) and len(detail) == len(_LONG_STEPS) - 1
        start = labels.index("long_open")
        _, wall, cpu, _ = samples[start]
        _, end_wall, end_cpu, _ = samples[start + 1]
        detail.append(["ui_tail", end_wall, end_cpu])
        # Capture includes input checks around the two replays. CPU includes all
        # threads. ui_tail includes control cleanup, Tk and the existing poll sleep.
        parts = []
        for sample, expected in zip(detail, _LONG_STEPS, strict=True):
            assert isinstance(sample, list) and len(sample) == 3 and sample[0] == expected
            assert all(type(v) is int and 0 <= v < 2**63 for v in sample[1:])
            parts.append([expected, ms(sample[1] - wall), ms(sample[2] - cpu)])
            wall, cpu = sample[1:]
        print("LONG_SAVE_PHASES=" + json.dumps({"role": role, "rows": parts}, separators=(",", ":")), flush=True)


def _select(option, label: str) -> None:
    assert option.cget("state") == "normal"
    menu = option["menu"]
    index, = (i for i in range(menu.index("end") + 1) if menu.entrycget(i, "label") == label)
    menu.invoke(index)


def _edit(entry, value: str) -> None:
    assert entry.cget("state") == "normal"
    entry.delete(0, "end")
    entry.insert(0, value)
    assert entry.get() == value


@contextmanager
def _observe_stop_checkpoint(checkpoint, observed, ready, clicked, errors):
    """Observe only entry to the real Stop check when local events are available."""
    def synchronize(frame, *, profiling=False):
        if ready.is_set() or frame.f_code is not checkpoint:
            return
        owner = frame.f_locals["self"]
        if owner.accepted is not None and owner.worker is threading.current_thread():
            observed.append(owner.accepted)
            if len(observed) == 2:
                if profiling:
                    sys.setprofile(None)
                ready.set()
                if not clicked.wait(20):
                    errors.append("Stop was never dispatched during the live lap")

    # Avoid profiling all solver calls before the first accepted cell. Claim
    # only a free profiler slot and never change another tool's callbacks.
    monitor = getattr(sys, "monitoring", None)
    if monitor is not None and hasattr(sys, "_getframe"):
        tool = monitor.PROFILER_ID
        event = monitor.events.PY_START

        def started(code, offset):
            if code is checkpoint:
                synchronize(sys._getframe(1))

        try:
            monitor.use_tool_id(tool, "LapSim Stop checkpoint")
        except ValueError:
            pass  # Profiler slot in use. Keep the original thread observer.
        else:
            try:
                monitor.register_callback(tool, event, started)
                monitor.set_local_events(tool, checkpoint, event)
                yield
            finally:
                clicked.set()
                monitor.set_local_events(tool, checkpoint, 0)
                monitor.register_callback(tool, event, None)
                monitor.free_tool_id(tool)
            return

    def profile(frame, event, arg):
        if event == "call" and frame.f_code is checkpoint:
            synchronize(frame, profiling=True)

    previous = threading.getprofile()
    threading.setprofile(profile)
    try:
        yield
    finally:
        clicked.set()
        threading.setprofile(previous)


def _stop_active_lap(root, app, runs, errors, *, review_edits=False):
    from lapsim.ui.app import _LapJob, _LapStopped

    stop = app.stop_lap_button
    assert root.winfo_viewable() and stop.winfo_viewable()
    assert stop.winfo_width() > 1 and stop.winfo_height() > 1
    assert stop.cget("state") == "disabled"
    # The whole lap can finish between two Tk polls. Observe the unmodified
    # worker at its real checkpoint, before it takes the decision lock. Only
    # pace the second accepted cell until Tk dispatches the real Stop button.
    # The solver, controls, snapshots, save gate and result poller stay live.
    observed = []
    ready = threading.Event()
    clicked = threading.Event()
    checkpoint = _LapJob.check_stop.__code__

    def observe():
        if not app.run_in_progress:
            root.quit()
            return
        if ready.is_set() and not clicked.is_set() and app._driver_playback_time_s > 0:
            first, sample = observed
            assert 0 < first.elapsed_time_s < sample.elapsed_time_s
            assert 0 < first.total_distance_m < sample.total_distance_m
            assert first.cell_index == 0 and sample.cell_index == 1
            assert sample is job.accepted and sample.cell_count == 392
            assert worker.is_alive() and job.terminal is None
            assert "accepted cell" in app.driver_run_label.get()
            stop.invoke()
            assert job.stop_requested and stop.cget("state") == "disabled"
            if review_edits:
                # Stop owns the active worker. Close cannot pre-approve a
                # Garage decision while the second cell is still held.
                root.tk.call(root.protocol("WM_DELETE_WINDOW"))
                assert not app._closed and app._lap_job is job and worker.is_alive()
                assert app.profile_switch_dialog is None and app._root_close is None
                assert app.status_text.get() == "Stopping lap. Close again when the worker exits."
            clicked.set()
        root.after(10, observe)

    with _observe_stop_checkpoint(checkpoint, observed, ready, clicked, errors):
        app.run_button.invoke()
        job = app._lap_job
        assert job and job.kind == "single" and app.run_in_progress
        worker = job.worker
        assert stop.cget("state") == "normal"
        root.after(10, observe)
        root.mainloop()
    assert not errors, errors
    assert len(observed) == 2 and 0 < observed[0].elapsed_time_s
    assert not worker.is_alive() and worker.ident is not None
    assert job.stop_requested and not job.saving
    assert job.terminal[:2] == ("single", None) and isinstance(job.terminal[2], _LapStopped)
    boundary = job.accepted
    assert observed[-1] is boundary and boundary.cell_index + 1 < boundary.cell_count
    assert app._lap_job is None and not app.run_in_progress
    assert app._calculation_progress_mode == "stopped"
    assert "Nothing saved" in app.status_text.get()
    assert app.run_button.cget("state") == "normal" and stop.cget("state") == "disabled"
    # Keep pumping Tk past the 500 ms preview callback and several polls.
    root.after(600, root.quit)
    root.mainloop()
    assert not errors and job.accepted is boundary and not worker.is_alive()
    assert app._calculation_progress_mode == "stopped" and "Nothing saved" in app.status_text.get()
    assert app.progress_queue.empty() and app.result_queue.empty()
    assert app._last_result is app.driver_playback is app._displayed_save_receipt is None
    assert not app._displayed_run_records and not app._driver_stream_active
    assert not list(runs.glob("*"))
    receipt = {
        "synchronized_stop": True, "clock_s": [s.elapsed_time_s for s in (*observed, boundary)],
        "cells": [s.cell_index + 1 for s in (*observed, boundary)],
        "total_cells": boundary.cell_count,
        "distance_m": boundary.total_distance_m, "worker_exited": True,
        "post_ack_advance": 0, "files": 0,
    }
    if review_edits:
        return receipt
    # The ordinary Stop probe already discarded the Prius edit when
    # selecting the read-only baseline. It has no pending profile copy.
    assert app._car_baseline is None and app.profile_var.get() == app.profile_id_to_display["repository_baseline"]
    with _setup_close(root, app, "discard"):
        root.tk.call(root.protocol("WM_DELETE_WINDOW"))
    assert app._closed and not app._owned_after_ids and not errors
    print("STOP=" + json.dumps(receipt))


def _rect(widget):
    x, y = widget.winfo_rootx(), widget.winfo_rooty()
    return [x, y, x + widget.winfo_width(), y + widget.winfo_height()]


def _inside(rect, bounds, name):
    x, y, right, bottom = rect
    assert bounds[0] <= x < right <= bounds[2] and bounds[1] <= y < bottom <= bounds[3], (
        name, "clipped", rect, "available", bounds,
    )


def _fitted(widget, name, *, natural=True):
    """Check all four edges, including clipping by a parent or scrolled viewport."""
    assert widget.winfo_viewable(), (name, "unmapped")
    rect = _rect(widget)
    size = [widget.winfo_width(), widget.winfo_height()]
    assert min(size) > 1, (name, "collapsed", rect)
    if natural:
        needed = [widget.winfo_reqwidth(), widget.winfo_reqheight()]
        assert size[0] >= needed[0] and size[1] >= needed[1], (name, size, "requested", needed)
    top = widget.winfo_toplevel()
    parent = widget.master
    while parent is not None:
        _inside(rect, _rect(parent), (name, str(parent)))
        if parent is top:  # A Toplevel's owner does not clip that window.
            break
        parent = parent.master
    return rect


def _windows_bounds(root):
    """Read only this mapped Tk window's outer bounds and its monitor's work area."""
    if sys.platform != "win32":
        raise RuntimeError("Native frame measurement requires Windows")
    import ctypes as ct
    from ctypes import wintypes as wt

    class MonitorInfo(ct.Structure):
        _fields_ = [("size", wt.DWORD), ("display", wt.RECT), ("work", wt.RECT), ("flags", wt.DWORD)]

    api = ct.WinDLL("user32", use_last_error=True)
    api.GetAncestor.argtypes = [wt.HWND, wt.UINT]
    api.GetAncestor.restype = wt.HWND
    api.GetWindowRect.argtypes = [wt.HWND, ct.POINTER(wt.RECT)]
    api.GetWindowRect.restype = wt.BOOL
    api.MonitorFromWindow.argtypes = [wt.HWND, wt.DWORD]
    api.MonitorFromWindow.restype = wt.HANDLE
    api.GetMonitorInfoW.argtypes = [wt.HANDLE, ct.POINTER(MonitorInfo)]
    api.GetMonitorInfoW.restype = wt.BOOL
    hwnd = api.GetAncestor(root.winfo_id(), 2)  # GA_ROOT, the Tk wrapper
    outer = wt.RECT()
    if not hwnd or not api.GetWindowRect(hwnd, ct.byref(outer)):
        raise ct.WinError(ct.get_last_error())
    monitor = api.MonitorFromWindow(hwnd, 0)  # No fallback if outside the display.
    info = MonitorInfo(size=ct.sizeof(MonitorInfo))
    if not monitor or not api.GetMonitorInfoW(monitor, ct.byref(info)):
        raise ct.WinError(ct.get_last_error())
    return ([outer.left, outer.top, outer.right, outer.bottom],
            [info.work.left, info.work.top, info.work.right, info.work.bottom])


def _layout_state(app, evidence, name, *, cell=None, labels=None):
    """Observe mapped geometry without changing window-manager or display settings."""
    root = app.root
    assert root.winfo_viewable()
    client = _rect(root)
    frame, work = (_windows_bounds(root) if sys.platform == "win32"
                   else (None, [0, 0, *evidence["screen"]]))
    _inside(work, [0, 0, *evidence["screen"]], (name, "work area"))
    _inside(frame or client, work, (name, "window"))
    if frame is not None:
        _inside(client, frame, (name, "client"))
    original_work = evidence.setdefault("work", work)
    assert original_work == work
    controls = {
        "run": app.run_button, "saved": app.saved_runs_button, "step": app.step_lap_button,
        "resume": app.resume_lap_button, "stop": app.stop_lap_button,
        "verify": app.verify_lap_button, "compare": app.open_comparison_button,
    }
    _fitted(app.verify_moved_lap_button, (name, "verify moved lap"))
    row: dict = {
        "client": client, "frame": frame, "compact": app.compact_layout,
        "buttons": {key: _fitted(button, (name, key)) for key, button in controls.items()},
        "header": _fitted(app.header, (name, "header"), natural=False),
        "footer": _fitted(app.footer_label, (name, "footer")),
        "status": _fitted(app.status_label, (name, "status")),
        "cell_size": _fitted(app.entry_by_key["solver_step_m"], (name, "cell size"), natural=False),
    }
    assert app.status_label.cget("text") == app.status_text.get()
    for text in ("LapSim", "FORMULA SAE · ENDURANCE LAP", "Four-wheel lab", "Simulator map",
                 "Basic dynamics · bicycle", "Dark mode"):
        widget, = (w for w in app.header.winfo_children() if w.cget("text") == text)
        _fitted(widget, (name, text))
    if cell is None:
        assert app._active_tab == "Analysis"
        _fitted(app.canvas_widget, "Analysis canvas", natural=False)
        app.canvas.draw()
        renderer = app.canvas.get_renderer()
        bounds = [0, 0, float(renderer.width), float(renderer.height)]
        plot = {"bounds": bounds}
        for key, axis in (("course", app.course_ax), ("trace", app.speed_ax)):
            extent = list(map(float, axis.get_tightbbox(renderer).extents))
            _inside(extent, bounds, (name, key, "axes with labels"))
            plot[key] = extent
        row["analysis"] = plot
    else:
        import tkinter as tk

        assert labels is not None
        assert app._active_tab == "Driver view" and f"Paused at cell {cell}/392" in app.status_text.get()
        canvas = app.driver_canvas
        viewport = _fitted(canvas, (name, "driver canvas"), natural=False)
        assert canvas.find_withtag("step_map")
        for obj in canvas.find_withtag("step_map"):
            _inside(canvas.bbox(obj), [0, 0, canvas.winfo_width(), canvas.winfo_height()],
                    (name, canvas.gettags(obj)))
        panel = canvas.coords("step_map_panel")
        playback = [w for w in _descendants(app.driver_controls)
                    if isinstance(w, (tk.Button, tk.Label, tk.Menubutton))]
        assert all(w in playback for w in (app.driver_play_button, app.driver_replay_menu, app.driver_speed_menu))
        for control in playback:
            _fitted(control, (name, "Driver control", control.cget("text")))
        row.update(cell=cell, canvas=viewport, panel=panel,
                   hud={key: _fitted(label, (name, key)) for key, label in labels.items()})
    evidence["states"][name] = row
    return row


def _show_setting(app, observations, key, widget):
    """Use the bound scrollbar to reveal the actual control before editing or selecting it."""
    canvas, bar = app.settings_canvas, app.settings_scrollbar
    app.root.update_idletasks()
    _fitted(bar, "settings scrollbar", natural=False)
    viewport = _fitted(canvas, "settings viewport", natural=False)
    _, start, _, end = canvas.bbox("all")
    shift = widget.winfo_rooty() + widget.winfo_height() / 2 - (viewport[1] + viewport[3]) / 2
    fraction = min(1.0, max(0.0, canvas.yview()[0] + shift / (end - start)))
    bar.tk.call(bar.cget("command"), "moveto", fraction)
    app.root.update_idletasks()
    rect = _fitted(widget, key, natural=widget.winfo_class() != "Entry")
    _inside(rect, viewport, key)
    observations[key] = {"viewport": viewport, "rect": rect, "yview": list(canvas.yview())}


def _locator_frame(canvas, track, trace, number):
    """Project the saved solver grid independently of DriverPlayback and Tk's drawing code."""
    from bisect import bisect_right
    from math import atan2, cos, degrees, dist, sin

    width, height = canvas.winfo_width(), canvas.winfo_height()
    assert canvas.winfo_viewable() and width >= 560 and height >= 124, (width, height)
    compact = height < 180
    left, right = width - 252, width - 12
    top, bottom = (6, height - 6) if compact else (38, min(height - 10, 272))
    panel = [left, top, right, bottom]
    inner_top, inner_bottom = (top + 40, bottom - 50) if compact else (top + 48, bottom - 62)
    geo = track["geometry"]
    s, x, y = geo["distance_m"], geo["x_m"], geo["y_m"]
    assert geo["closed"] and len(s) == len(x) == len(y) == 393 and s[0] == 0
    scale = min((right - left - 44) / (max(x) - min(x)),
                (inner_bottom - inner_top) / (max(y) - min(y)))
    assert scale > 0
    ox = (left + right - (max(x) + min(x)) * scale) / 2
    oy = (inner_top + inner_bottom + (max(y) + min(y)) * scale) / 2
    projected = [(ox + px * scale, oy - py * scale) for px, py in zip(x, y, strict=True)]

    def point(at):
        # The four-metre tangent crosses the closing seam for the first cells.
        at %= s[-1]
        i = bisect_right(s, at) - 1
        ratio = (at - s[i]) / (s[i + 1] - s[i])
        return tuple(axis[i] + ratio * (axis[i + 1] - axis[i]) for axis in (x, y))

    x0, y0 = point(s[number] - 2)
    x1, y1 = point(s[number] + 2)
    angle = atan2(y1 - y0, x1 - x0)

    def item(tag, kind):
        obj, = canvas.find_withtag("step_map_" + tag)
        assert "step_map" in canvas.gettags(obj) and canvas.type(obj) == kind
        assert canvas.itemcget(obj, "state") != "hidden"
        a, b, c, d = canvas.bbox(obj)
        assert 0 <= a < c <= width and 0 <= b < d <= height, (tag, a, b, c, d, width, height)
        return obj

    def shape(tag, kind, expected):
        obj = item(tag, kind)
        assert dist(canvas.coords(obj), expected) < 1e-6, (tag, number)
        return obj

    def text(tag, expected):
        label = item(tag, "text")
        value = canvas.itemcget(label, "text")
        assert value == expected, (tag, number, value, expected)
        return value

    shape("panel", "rectangle", panel)
    shape("path", "line", [v for xy in projected for v in xy])
    sx, sy = projected[0]
    shape("start", "rectangle", (sx - 6, sy - 6, sx + 6, sy + 6))
    cx, cy = projected[number]
    dot = shape("marker", "oval", (cx - 3.5, cy - 3.5, cx + 3.5, cy + 3.5))
    arrow = shape("heading", "line", (cx, cy, cx + 15 * cos(angle), cy - 15 * sin(angle)))
    assert canvas.itemcget(arrow, "arrow") == "last"
    text("title", f"Fixed course · Cell {number}/392")
    text("axes", "+X →    +Y ↑")
    text("key", "Start")
    item("symbol", "rectangle")
    position = text("position", f"X {x[number]:+.1f} m    Y {y[number]:+.1f} m")
    power = trace["channels"]["battery.power_w"]["values"][number - 1]
    speed = trace["channels"]["vehicle.speed_mps"]["values"][number - 1]
    values = text("values", f"{speed * 3.6:.1f} km/h · {power / 1000:+.1f} kW net")
    a, b, c, d = canvas.coords(dot)
    return panel, dict(
        cell=number, station_m=s[number], x_m=x[number], y_m=y[number],
        heading_deg=degrees(angle), battery_power_w=power, speed_mps=speed,
        position=position, values=values, marker=[(a + c) / 2, (b + d) / 2],
        arrow=canvas.coords(arrow),
    )


def _step_laps(root, app, runs, errors, ordinary, record, evidence):
    """Stop a held lap, then start again and resume against an unpaced reference."""
    import tkinter as tk
    from lapsim.ui.app import _LapStopped

    step, resume, stop = app.step_lap_button, app.resume_lap_button, app.stop_lap_button
    trace = record["telemetry"]
    track = record["settings"]["track"]
    assert track["cell_count"] == trace["sample_count"] == 392
    assert not list(runs.iterdir())
    screen = [root.winfo_screenwidth(), root.winfo_screenheight()]
    root.update()

    def visible(widget):
        assert widget.winfo_viewable() and widget.winfo_width() > 1 and widget.winfo_height() > 1

    def bound_label(variable):
        label, = (w for w in _descendants(root) if isinstance(w, tk.Label)
                  and str(w.cget("textvariable")) == str(variable))
        return label

    hud = [bound_label(app.driver_values[key]) for key in ("time", "distance", "speed")]
    heading = bound_label(app.driver_values["heading"])
    battery = bound_label(app.driver_decision_values["battery_power_w"])
    labels = {
        "time": hud[0], "distance": hud[1], "speed": hud[2], "heading": heading, "battery": battery,
        "progress": bound_label(app.calculation_progress_text),
        "run": bound_label(app.driver_run_label), "note": bound_label(app.driver_note_var),
    }
    for key in ("time", "distance", "speed", "heading", "battery"):
        field = labels[key]
        title, = (w for w in field.master.winfo_children() if w is not field)
        assert isinstance(title, tk.Label)
        labels[key + "_title"] = title
    canvas = app.driver_canvas
    frames, layout = {}, {}

    def cleared():
        assert not canvas.find_withtag("step_map")

    def check_map(sample, number):
        assert app._active_tab == "Driver view" and app._displayed_step is sample
        panel, frame = _locator_frame(canvas, track, trace, number)
        assert sample.battery_power_w == frame["battery_power_w"]
        for label, units in ((heading, "MAP HEADING (°)"), (battery, "NET BATTERY (kW)")):
            visible(label)
            title, = (child for child in label.master.winfo_children() if child is not label)
            visible(title)
            assert title.cget("text") == units
        frame.update(heading=heading.cget("text"), hud_kw=battery.cget("text"))
        assert frame["heading"] == f"{frame['heading_deg']:+.1f}"
        assert frame["hud_kw"] == f"{sample.battery_power_w * 0.001:+.2f}"
        # Preserve the world coordinates and readouts if Tk reflows the HUD.
        # Pixel coordinates were checked above against this draw's actual size.
        previous = frames.get(number)
        if previous is not None:
            for key in frame.keys() - {"marker", "arrow"}:
                assert previous[key] == frame[key], (number, key)
        size = [canvas.winfo_width(), canvas.winfo_height()]
        frames[number] = dict(frame, canvas=size, panel=panel)
        left, top, right, bottom = panel
        cx, cy = canvas.winfo_rootx(), canvas.winfo_rooty()
        layout.update(
            screen=screen, window=[root.winfo_width(), root.winfo_height()],
            canvas=size, panel=panel,
            panel_on_screen=(layout.get("panel_on_screen", True)
                             and 0 <= cx + left < cx + right <= screen[0]
                             and 0 <= cy + top < cy + bottom <= screen[1]),
            button_centers_on_screen=layout.get("button_centers_on_screen", True) and all(
                0 <= button.winfo_rootx() + button.winfo_width() / 2 < screen[0]
                and 0 <= button.winfo_rooty() + button.winfo_height() / 2 < screen[1]
                for button in (step, resume, stop)
            ),
        )

    def until(ready):
        limit = time.monotonic() + 15

        def poll():
            assert time.monotonic() < limit, app.status_text.get()
            if errors or ready():
                root.quit()
            else:
                root.after(15, poll)

        root.after(0, poll)
        root.mainloop()
        assert not errors and ready(), errors

    def idle():
        cleared()
        for button, name, state in (
            (step, "Step lap", "normal"), (resume, "Resume lap", "disabled"),
            (stop, "Stop lap", "disabled"),
        ):
            visible(button)
            assert button.cget("text") == name and button.cget("state") == state
        assert app._lap_job is None and not app.run_in_progress and app.result_queue.empty()
        assert app.run_button.cget("state") == "normal"

    def read_cell(job, sample, number):
        assert app._lap_job is job and app.run_in_progress and job.worker.is_alive()
        assert job.stepping and job.paused and job.accepted is sample
        assert job.terminal is None and not job.saving and not job.stop_requested
        assert app._displayed_save_receipt is None and not list(runs.iterdir())
        for button, name in ((step, "Next cell"), (resume, "Resume lap"), (stop, "Stop lap")):
            visible(button)
            assert button.cget("text") == name and button.cget("state") == "normal"
        assert app.run_button.cget("state") == "disabled"
        assert f"Paused at cell {number}/392" in app.status_text.get()
        assert f"accepted cell {number}/392" in app.driver_run_label.get()
        assert f"{number}/392 cells" in app.calculation_progress_text.get()
        assert app._calculation_progress_fraction == number / 392
        assert app._driver_live_mode and app._driver_stream_active and app._driver_preview_track is None
        visible(app.driver_canvas)
        assert sample.lap_index == 0 and sample.cell_count == 392 and sample.cell_index == number - 1
        assert app._driver_playback_time_s == sample.elapsed_time_s == trace["sample_time_s"][number-1]
        assert sample.total_distance_m == trace["sample_distance_m"][number-1]
        assert sample.lap_station_m == track["geometry"]["distance_m"][number]
        assert sample.speed_mps == trace["channels"]["vehicle.speed_mps"]["values"][number-1]
        check_map(sample, number)
        for label in hud:
            visible(label)
        values = [str(label.cget("text")) for label in hud]
        assert values == [
            f"{sample.elapsed_time_s:.2f} elapsed",
            f"{sample.lap_station_m:.1f} / {track['length_m']:.1f}",
            f"{sample.speed_mps * 3.6:.1f}",
        ]
        return dict(cell=number, time_s=sample.elapsed_time_s, station_m=sample.lap_station_m,
                    speed_mps=sample.speed_mps, hud=values)

    def resize_held(job, sample, cell):
        # On the smallest supported Windows screen the default already is
        # compact. Grow within the measured frame margins, then shrink back.
        before = _layout_state(app, evidence, "before", cell=5, labels=labels)
        assert before["client"] == evidence["states"]["opening"]["client"]
        opening = (root.winfo_width(), root.winfo_height())
        target = root.minsize()
        if opening == target:
            frame = before["frame"] or before["client"]
            target = tuple(opening[i] + min(8, evidence["work"][i + 2] - frame[i + 2])
                           for i in range(2))
        assert target != opening, ("no supported resize space", before, evidence["work"])
        for name, size in (("resize", target), ("restored", opening)):
            root.geometry(f"{size[0]}x{size[1]}")
            root.update()
            until(lambda size=size: (root.winfo_width(), root.winfo_height()) == size)
            root.update_idletasks()
            assert read_cell(job, sample, 5) == cell
            state = _layout_state(app, evidence, name, cell=5, labels=labels)
            if size == root.minsize():
                assert state["compact"]
                settings = {}
                _show_setting(app, settings, "profile", app.profile_menu)
                _show_setting(app, settings, "course", app.course_menu)
                _show_setting(app, settings, "grip", app.entry_by_key["road_grip_percent"])
                evidence["compact_settings"] = settings
        restored = evidence["states"]["restored"]
        assert restored["client"] == before["client"] and restored["panel"] == before["panel"]
        assert evidence["states"]["resize"]["canvas"] != restored["canvas"]

    next_display_ms = []

    def advance(count, through):
        idle()
        step.invoke()
        job = app._lap_job
        assert job is not None and job.kind == "single" and job.worker is not None
        cells = []
        for number in range(1, through + 1):
            started = time.monotonic()
            if number > 1:
                step.invoke()
            cleared()
            assert step.cget("state") == resume.cget("state") == "disabled"
            until(lambda: job.paused and step.cget("state") == "normal")
            root.update_idletasks()
            sample = job.accepted
            cell = read_cell(job, sample, number)
            if number > 1:
                next_display_ms.append(round(1000 * (time.monotonic() - started), 3))
            if number == 5:
                resize_held(job, sample, cell)
            if number <= count:
                cells.append(cell)
            elif number < through:
                continue  # Only wait for the real Next acknowledgement in transit.
            # Re-read real controls on three independent Tk callbacks. At the
            # last hold also cross the normal 500 ms stalled-preview callback.
            readings = []

            def held():
                readings.append(read_cell(job, sample, number))

            for delay in (10, 55, 650 if number in (count, through) else 125):
                root.after(delay, held)
            until(lambda: len(readings) == 3)
            assert readings == [cell] * 3
            if number == 90:
                _layout_state(app, evidence, "turn", cell=number, labels=labels)
        return job, cells

    cancelled, first = advance(3, 3)
    boundary = cancelled.accepted
    stop.invoke()
    cleared()
    assert step.cget("state") == resume.cget("state") == "disabled"
    assert cancelled.stop_requested and stop.cget("state") == "disabled"
    until(lambda: not app.run_in_progress)
    idle()
    assert not cancelled.worker.is_alive() and cancelled.worker.ident is not None
    assert cancelled.accepted is boundary and not cancelled.saving
    assert cancelled.terminal[:2] == ("single", None) and isinstance(cancelled.terminal[2], _LapStopped)
    assert "Nothing saved" in app.status_text.get() and app._calculation_progress_mode == "stopped"
    assert app._last_result is app.driver_playback is app._displayed_save_receipt is None
    assert not app._displayed_run_records and app.progress_queue.empty() and not list(runs.iterdir())
    _phase("step_stop")

    restarted, second = advance(5, 90)
    assert restarted is not cancelled and restarted.worker is not cancelled.worker
    assert first == second[:3] and cancelled.accepted is boundary
    assert frames[1]["heading_deg"] < 0 < frames[83]["heading_deg"] < frames[90]["heading_deg"]
    _phase("step_holds")
    resume.invoke()
    cleared()
    assert not restarted.stepping and step.cget("state") == resume.cget("state") == "disabled"
    until(lambda: not app.run_in_progress)
    idle()
    assert restarted.worker.ident is not None and not restarted.worker.is_alive()
    assert restarted.terminal[2] is None and restarted.saving and not restarted.stop_requested
    assert restarted.accepted.cell_index == 391 and app._last_result.completed
    assert app.driver_playback is not None and app._calculation_progress_mode == "complete"
    receipt = app._displayed_save_receipt
    assert receipt is not ordinary and receipt is restarted.terminal[1][-1]
    assert receipt.path == ordinary.path and receipt.run_id == ordinary.run_id
    assert receipt.file_sha256 == ordinary.file_sha256 and receipt.byte_count == ordinary.byte_count
    assert app._displayed_run_records == (("Lap result", receipt.run_id),)
    assert list(runs.iterdir()) == [receipt.path]
    result = record["result"]
    assert restarted.accepted.elapsed_time_s == result["accepted_time_s"]
    assert restarted.accepted.speed_mps == result["accepted_speed_mps"]
    assert app._last_result.pack_energy_kwh == result["pack_energy_kwh"]
    assert layout["panel_on_screen"] and layout["button_centers_on_screen"], layout
    assert len(next_display_ms) == 91
    evidence["next_display_ms"] = next_display_ms
    locator = dict(
        **layout, run_id=receipt.run_id, file_sha256=receipt.file_sha256,
        samples=[frames[n] for n in (1, 2, 3, 4, 5, 83, 90)],
        stop_cells=len(first), resume_cell=len(frames), next_clicks=len(first) + len(frames) - 2,
        paused_checks=len(first) + len(frames), cleared=True,
    )
    return receipt, locator, dict(
        stop=first, resume=second, total_cells=392, held_checks=3, stopped_files=0,
        post_ack_advance=0, workers_exited=2, run_id=receipt.run_id,
        file_sha256=receipt.file_sha256, ordinary_sha256=ordinary.file_sha256,
        finish_time_s=result["lap_times_s"][0], finish_speed_mps=result["ending_speed_mps"],
        energy_kwh=result["pack_energy_kwh"],
    )


def _lab_window(window, name):
    """Use real client bounds and, on Windows, the decorated window and work area."""
    assert window.winfo_viewable(), name
    client = _rect(window)
    screen = [0, 0, window.winfo_screenwidth(), window.winfo_screenheight()]
    frame, work = _windows_bounds(window) if sys.platform == "win32" else (None, screen)
    _inside(work, screen, (name, "work area"))
    _inside(frame or client, work, (name, "window"))
    if frame is not None:
        _inside(client, frame, (name, "client"))
    return {"client": client, "frame": frame, "work": work}


def _lab_resize(window, before, select=None):
    """Exercise the supported minimum, or grow within available space if already there."""
    opening = window.winfo_width(), window.winfo_height()
    target = window.minsize()
    if target == opening:
        frame = before["frame"] or before["client"]
        target = tuple(opening[i] + min(8, before["work"][i + 2] - frame[i + 2])
                       for i in range(2))
    assert target != opening, ("no resize space", before)
    for name, size in (("resized", target), ("restored", opening)):
        window.geometry(f"{size[0]}x{size[1]}")
        if select is not None:
            select(name)  # Share this configure cycle with the menu and time-slider redraw.
        deadline = time.monotonic() + 2
        window.update()
        while (window.winfo_width(), window.winfo_height()) != size and time.monotonic() < deadline:
            window.update()
        window.update_idletasks()
        assert (window.winfo_width(), window.winfo_height()) == size, (name, size, _rect(window))
        yield name
    assert _rect(window) == before["client"]


def _lab_sidebar(lab):
    """Reveal every actual editable input with the bound scrollbar, then return to the top."""
    import tkinter as tk

    canvas, bar = lab.settings_canvas, lab.settings_scrollbar
    viewport = _fitted(canvas, "lab settings", natural=False)
    _fitted(bar, "lab scrollbar", natural=False)
    controls = [w for w in _descendants(canvas) if isinstance(w, (tk.Entry, tk.Checkbutton))]
    variables = [*lab.maneuver_vars.values(), *lab.config_vars.values(), *lab.environment_vars.values(),
                 *lab.torque_vars["A"], *lab.torque_vars["B"], lab.equal_total, lab.patch_enabled]
    assert sorted(str(w.cget("textvariable" if isinstance(w, tk.Entry) else "variable"))
                  for w in controls) == sorted(map(str, variables))
    assert canvas.yview()[0] == 0 and canvas.yview()[1] < 1
    _, start, _, end = canvas.bbox("all")
    for control in sorted(controls, key=lambda w: w.winfo_rooty()):
        if _rect(control)[3] > viewport[3]:
            fraction = canvas.yview()[0] + (_rect(control)[1] - viewport[1] - 4) / (end - start)
            bar.tk.call(bar.cget("command"), "moveto", fraction)
            canvas.update_idletasks()
        _fitted(control, ("setting", str(control)))
    bar.tk.call(bar.cget("command"), "moveto", 1)
    canvas.update_idletasks()
    bottom = list(canvas.yview())
    assert bottom[0] > 0 and bottom[1] == 1
    last, = (w for w in controls if isinstance(w, tk.Entry) and
             str(w.cget("textvariable")) == str(lab.config_vars["cornering_stiffness_n_per_rad"]))
    row = {"viewport": viewport, "inputs": len(controls), "bottom": bottom,
           "last": _fitted(last, "cornering stiffness"), "run": _fitted(lab.run_button, "fixed Compare")}
    bar.tk.call(bar.cget("command"), "moveto", 0)
    canvas.update_idletasks()
    assert canvas.yview()[0] == 0
    return row


def _lab_layout(lab, name):
    import tkinter as tk

    row: dict = _lab_window(lab.window, name)
    groups = (lab.header, lab.saved_actions, lab.toolbar, lab.metrics)
    widgets = [w for group in groups for w in _descendants(group)
               if isinstance(w, (tk.Button, tk.Checkbutton, tk.Label, tk.Menubutton))]
    for widget in widgets:
        if widget is not lab.view_notice or lab.view_note.get():
            _fitted(widget, (name, widget.cget("text")))
    assert all(w in widgets for w in (lab.component_study_button, lab.control_study_button,
                                      lab.native_record_button, lab.history_button, lab.scenario_menu))
    row["buttons"] = {key: _rect(getattr(lab, key + "_button"))
                      for key in ("component_study", "control_study", "native_record", "history")}
    row["metrics"] = _fitted(lab.metrics, (name, "metric panel"), natural=False)
    row["scenario"] = _rect(lab.scenario_menu)
    assert lab.status_label.cget("text") == lab.status.get()
    assert lab.time_scale.cget("label") == "Time cursor"
    row.update(compact=lab.compact_layout, run=_fitted(lab.run_button, "Compare"),
               status=_fitted(lab.status_label, "lab status"),
               timeline=_fitted(lab.time_scale, "lab timeline"), index=lab.time_index.get())
    assert lab.canvas is not None
    canvas = lab.canvas.get_tk_widget()
    row["canvas"] = _fitted(canvas, "comparison plots", natural=False)
    if lab.runs is not None:
        car, index = ("B", 1) if name == "resized" else ("A", 0)
        assert row["index"] == index and float(lab.time_scale.cget("to")) == 20
        assert lab.inspected_scenario.get() == car
        run = lab.runs[0 if car == "A" else 1]
        assert lab.metric_values["time"].get() == f"{run.times_s[index]:.3f}"
        assert lab.metric_values["forward"].get() == f"{run.states[index].u_mps:.3f}"
        assert lab.ax_car.get_title(loc="left").startswith(f"Car {car} at {run.times_s[index]:.2f} s")
        row.update(car=car, time_s=run.times_s[index])
        renderer = lab.canvas.get_renderer()
        bounds = [0, 0, float(renderer.width), float(renderer.height)]
        assert abs(bounds[2] - canvas.winfo_width()) < 1 and abs(bounds[3] - canvas.winfo_height()) < 1
        plots = {"bounds": bounds}
        for key, axis in (("path", lab.ax_path), ("yaw", lab.ax_yaw),
                          ("slip", lab.ax_slip), ("car", lab.ax_car)):
            assert axis.get_title(loc="left") and axis.get_xlabel() and axis.get_ylabel(), (name, key)
            plots[key] = list(map(float, axis.get_tightbbox(renderer).extents))
            _inside(plots[key], bounds, (name, key, "plot with labels"))
        # Four wheel markers, their four callouts, the front label and directional arrow.
        assert len(lab.ax_car.lines) == 4 and len(lab.ax_car.texts) == 6
        assert sum("grip×" in t.get_text() for t in lab.ax_car.texts) == 4
        boxes = []
        for artist in (*lab.ax_car.lines, *lab.ax_car.texts):
            box = artist.get_window_extent(renderer)
            _inside(box.extents, bounds, (name, str(artist)))
            assert all(not old.overlaps(box) for old in boxes), (name, "overlap", str(artist), boxes, box)
            boxes.append(box)
        row["distinct_items"] = len(boxes)
        row["plots"] = plots
    return row


def _lab_pair(root, app, errors):
    """Exercise the independent synthetic lab after changing the lap profile."""
    import tkinter as tk
    from lapsim.experiments.dynamics_record import default_dynamics_run_directory

    directory = default_dynamics_run_directory().resolve()
    assert directory.is_relative_to(Path.cwd().resolve()) and not list(directory.glob("*"))
    button, = (w for w in app._walk_widgets(root)
               if isinstance(w, tk.Button) and w.cget("text") == "Four-wheel lab")
    button.invoke()
    root.update()
    lab, = app._dynamics_labs
    assert lab.window.winfo_viewable() and lab.native_record_button.winfo_viewable()
    assert lab.native_record_button.cget("state") == "normal"
    assert lab.native_note.winfo_viewable() and "Chrono unavailable" in lab.native_note.cget("text")
    assert lab._study_host is None and not hasattr(lab, "full_study")
    layout: dict = {"opening": _lab_layout(lab, "opening"), "settings": _lab_sidebar(lab)}

    def change(field, value, owner=lab):
        entry, = (w for w in owner._walk_widgets(owner.window)
                  if isinstance(w, tk.Entry) and str(w.cget("textvariable")) == str(field))
        _edit(entry, value)

    assert float(lab.config_vars["mass_kg"].get()) == 300
    change(lab.maneuver_vars["duration_s"], "0.2")
    change(lab.config_vars["mass_kg"], "320")
    for key, value in (("wind_world_x_mps", "-5"), ("x_min_m", "-1"),
                       ("x_max_m", "1"), ("y_min_m", "-1")):
        change(lab.environment_vars[key], value)
    patch, = (w for w in lab._walk_widgets(lab.window)
              if isinstance(w, tk.Checkbutton) and w.cget("text") == "Enable low-grip rectangle")
    patch.invoke()
    _phase("lab_open")
    lab.run_button.invoke()
    job = lab._comparison
    assert job is not None and job.worker is not None and lab.patch_enabled.get()
    # Edit before Tk can consume the terminal. This must not relabel the save.
    change(lab.config_vars["mass_kg"], "325")
    deadline = time.monotonic() + 25
    while lab._comparison is not None and time.monotonic() < deadline:
        root.update()
        assert not errors, errors
        time.sleep(0.01)
    assert lab._comparison is None and not job.worker.is_alive()
    assert job.result[3] is None and lab.settings is job.settings
    _phase("short_save_ui")
    assert lab.settings.config.mass_kg == 320 and lab.view_notice.winfo_viewable()
    assert "Inputs changed" in lab.view_note.get()
    assert lab.canvas.get_tk_widget().winfo_viewable()
    assert lab.metric_values["airspeed"].get() == "17.000"
    assert lab.metric_values["road"].get() == "ASSUMED"
    labels = [t.get_text() for t in lab.ax_car.texts if "grip×" in t.get_text()]
    for name, grip, text in zip(("FL", "FR", "RL", "RR"), ("1.00", "0.60", "1.00", "0.60"),
                                labels, strict=True):
        assert text.startswith(name) and text.endswith("grip×" + grip)
    saved, = directory.glob("*.json")
    assert saved.stem == job.result[2] and saved.stem[:12] in lab.status.get()
    before = saved.read_bytes()
    layout["run_id"] = saved.stem
    layout["saved"] = _lab_layout(lab, "saved")
    runs, status = lab.runs, lab.status.get()
    metrics = {k: v.get() for k, v in lab.metric_values.items()}
    def select(phase):
        lab.time_scale.set(1 if phase == "resized" else 0)
        _select(lab.scenario_menu, "B" if phase == "resized" else "A")

    for phase in _lab_resize(lab.window, layout["saved"], select):
        assert not errors and lab.runs is runs and lab.settings is job.settings, errors
        assert lab.status.get() == status and "Inputs changed" in lab.view_note.get()
        layout[phase] = _lab_layout(lab, phase)
    assert metrics == {k: v.get() for k, v in lab.metric_values.items()}
    assert labels == [t.get_text() for t in lab.ax_car.texts if "grip×" in t.get_text()]
    assert layout["resized"]["canvas"] != layout["restored"]["canvas"]
    change(lab.config_vars["mass_kg"], "320.0")
    assert not lab.view_note.get()
    change(lab.environment_vars["wind_world_x_mps"], "-")
    assert lab.view_note.get() and lab.settings is job.settings
    assert lab.metric_values["airspeed"].get() == "17.000"
    _choose_lab_close(root, lab, "discard")
    assert lab._closed and not lab._view_traces and not lab.window.winfo_exists()
    _phase("lab_resize_close")

    # One longer comparison with both patch edges inside the saved trajectory.
    # Keep the two short runs and the close-while-pending case independent.
    button.invoke()
    root.update()
    long_lab, = (child for child in app._dynamics_labs if not child._closed)
    assert long_lab.window.winfo_viewable() and not long_lab.patch_enabled.get()
    change(long_lab.config_vars["mass_kg"], "310", long_lab)
    change(long_lab.maneuver_vars["steering_angle_deg"], "0", long_lab)
    change(long_lab.maneuver_vars["duration_s"], "8.0", long_lab)
    for key, value in (("x_min_m", "25"), ("x_max_m", "55"),
                       ("y_min_m", "-20"), ("y_max_m", "20")):
        change(long_lab.environment_vars[key], value, long_lab)
    toggle, = (w for w in long_lab._walk_widgets(long_lab.window)
               if isinstance(w, tk.Checkbutton) and w.cget("text") == "Enable low-grip rectangle")
    toggle.invoke()
    assert long_lab.patch_enabled.get() and long_lab.run_button.cget("state") == "normal"
    with _time_long_save(long_lab):
        _phase("long_open")
        long_lab.run_button.invoke()
        trip = long_lab._comparison
        assert trip is not None and trip.worker is not None and trip.settings.step_count == 800
        assert long_lab.run_button.cget("state") == "disabled"
        deadline = time.monotonic() + 60
        while long_lab._comparison is not None and time.monotonic() < deadline:
            root.update()
            assert not errors, errors
            time.sleep(0.01)
        assert long_lab._comparison is None and not trip.worker.is_alive()
        assert trip.result[3] is None and long_lab.settings is trip.settings
        _phase("long_save_ui")
    assert not long_lab.view_note.get() and long_lab.canvas.get_tk_widget().winfo_viewable()
    journey = directory / (trip.result[2] + ".json")
    assert journey != saved and journey.stem[:12] in long_lab.status.get()
    assert set(directory.iterdir()) == {saved, journey} and saved.read_bytes() == before
    original = journey.read_bytes(), journey.stat().st_mtime_ns
    long_lab.window.tk.call(long_lab.window.protocol("WM_DELETE_WINDOW"))
    assert long_lab._closed and not long_lab._view_traces and not long_lab.window.winfo_exists()

    # Start a new default pair. Close the desktop while it still owns the
    # comparison, without assuming that its OS thread is still computing.
    button.invoke()
    root.update()
    fresh, = (child for child in app._dynamics_labs if not child._closed)
    assert fresh.runs is None and not fresh.view_note.get() and not fresh.patch_enabled.get()
    change(fresh.maneuver_vars["duration_s"], "0.2", fresh)
    _phase("pending_open")
    fresh.run_button.invoke()
    pending = fresh._comparison
    assert pending is not None and pending.worker is not None
    with _setup_close(root, app, "discard", deferred=fresh):
        root.tk.call(root.protocol("WM_DELETE_WINDOW"))
        assert app._root_close == "waiting" and fresh._close_requested
        root.mainloop()
    assert not errors, errors
    assert app._closed and fresh._closed and fresh._comparison is None
    assert not pending.worker.is_alive() and pending.result[3] is None
    assert not fresh._view_traces and not app._dynamics_labs
    _phase("pending_close")
    assert saved.read_bytes() == before
    other = directory / (pending.result[2] + ".json")
    assert (journey.read_bytes(), journey.stat().st_mtime_ns) == original
    assert saved != other and other != journey and set(directory.iterdir()) == {saved, other, journey}
    print("LAB_LAYOUT_PAIR=" + json.dumps(dict(layout, closed=True)))
    print("LAB_SAVES=" + json.dumps({
        str(mass): [path.stem, sha256(path.read_bytes()).hexdigest()]
        for mass, path in ((320, saved), (300, other), (310, journey))
    }))


def _pick_lab_file(root, view, path):
    """Drive the real X11 Tk dialog's text field and Open button on hosted Xvfb."""
    parent = str(view.window)
    box = parent + ".__tk_filedialog"
    field, ok, cancel = (box + ".contents.f2." + n for n in ("ent", "ok", "cancel"))
    chosen = []
    call = root.tk.call

    def pick():
        if not view.choosing:
            return
        if not call("winfo", "exists", field) or not call("winfo", "viewable", field):
            root.after(20, pick)
            return
        try:
            assert str(call("winfo", "toplevel", ok)) == box
            assert call("winfo", "viewable", ok)
            call(field, "delete", 0, "end")
            call(field, "insert", 0, str(path))
            assert call(field, "get") == str(path)
            call(ok, "invoke")
            chosen.append(path.stem)
        except Exception:
            call(cancel, "invoke")
            raise

    root.after(20, pick)
    view.browse_button.invoke()
    assert chosen == [path.stem] and view.entry.get() == path.stem


def _inspect_history(view, path):
    """Check both visible numerical summaries and all plotted state boundaries."""
    from math import degrees, isclose

    raw = path.read_bytes()
    data = json.loads(raw)
    report = view.report.get("1.0", "end-1c")
    assert view.report.winfo_viewable() and view.canvas.winfo_viewable()
    assert view.report.cget("state") == "disabled" and "Previous" not in view.report_title.get()
    assert report.startswith("Four-wheel replay verified\nRun ID: " + path.stem)
    assert sha256(raw).hexdigest() in report and "20 intervals · 21 states per run" in report
    assert "Synthetic model only" in report and "Provenance:" in report
    assert "Step: 0.010000 s · Duration: 0.200000 s" in report
    rates = []
    for side in "AB":
        run = data["runs"][side]
        rates.append(degrees(run["states"][-1]["yaw_rate_rad_s"]))
        assert f"{side} final yaw rate: {rates[-1]:.6f} °/s" in report
        for series in ("path", "yaw"):
            line, = view.canvas.find_withtag(series + "_" + side)
            points = view.canvas.coords(line)
            assert len(points) == 42
            # Undo the chart's affine axes using the first and last points.
            # Interior values must match the true shape of each nonlinear trace.
            xs = [state["x_m"] for state in run["states"]] if series == "path" else run["times_s"]
            ys = [state["y_m" if series == "path" else "yaw_rate_rad_s"] for state in run["states"]]
            for values, pixels in ((xs, points[::2]), (ys, points[1::2])):
                scale = (pixels[-1] - pixels[0]) / (values[-1] - values[0])
                assert scale != 0
                assert all(isclose(p, pixels[0] + (v - values[0]) * scale, abs_tol=1e-6)
                           for p, v in zip(pixels, values, strict=True))
    assert f"B − A: {rates[1] - rates[0]:+.6f} °/s" in report
    return dict(run_id=path.stem, sha256=sha256(raw).hexdigest(),
                report_sha256=sha256(report.encode()).hexdigest(), yaw_deg_s=rates)


def _inspect_wheels(root, view, path):
    """Exercise the installed widgets and read their displayed values independently."""
    data = json.loads(path.read_bytes())
    cursor = view.cursor
    assert cursor is not None and cursor.scale.winfo_viewable()
    assert cursor.tabs.index("current") == 0 and cursor.scale.get() == 0
    cursor.tabs.select(1)
    root.update()
    assert cursor.details.winfo_viewable() and cursor.details.cget("state") == "disabled"
    samples = []

    def inspect(index):
        root.update()
        assert cursor.scale.get() == index
        assert (cursor.previous_button.cget("state") == "disabled") == (index == 0)
        assert (cursor.next_button.cget("state") == "disabled") == (index == 20)
        stamp = data["runs"]["A"]["times_s"][index]
        kind = "final state" if index == 20 else "interval start"
        assert cursor.clock.get() == f"Sample {index} / 20 · {stamp} s · {kind}"
        for side in "AB":
            assert data["runs"][side]["times_s"][index] == stamp
            for plot in ("path", "yaw"):
                tag = f"{plot}_{side}"
                points = view.canvas.coords(tag)
                marker, = view.canvas.find_withtag("cursor_" + tag)
                x0, y0, x1, y1 = view.canvas.coords(marker)
                assert x1 > x0 and y1 > y0
                assert abs((x0 + x1) / 2 - points[index * 2]) < 1e-6
                assert abs((y0 + y1) / 2 - points[index * 2 + 1]) < 1e-6
        text = cursor.details.get("1.0", "end-1c")
        lines = text.splitlines()
        assert lines[0] == "Run ID: " + path.stem
        if index == 20:
            assert "Final state only" in text and "Fx (N)" not in text and "Grip ×" not in text
            for side in "AB":
                state = data["runs"][side]["states"][-1]
                assert f"{side}   X {state['x_m']:.7g} m   Y {state['y_m']:.7g} m" in text
            return
        assert "+x forward, +y left" in lines[1]
        assert lines[2].split() == "Fx (N) Fy (N) Grip × Cap (N) Slip Drive (N·m)".split()
        rows = []
        for line, (side, i) in zip(lines[3:], [(s, i) for s in "AB" for i in range(4)], strict=True):
            prefix, label, *fields = line.split()
            assert prefix == side and label == ("FL", "FR", "RL", "RR")[i]
            wheel = data["runs"][side]["evaluations"][index]["wheels"][i]
            torque = data["inputs"]["controls"][side][index]["drive_torques_nm"][i]
            assert fields == [
                format(wheel["local_force_x_n"], "+.7g"), format(wheel["local_force_y_n"], "+.7g"),
                format(wheel["road_friction_multiplier"], ".7g"), format(wheel["friction_limit_n"], ".7g"),
                format(wheel["slip_ratio"], "+.7g"), format(torque, "+.7g"),
            ]
            rows.append([float(f) for f in fields])
        samples.append(dict(index=index, time_s=stamp, rows=rows))

    inspect(0)
    cursor.next_button.invoke()
    inspect(1)
    cursor.next_button.invoke()
    inspect(2)
    cursor.scale.set(14)
    inspect(14)
    cursor.next_button.invoke()
    inspect(15)
    cursor.scale.set(20)
    inspect(20)
    cursor.previous_button.invoke()
    inspect(19)
    patch = data["inputs"]["environment"]["road"]["patches"]
    for start in (0, 4):
        for i, cutoff in ((1, 2), (3, 15)):
            for sample in samples:
                grip = sample["rows"][start + i][2]
                assert grip == (0.6 if patch and sample["index"] < cutoff else 1.0)
    return samples


def _grip_frame(view, data, index):
    """Check the actual visible tab against the saved car poses and road geometry."""
    from math import cos, degrees, dist, hypot, sin

    cursor = view.cursor
    canvas, details = cursor.grip.canvas, cursor.grip.details
    assert cursor.tabs.index("current") == 2 and cursor.tabs.tab(2, "text") == "Grip map"
    assert canvas.winfo_viewable() and details.winfo_viewable()
    assert details.cget("state") == "disabled" and cursor.scale.get() == index
    stamp = data["runs"]["A"]["times_s"][index]
    kind = "final state" if index == 20 else "interval start"
    assert cursor.clock.get() == f"Sample {index} / 20 · {stamp} s · {kind}"
    text = details.get("1.0", "end-1c")
    assert text.startswith(f"Run ID: {data['run_id']}\nSample {index} · {stamp} s · {kind}")
    road = data["inputs"]["environment"]["road"]
    assert road["valid_domain"] is None
    patch = road["patches"][0] if road["patches"] and index != 20 else None
    if index == 20:
        assert "Final state only. No grip or forces at this boundary." in text
        assert "Grip ×" not in text and "multiplier:" not in text and "On patch" not in text
    elif patch:
        assert "Shaded area · 0.6× grip   Base road · 1×" in text.splitlines()
        assert "Patch X [-1, 1] m" in text and "Patch Y [-1, 0] m" in text
        assert "Base multiplier: 1" in text and "Patch multiplier: 0.6" in text
    else:
        assert "No grip patch." in text

    def visible(tag, item_type):
        item, = canvas.find_withtag(tag)
        assert canvas.type(item) == item_type and canvas.itemcget(item, "state") != "hidden"
        return item

    def check_coords(tag, expected):
        assert dist(canvas.coords(tag), expected) < 1e-6, (tag, index)

    # Independently recover the scale from the rigid axle geometry. The two
    # panels are world-aligned (positive Y up), each centered on its own CG.
    car = data["inputs"]["vehicle_config"]
    offsets = [
        (sign * car[f"cg_to_{axle}_axle_m"], direction * car[f"{axle}_track_m"] / 2)
        for axle, sign in (("front", 1), ("rear", -1)) for direction in (1, -1)
    ]
    scale = 43 / max(hypot(*point) for point in offsets)
    snapshot = dict(index=index, time_s=stamp)
    wheels = ("FL", "FR", "RL", "RR")
    affected = []
    for side, cx in (("A", 95), ("B", 289)):
        run = data["runs"][side]
        assert run["times_s"][index] == stamp
        # Moving the scale on this tab must also move both summary plots.
        for series in ("path", "yaw"):
            tag = f"{series}_{side}"
            points = view.canvas.coords(tag)
            x0, y0, x1, y1 = view.canvas.coords("cursor_" + tag)
            assert dist(((x0 + x1) / 2, (y0 + y1) / 2), points[2*index:2*index+2]) < 1e-6
        state = run["states"][index]
        x, y, yaw = state["x_m"], state["y_m"], state["heading_rad"]
        c, s = cos(yaw), sin(yaw)
        arrow = visible("heading_" + side, "line")
        assert canvas.itemcget(arrow, "arrow") == "last"
        check_coords(arrow, (cx, 87, cx + 22*c, 87 - 22*s))
        title = visible("title_" + side, "text")
        assert canvas.itemcget(title, "text") == f"{side} · heading {degrees(yaw):+.2f}°"

        # The shaded area is clipped. Never draw a fake boundary along the
        # viewport when the physical edge has moved out of this car's panel.
        tag = "patch_" + side
        edges = {}
        if patch:
            left, right = (cx + (patch[f"x_{end}_m"] - x)*scale for end in ("min", "max"))
            top, bottom = (87 - (patch[f"y_{end}_m"] - y)*scale for end in ("max", "min"))
            x0, x1 = max(left, cx - 94), min(right, cx + 94)
            y0, y1 = max(top, 22), min(bottom, 152)
            assert x0 < x1 and y0 < y1
            area = visible(tag, "rectangle")
            assert canvas.itemcget(area, "fill") and not canvas.itemcget(area, "outline")
            check_coords(area, (x0, y0, x1, y1))
            for end, xx in (("xmin", left), ("xmax", right)):
                if x0 <= xx <= x1:
                    edges[end] = (xx, y0, xx, y1)
            for end, yy in (("ymin", bottom), ("ymax", top)):
                if y0 <= yy <= y1:
                    edges[end] = (x0, yy, x1, yy)
        else:
            assert not canvas.find_withtag(tag)
        for end in ("xmin", "xmax", "ymin", "ymax"):
            edge = tag + "_" + end
            if end in edges:
                segment = canvas.coords(visible(edge, "line"))
                target = edges[end]
                assert min(dist(segment, target), dist(segment, target[2:] + target[:2])) < 1e-6
            else:
                assert not canvas.find_withtag(edge)

        contacts, centers, labels = [], [], []
        for i, wheel in enumerate(wheels):
            dx, dy = offsets[i]
            wx, wy = x + c*dx - s*dy, y + s*dx + c*dy
            on_patch = bool(patch and patch["x_min_m"] <= wx <= patch["x_max_m"]
                            and patch["y_min_m"] <= wy <= patch["y_max_m"])
            code = "state" if index == 20 else "patch" if on_patch else "base"
            row = [side, wheel, f"{wx:+.7g}", f"{wy:+.7g}", code]
            if index != 20:
                saved = run["evaluations"][index]["wheels"][i]
                assert dist((wx, wy), (saved["world_contact_x_m"], saved["world_contact_y_m"])) < 1e-10
                assert saved["road_valid"] is True
                if on_patch:
                    assert patch is not None
                    assert saved["road_material_id"] == patch["material_id"]
                    grip = patch["friction_multiplier"]
                else:
                    assert saved["road_material_id"] == road["base_material_id"]
                    grip = road["base_friction_multiplier"]
                assert saved["road_friction_multiplier"] == grip
                row.append(f"{grip:.7g}")
            line, = (parts for parts in map(str.split, text.splitlines()) if parts[:2] == [side, wheel])
            assert line == row
            suffix = side + "_" + wheel
            marker = visible("grip_" + suffix, "rectangle" if on_patch else "oval")
            assert set(canvas.gettags(marker)) & {"base", "patch", "outside", "state"} == {code}
            assert bool(canvas.itemcget(marker, "fill")) == (index != 20)
            x0, y0, x1, y1 = canvas.coords(marker)
            assert cx - 94 <= x0 < x1 <= cx + 94 and 22 <= y0 < y1 <= 152
            center = ((x0 + x1) / 2, (y0 + y1) / 2)
            assert dist(center, (cx + (wx - x)*scale, 87 - (wy - y)*scale)) < 1e-6
            label = visible("label_" + suffix, "text")
            assert canvas.itemcget(label, "text") == wheel
            left, top, right, bottom = canvas.bbox(label)
            assert cx - 94 <= left < right <= cx + 94 and 22 <= top < bottom <= 152
            labels.append(((left + right) / 2, (top + bottom) / 2))
            centers.append(center)
            contacts.append([wx, wy, code])
        for j, label in enumerate(labels):
            assert all(dist(label, centers[j]) < dist(label, p) for k, p in enumerate(centers) if k != j)
        snapshot[side] = dict(pose=[x, y, yaw], contacts=contacts)
        affected.append(", ".join(wheels[i] for i, p in enumerate(contacts) if p[2] == "patch"))
    if patch:
        summary = (f"On patch   A {affected[0] or 'none'}   B {affected[1] or 'none'}"
                   if any(affected) else "All wheels clear of patch.")
        assert summary in text.splitlines()
    return snapshot


def _inspect_grip_map(root, view, data):
    cursor = view.cursor
    cursor.tabs.select(2)
    root.update()
    samples = []
    for index in (0, 1, 2, 14, 15, 20, 19):
        if index in (1, 2, 15):
            cursor.next_button.invoke()
        elif index == 19:
            cursor.previous_button.invoke()
        else:
            cursor.scale.set(index)
        root.update()
        samples.append(_grip_frame(view, data, index))
    return samples


def _grip_changes(data):
    """Scan adjacent saved intervals directly, independent of the UI's index."""
    runs = data["runs"]
    assert data["wheel_order"] == ["front_left", "front_right", "rear_left", "rear_right"]
    assert runs["A"]["times_s"] == runs["B"]["times_s"]
    groups = {}
    for i in range(1, len(runs["A"]["times_s"]) - 1):
        changes = []
        for side in ("A", "B"):
            rows = runs[side]["evaluations"]
            for wheel, old, new in zip(("FL", "FR", "RL", "RR"),
                                       rows[i-1]["wheels"], rows[i]["wheels"], strict=True):
                before, after = old["road_friction_multiplier"], new["road_friction_multiplier"]
                if before != after:
                    changes.append([side, wheel, "up" if after > before else "down", before, after])
        if changes:
            groups[i] = changes
    return groups


def _jump_sample(view, data, groups, index):
    """One step lands on a whole group, with chronological changes in either direction."""
    cursor = view.cursor
    assert cursor.tabs.index("current") == 2 and cursor.scale.get() == index
    assert cursor.grip.canvas.winfo_viewable() and cursor.grip.details.winfo_viewable()
    assert cursor.change_label.winfo_viewable()
    assert cursor.change_label.cget("text") == cursor.change_note.get()
    for button, name, enabled in (
        (cursor.previous_change_button, "Previous change", any(i < index for i in groups)),
        (cursor.next_change_button, "Next change", any(i > index for i in groups)),
    ):
        assert button.winfo_viewable() and button.cget("text") == name
        assert button.cget("state") == ("normal" if enabled else "disabled")
    clock = data["runs"]["A"]["times_s"]
    final = index == len(clock) - 1
    kind = "final state" if final else "interval start"
    assert cursor.clock.get() == f"Sample {index} / {len(clock)-1} · {clock[index]} s · {kind}"
    lines = cursor.grip.details.get("1.0", "end-1c").splitlines()
    assert lines[:2] == ["Run ID: " + data["run_id"], f"Sample {index} · {clock[index]} s · {kind}"]
    assert [line for line in lines if line.startswith("• ")] == [
        f"• {side} {wheel} · {sign} · {old:g}× → {new:g}×"
        for side, wheel, sign, old, new in groups.get(index, ())
    ]
    if final:
        assert cursor.change_note.get() == "Final state · no grip sample."
        assert "Final state only. No grip or forces at this boundary." in lines
    elif not groups:
        assert cursor.change_note.get() == "No grip changes recorded." and cursor.change_note.get() in lines
    elif index in groups:
        changes = groups[index]
        _, _, sign, before, after = changes[0]
        assert all(change[2:] == [sign, before, after] for change in changes)
        label = (", ".join(f"{c[0]} {c[1]}" for c in changes) + " ·"
                 if len(changes) <= 2 else f"{len(changes)} wheels")
        assert cursor.change_note.get() == f"Grip map · {label} {sign} · {before:g}× → {after:g}×"
    else:
        assert cursor.change_note.get() == f"Grip map · {len(groups)} samples with changes"
    # Both marker plots, the road readout, and the forces table share the clock.
    forces = cursor.details.get("1.0", "end-1c").splitlines()
    assert forces[0] == "Run ID: " + data["run_id"]
    for side, run in data["runs"].items():
        for tag in ("path_" + side, "yaw_" + side):
            x0, y0, x1, y1 = view.canvas.coords("cursor_" + tag)
            x, y = view.canvas.coords(tag)[2*index:2*index+2]
            assert abs((x0 + x1)/2 - x) < 1e-6 and abs((y0 + y1)/2 - y) < 1e-6
        for n, label in enumerate(("FL", "FR", "RL", "RR")):
            marker, = cursor.grip.canvas.find_withtag(f"grip_{side}_{label}")
            tags = cursor.grip.canvas.gettags(marker)
            if final:
                assert "state" in tags and "Final state only" in forces[1]
                continue
            wheel = run["evaluations"][index]["wheels"][n]
            grip = wheel["road_friction_multiplier"]
            zone = "patch" if grip == 0.6 else "base"
            assert zone in tags
            row, = (r for r in map(str.split, lines) if r[:2] == [side, label])
            assert row[4:] == [zone, f"{grip:.7g}"]
            row, = (r for r in map(str.split, forces) if r[:2] == [side, label])
            assert row[2:5] == [f"{wheel['local_force_x_n']:+.7g}",
                                f"{wheel['local_force_y_n']:+.7g}", f"{grip:.7g}"]


def _navigation(root, view, path, verify):
    """Visit every real change both ways, without stepping through hundreds of samples."""
    raw = path.read_bytes()
    data = json.loads(raw)
    digest = sha256(raw).hexdigest()
    report = view.report.get("1.0", "end-1c")
    assert view.report.winfo_viewable() and view.report.cget("state") == "disabled"
    assert report.startswith(f"Four-wheel replay verified\nRun ID: {path.stem}\nFile SHA-256: {digest}\n")
    assert "800 intervals · 801 states per run" in report and "Previous" not in view.report_title.get()
    assert "Grip patch: 0.6× · X [25, 55] m · Y [-20, 20] m" in report
    groups = _grip_changes(data)
    indices = list(groups)
    assert indices == [166, 175, 319, 320, 326, 327, 328]
    assert [len(group) for group in groups.values()] == [4, 4, 2, 2, 2, 1, 1]
    cursor = view.cursor
    assert cursor.tabs.index("current") == 0 and cursor.scale.get() == 0
    cursor.tabs.select(2)
    root.update()
    _jump_sample(view, data, groups, 0)

    def check(index):
        root.update()
        assert view.cursor is cursor and view.report.get("1.0", "end-1c") == report
        _jump_sample(view, data, groups, index)
        return cursor.scale.get()

    def jump(button, expected):
        button.invoke()
        return check(expected)

    next_change, previous = cursor.next_change_button, cursor.previous_change_button
    forward = [jump(next_change, i) for i in indices]
    jump(next_change, indices[-1])  # no wrap at the last change, before the terminal
    cursor.scale.set(800)
    check(800)
    jump(next_change, 800)
    reverse = [jump(previous, i) for i in reversed(indices)]
    jump(previous, indices[0])

    # A missing file must leave this selected map interactive at its current sample.
    cursor.scale.set(247)
    check(247)
    missing = sha256(b"absent grip-navigation record").hexdigest()
    assert not (path.parent / (missing + ".json")).exists()
    _edit(view.entry, missing)
    verify()
    assert "missing or damaged" in view.status.get() and "Previous" in view.report_title.get()
    check(247)
    left = jump(previous, 175)
    cursor.scale.set(247)
    check(247)
    right = jump(next_change, 319)
    assert view.entry.get() == missing and "Previous" in view.report_title.get()
    return dict(
        run_id=path.stem, sha256=digest, report_sha256=sha256(report.encode()).hexdigest(),
        states_per_car=801, forward=forward, reverse=reverse, terminal_previous=reverse[0],
        groups=[dict(index=i, time_s=data["runs"]["A"]["times_s"][i], changes=group)
                for i, group in groups.items()],
        arbitrary=[left, 247, right], no_wrap=True, refusal_preserved=True,
    )


def _history_layout(view, name, run_id=None):
    """Measure the active saved page, including tab and cursor controls, in its own Toplevel."""
    row: dict = _lab_window(view.window, name)
    _fitted(view.draft_button, (name, "New comparison"))
    buttons = ("latest", "recent", "browse", "verify", "copy")
    row["buttons"] = {key: _fitted(getattr(view, key + "_button"), (name, key)) for key in buttons}
    row["entry"] = _fitted(view.entry, (name, "ID"))
    assert tuple(view.entry.xview()) == (0, 1), (name, "ID scrolled", view.entry.xview())
    for key in ("status", "title", "legend"):
        row[key] = _fitted(getattr(view, key + "_label"), (name, key))
    assert view.status_label.cget("text") == view.status.get()
    assert view.title_label.cget("text") == view.report_title.get()
    canvas = view.canvas
    row["plot"] = _fitted(canvas, (name, "saved plots"))
    bounds = [0, 0, canvas.winfo_width(), canvas.winfo_height()]
    for item in canvas.find_all():
        if canvas.type(item) == "text":
            _inside(canvas.bbox(item), bounds, (name, canvas.itemcget(item, "text")))
    cursor = view.cursor
    if run_id is None:
        assert cursor is None
        return row
    assert cursor is not None and run_id[:12] in view.report_title.get()
    assert view.report.get("2.0", "2.end") == "Run ID: " + run_id
    row.update(run_id=run_id, index=cursor.scale.get(),
               timeline=_fitted(cursor.scale, (name, "timeline")),
               clock=_fitted(cursor.clock_label, (name, "clock")),
               changes=_fitted(cursor.change_label, (name, "changes")),
               tabs=_fitted(cursor.tabs, (name, "tabs"), natural=False))
    for key in ("previous_change", "previous", "next", "next_change"):
        row["buttons"][key] = _fitted(getattr(cursor, key + "_button"), (name, key))
    assert cursor.clock_label.cget("text") == cursor.clock.get()
    assert cursor.change_label.cget("text") == cursor.change_note.get()
    assert [cursor.tabs.tab(i, "text") for i in range(3)] == ["Summary", "Wheel forces", "Grip map"]
    page = cursor.tabs.index("current")
    row["tab"] = page
    content = (view.report, cursor.details, cursor.grip.details)[page]
    row["text"] = _fitted(content, (name, "readout"), natural=False)
    assert content.winfo_height() >= 40, (name, "short readout", row["text"])
    if page == 2:
        row["map"] = _fitted(cursor.grip.canvas, (name, "grip map"))
    return row


def _draft_hash(value):
    body = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return sha256(body.encode()).hexdigest()


def _draft_job(root, owner, button, errors):
    """Wait for both the result and the actual worker exit on the ordinary Tk poll chain."""
    assert owner._comparison is None and button.cget("state") == "normal"
    _fitted(button, "draft " + button.cget("text"))
    button.invoke()
    job = owner._comparison
    assert job is not None and job.worker is not None and button.cget("state") == "disabled"
    until = time.monotonic() + 20
    while owner._comparison is not None and not errors and time.monotonic() < until:
        root.update()
        time.sleep(0.01)
    root.update()
    assert not errors and owner._comparison is None and not job.worker.is_alive(), errors
    assert button.cget("state") == "normal"
    return job


def _save_draft(root, draft, errors, source, snapshot, before):
    """Reproduce the verified comparison, then edit only mass in this second lab."""
    import re
    import tkinter as tk
    from dataclasses import asdict, replace

    data = json.loads(before[source.stem][0])
    inputs = data["inputs"]
    initial = draft._read_settings()
    assert draft.source_run_id == source.stem and draft.settings is draft.runs is None
    assert _draft_hash(asdict(initial.config)) == _draft_hash(inputs["vehicle_config"])
    assert _draft_hash(asdict(initial.environment)) == _draft_hash(inputs["environment"])
    assert initial.equal_total_required is inputs["equal_total_required"]
    assert initial.initial_speed_mps == inputs["initial_state"]["u_mps"]
    assert initial.output_step_s == inputs["output_step_s"] and initial.step_count == 20
    for side in "AB":
        commands = [asdict(initial.controls(side))] * initial.step_count
        assert _draft_hash(commands) == _draft_hash(inputs["controls"][side])
    assert _lab_sidebar(draft)["inputs"] == 35
    records = []
    workers = []
    baseline = before
    for mass in (320, 321):
        if mass == 321:
            field, = (w for w in _descendants(draft.settings_canvas) if isinstance(w, tk.Entry)
                      and str(w.cget("textvariable")) == str(draft.config_vars["mass_kg"]))
            bar = draft.settings_scrollbar
            bar.tk.call(bar.cget("command"), "moveto", 1)
            root.update_idletasks()
            _fitted(field, "editable draft mass")
            _edit(field, "321")
            assert "Inputs changed" in draft.view_note.get()
        settings = draft._read_settings()
        assert settings == replace(initial, config=replace(initial.config, mass_kg=float(mass)))
        assert snapshot() == baseline
        job = _draft_job(root, draft, draft.run_button, errors)
        workers.append(job.worker)
        assert job.result[3] is None and draft.settings is job.settings and job.settings == settings
        assert draft.runs is not None and not draft.view_note.get()
        rid = job.result[2]
        assert re.fullmatch("[0-9a-f]{64}", rid) and rid not in baseline and rid[:12] in draft.status.get()
        output = source.with_name(rid + ".json")
        assert output.is_file() and not output.is_symlink()
        raw = output.read_bytes()
        baseline = baseline | {rid: (raw, output.stat().st_mtime_ns)}
        assert snapshot() == baseline
        result = json.loads(raw)
        assert result.pop("run_id") == rid == _draft_hash(result)
        origin = result["derived_from"]
        assert set(origin) == {"run_id", "comparison_id"} and origin["run_id"] == source.stem
        assert re.fullmatch("[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}", origin["comparison_id"])
        expected = inputs | {"vehicle_config": inputs["vehicle_config"] | {"mass_kg": float(mass)}}
        assert _draft_hash(result["inputs"]) == _draft_hash(expected)
        assert result["validity"] == data["validity"]
        for side in "AB":
            run, prior = result["runs"][side], data["runs"][side]
            assert len(run["states"]) == 21 and len(run["evaluations"]) == 20
            assert run["times_s"] == prior["times_s"] == [i * 0.01 for i in range(21)]
            if mass == 320:
                assert _draft_hash(run) == _draft_hash(prior)
            else:
                assert run["states"][-1] != prior["states"][-1]
        records.append({
            "run_id": rid, "sha256": sha256(raw).hexdigest(), "comparison_id": origin["comparison_id"],
            "mass_kg": mass, "inputs_sha256": _draft_hash(result["inputs"]),
            "runs_sha256": _draft_hash(result["runs"]), "states_per_car": 21, "intervals_per_car": 20,
        })
    assert len(set(workers)) == 2 and records[0]["comparison_id"] != records[1]["comparison_id"]
    draft.window.tk.call(draft.window.protocol("WM_DELETE_WINDOW"))
    assert draft._closed and not draft.window.winfo_exists() and snapshot() == baseline
    return records


def _cancel_history(root, lab, view, errors, run_id, side):
    """Cancel on a rendered interior step and require acknowledgement on that same run and side."""
    import re

    from lapsim.ui.dynamics_lab import _HistoryJob

    controls = (view.entry, view.verify_button, view.latest_button, view.recent_button,
                view.browse_button, view.copy_button, lab.run_button)
    assert lab._comparison is None and view.entry.get() == run_id
    assert all(widget.cget("state") == "normal" for widget in controls)
    assert view.draft_button.cget("state") == "disabled"
    _fitted(view.verify_button, (side, "Verify"))
    until = time.monotonic() + 40

    def next_event():
        # Keep the same absolute timeout even if the application's poller stalls.
        wake = root.after(max(0, int(1000 * (until - time.monotonic()))), lambda: None)
        try:
            root.tk.dooneevent(0)
        finally:
            root.after_cancel(wake)

    # Step 201 is integrated, but its callback has not yet published it or
    # taken the lock. Let Tk display 200 and issue the real Cancel first.
    with _hold_checkpoint(lab, _HistoryJob._checkpoint.__code__, (side, 201, 800)) as reached:
        view.verify_button.invoke()
        job = lab._comparison
        assert job is not None and job.run_id == run_id and job.worker is not None
        assert all(widget.cget("state") == "disabled" for widget in controls)
        while lab._comparison is job and not errors and time.monotonic() < until:
            root.update()
            text = view.status_label.cget("text")
            match = re.fullmatch(rf"Verifying {side} · ([1-9][0-9]*)/800 steps", text)
            if reached.is_set() and match and int(match[1]) == 200:
                observed = int(match[1])
                break
            next_event()
        else:
            raise AssertionError((side, "no interior progress rendered", view.status.get(), job.progress, errors))

        assert not errors and lab._comparison is job and view.status.get() == text
        assert view.cancel_button.cget("text") == "Cancel" and view.cancel_button.cget("state") == "normal"
        client = _lab_window(view.window, (side, "verification"))["client"]
        button = _fitted(view.cancel_button, (side, "Cancel"))
        status = _fitted(view.status_label, (side, "progress"))
        assert button[2] <= status[0], (button, status)
        assert job.worker.is_alive() and not job.cancel_requested
        progress = job.progress
        assert progress is not None and progress[0] == side and progress[2] == 800, (text, progress)
        assert observed <= progress[1] < 800
        assert progress[1] == observed == 200
        view.cancel_button.invoke()
        assert job.cancel_requested and view.cancel_button.cget("state") == "disabled"
        assert view.status_label.cget("text") == view.status.get() == "Cancelling verification…"
        assert all(widget.cget("state") == "disabled" for widget in controls)
    while lab._comparison is job and not errors and time.monotonic() < until:
        next_event()
    root.update()
    assert not errors and lab._comparison is None and not job.worker.is_alive(), errors
    assert job.cancelled and job.result is job.error is job.start_error is None
    stopped = job.progress
    assert stopped is not None and stopped[0] == side and stopped[2] == 800, (text, stopped)
    assert progress[1] <= stopped[1] < 800, (progress, stopped)
    assert stopped[1] == 201
    assert view.status.get() == view.status_label.cget("text") == "Verification cancelled."
    assert view.cancel_button.cget("state") == "disabled" and not view.cancel_button.winfo_ismapped()
    assert all(widget.cget("state") == "normal" for widget in controls)
    assert view.entry.get() == run_id and view.draft_button.cget("state") == "disabled"
    return job.worker, {
        "side": side, "observed": observed, "before_click": progress[1], "stopped": stopped[1],
        "synchronized": True, "checkpoint_entry": 201,
        "total": stopped[2], "client": client, "cancel_button": button, "status_rect": status,
        "worker_exited": True, "acknowledged": job.cancelled,
    }


def _lab_history(root, app, errors, journey_id, journey_sha):
    """Reopen the actual records in the new desktop without touching current settings."""
    import tkinter as tk
    from lapsim.experiments.dynamics_record import default_dynamics_run_directory

    directory = default_dynamics_run_directory().resolve(strict=True)
    assert directory.is_relative_to(Path.cwd().resolve())
    files = list(directory.iterdir())
    assert len(files) == 3 and all(p.is_file() and not p.is_symlink() for p in files)
    by_mass = {json.loads(p.read_bytes())["inputs"]["vehicle_config"]["mass_kg"]: p for p in files}
    a, b, journey = by_mass[320], by_mass[300], by_mass[310]
    assert journey.stem == journey_id and sha256(journey.read_bytes()).hexdigest() == journey_sha
    button, = (w for w in app._walk_widgets(root)
               if isinstance(w, tk.Button) and w.cget("text") == "Four-wheel lab")
    button.invoke()
    root.update()
    lab, = app._dynamics_labs
    entry, = (w for w in lab._walk_widgets(lab.window) if isinstance(w, tk.Entry)
              and str(w.cget("textvariable")) == str(lab.config_vars["mass_kg"]))
    _edit(entry, "325")
    original = lab._read_settings()
    prior_status = lab.status.get()
    assert lab.history_button.winfo_viewable()
    lab.history_button.invoke()
    root.update()
    view = lab._history
    assert view is not None and view.window.winfo_viewable() and view.verify_button.winfo_viewable()
    layout: dict = {"run_id": a.stem, "opening": _history_layout(view, "history opening")}
    assert view.draft_button.cget("text") == "New comparison"
    assert view.draft_button.cget("state") == "disabled"
    view.latest_button.invoke()
    assert view.entry.get() == max((p.stat().st_mtime_ns, p.stem) for p in files)[1]
    assert lab._comparison is None

    # No clipboard access in regular pytest or on a local desktop.
    hosted = (
        bool(sys.flags.isolated)
        and os.environ.get("GITHUB_ACTIONS") == "true"
        and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
    )
    hosted_x11 = (
        hosted and sys.platform == "linux"
        and root.tk.call("tk", "windowingsystem") == "x11"
        and Path(os.environ.get("XAUTHORITY", "")).parent.name.startswith("xvfb-run.")
    )
    kit = Path.cwd().parent / "recipient/LapSim"
    hosted_windows = (
        hosted and sys.platform == "win32"
        and os.environ.get("RUNNER_OS") == "Windows"
        and os.environ.get("GITHUB_JOB") == "installed"
        and os.environ.get("GITHUB_RUN_ID", "").isdigit()
        and os.environ.get("GITHUB_REPOSITORY", "").casefold() == "lucaskazaki/lapsim"
        and root.tk.call("tk", "windowingsystem") == "win32"
        and Path.cwd().parent.name.startswith("lapsim package λ ")
        and Path(sys.prefix).resolve() == kit / ".venv"
        and Path(__file__).resolve() == kit / "tests/test_desktop_switch_flow.py"
    )

    def windows_copy():
        if sys.platform != "win32" or not hosted_windows:
            raise RuntimeError("The Windows clipboard check requires an isolated installed job")
        # Only the disposable hosted Windows VM qualifies. An emptiness check
        # alone cannot make a shared clipboard safe across Tk's own open/close.
        import ctypes as ct
        from ctypes import wintypes as wt

        assert view.entry.get() == a.stem and view.copy_button.winfo_viewable()
        user = ct.WinDLL("user32", use_last_error=True)
        user.GetClipboardOwner.restype = wt.HWND
        user.GetClipboardSequenceNumber.restype = wt.DWORD
        user.GetWindowThreadProcessId.argtypes = (wt.HWND, ct.POINTER(wt.DWORD))
        if not user.OpenClipboard(None):
            return "skipped-unavailable"
        try:
            # Check metadata only. Never fetch, store or restore prior data.
            ct.set_last_error(0)
            if user.CountClipboardFormats() or ct.get_last_error() or user.GetClipboardOwner():
                return "skipped-not-empty"
            before = user.GetClipboardSequenceNumber()
        finally:
            if not user.CloseClipboard():
                raise RuntimeError("Could not release clipboard after empty check")
        if not before or user.GetClipboardSequenceNumber() != before:
            return "skipped-unstable"
        view.copy_button.invoke()
        assert view.status.get() == "Copied the run ID from the entry."
        root.update_idletasks()
        owner = user.GetClipboardOwner()
        pid = wt.DWORD()
        if (not owner or not user.GetWindowThreadProcessId(owner, ct.byref(pid))
                or pid.value != os.getpid() or user.GetClipboardOwner() != owner):
            return "skipped-owner-unconfirmed"
        matched = root.clipboard_get() == a.stem
        after = user.GetClipboardSequenceNumber()
        if not after or after == before or user.GetClipboardOwner() != owner:
            return "skipped-owner-unconfirmed"
        if not matched:
            raise AssertionError("Hosted Copy ID round trip failed")
        return "windows-tk"

    clipboard = "skipped-environment"
    if hosted_x11:
        _pick_lab_file(root, view, a)
        view.copy_button.invoke()
        assert view.status.get().startswith("Copied")
        assert root.clipboard_get() == a.stem
        clipboard = "x11-tk"
    else:
        # The native Windows file picker has no Tk field or Open widget.
        _edit(view.entry, a.stem)
        if hosted_windows:
            clipboard = windows_copy()

    # Open the actual in-app file list. Selecting a name must never submit
    # a run or evict the displayed result before explicit verification.
    def choose_recent(rid, action="use"):
        old = view.entry.get()
        page = view.cursor
        title = view.report_title.get()
        old_report = view.report.get("1.0", "end-1c")
        assert view.recent_button.winfo_viewable() and view.recent_button.cget("state") == "normal"
        view.recent_button.invoke()
        root.update()
        picker = view.picker
        assert picker is not None and picker.window.winfo_viewable() and view.choosing
        assert picker.listbox.winfo_viewable() and picker.use_button.winfo_viewable()
        assert picker.cancel_button.winfo_viewable()
        assert all(w.cget("state") == "disabled" for w in (
            view.recent_button, view.entry, view.latest_button, view.browse_button,
            view.copy_button, view.verify_button,
        ))
        assert view.draft_button.cget("state") == "disabled"
        view.recent_button.invoke()
        view.verify_button.invoke()
        assert view.picker is picker and lab._comparison is None
        rows = picker.listbox.get(0, "end")
        ranked = sorted(((p.stat().st_mtime_ns, p.stem) for p in directory.iterdir()), reverse=True)
        assert len(rows) == len(ranked)
        assert all(text.endswith(stem) for text, (_, stem) in zip(rows, ranked, strict=True))
        selected, = (i for i, text in enumerate(rows) if text.endswith(rid))
        picker.listbox.selection_clear(0, "end")
        picker.listbox.selection_set(selected)
        picker.listbox.activate(selected)
        picker.listbox.see(selected)
        picker.listbox.event_generate("<<ListboxSelect>>")
        root.update()
        assert picker.listbox.curselection() == (selected,) and view.entry.get() == old
        if action == "cancel":
            picker.cancel_button.invoke()
        elif action == "close":
            picker.window.tk.call(picker.window.protocol("WM_DELETE_WINDOW"))
        elif action == "removed":
            # This throwaway entry was made exclusively for this refusal.
            assert rid == removed
            discarded.unlink()
            picker.use_button.invoke()
            assert "unavailable" in view.status.get()
        else:
            picker.use_button.invoke()
        root.update()
        assert view.picker is None and not view.choosing and not picker.window.winfo_exists()
        assert view.entry.get() == (rid if action == "use" else old)
        assert view.cursor is page and view.report.get("1.0", "end-1c") == old_report
        assert lab._comparison is None and view.verify_button.cget("state") == "normal"
        if action in ("cancel", "close"):
            assert view.report_title.get() == title

    choose_recent(b.stem, "cancel")
    choose_recent(journey_id, "close")

    def write_copy(payload):
        payload.pop("run_id")
        content = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
        rid = sha256(content.encode()).hexdigest()
        with (directory / (rid + ".json")).open("xb") as output:
            output.write(json.dumps(payload | {"run_id": rid}).encode())
        return rid

    damaged = sha256(b"truncated lab copy").hexdigest()
    with (directory / (damaged + ".json")).open("xb") as output:
        output.write(a.read_bytes()[:144])
    wrong = json.loads(a.read_bytes())
    wrong["record_type"] = "another_study"
    other = write_copy(wrong)
    altered = json.loads(a.read_bytes())
    altered["runs"]["B"]["states"][-1]["x_m"] += 1.0
    resealed = write_copy(altered)
    force_change = json.loads(a.read_bytes())
    force_change["runs"]["B"]["evaluations"][14]["wheels"][3]["local_force_x_n"] *= -1
    reversed_force = write_copy(force_change)
    grip_change = json.loads(a.read_bytes())
    grip_change["runs"]["A"]["evaluations"][14]["wheels"][3]["road_friction_multiplier"] = 1.0
    changed_grip = write_copy(grip_change)
    contact_change = json.loads(a.read_bytes())
    contact_change["runs"]["B"]["evaluations"][14]["wheels"][3]["world_contact_y_m"] += 1.2
    changed_contact = write_copy(contact_change)
    patch_change = json.loads(a.read_bytes())
    patch, = patch_change["inputs"]["environment"]["road"]["patches"]
    fr = patch_change["runs"]["A"]["evaluations"][0]["wheels"][1]
    # Shrink the patch past the saved FR contact without updating its recorded grip.
    assert patch["x_min_m"] < 0 < fr["world_contact_x_m"] <= patch["x_max_m"]
    assert patch["y_min_m"] <= fr["world_contact_y_m"] <= patch["y_max_m"]
    assert fr["road_friction_multiplier"] == patch["friction_multiplier"] == 0.6
    patch["x_max_m"] = 0.0
    changed_patch = write_copy(patch_change)

    def snapshot():
        return {p.stem: (p.read_bytes(), p.stat().st_mtime_ns) for p in directory.iterdir()}

    before = snapshot()
    workers = []

    def verify(timeout=20):
        view.verify_button.invoke()
        job = lab._comparison
        assert job is not None and job.worker is not None
        workers.append(job.worker)
        assert lab.run_button.cget("state") == view.entry.cget("state") == "disabled"
        assert view.recent_button.cget("state") == "disabled"
        assert view.draft_button.cget("state") == "disabled"
        view.window.tk.call(view.window.protocol("WM_DELETE_WINDOW"))
        assert view.window.winfo_exists()
        until = time.monotonic() + timeout
        while lab._comparison is not None and not errors and time.monotonic() < until:
            root.update()
            time.sleep(0.01)
        root.update()
        assert not errors and lab._comparison is None and not job.worker.is_alive(), errors
        assert lab.run_button.cget("state") == view.entry.cget("state") == "normal"
        assert entry.get() == "325" and lab.settings is None and lab.runs is None
        assert lab.status.get() == prior_status and snapshot() == before

    _phase("history_open")
    verify()
    first = _inspect_history(view, a)
    layout["summary"] = _history_layout(view, "summary", a.stem)
    first["cursor"] = _inspect_wheels(root, view, a)
    layout["wheels"] = _history_layout(view, "wheels", a.stem)
    saved_a = json.loads(a.read_bytes())
    first["grip_map"] = _inspect_grip_map(root, view, saved_a)
    first_cursor = view.cursor
    first_cursor.scale.set(14)
    root.update()
    grip = first_cursor.grip
    grip_text = grip.details.get("1.0", "end-1c")
    assert _grip_frame(view, saved_a, 14) == first["grip_map"][3]
    clock = first_cursor.clock.get()
    details = first_cursor.details.get("1.0", "end-1c")
    assert "Sample 14 / 20" in clock and a.stem in details
    canvas = view.canvas
    previous = view.report.get("1.0", "end-1c")
    layout["grip"] = _history_layout(view, "grip", a.stem)
    traces = [canvas.coords(item) for item in canvas.find_all()]
    compact_button = None
    for phase in _lab_resize(view.window, layout["grip"]):
        assert not errors and view.cursor is first_cursor and view.canvas is canvas, errors
        assert view.entry.get() == a.stem and view.report.get("1.0", "end-1c") == previous
        assert first_cursor.clock.get() == clock and first_cursor.details.get("1.0", "end-1c") == details
        assert [canvas.coords(item) for item in canvas.find_all()] == traces
        assert first_cursor.grip is grip and grip.details.get("1.0", "end-1c") == grip_text
        assert _grip_frame(view, saved_a, 14) == first["grip_map"][3]
        layout[phase] = _history_layout(view, phase, a.stem)
        if phase == "resized":
            assert view.draft_button.cget("state") == "normal"
            compact_button = _fitted(view.draft_button, "compact New comparison")
    assert compact_button is not None
    assert layout["resized"]["tabs"] != layout["restored"]["tabs"]

    # Closing a newly opened, unsaved setup must leave the verified page usable.
    def new_lab():
        assert view.entry.get() == a.stem and view.draft_button.cget("state") == "normal"
        view.draft_button.invoke()
        root.update()
        assert not errors, errors
        child = app._dynamics_labs[-1]
        assert tuple(item for item in app._dynamics_labs if not item._closed) == (lab, child)
        assert child is not lab and child.window.master is root and child.source_run_id == a.stem
        _lab_window(child.window, "unsaved draft")
        _fitted(child.status_label, "draft source")
        assert child.status_label.cget("text").startswith("Unsaved copy of " + a.stem[:12])
        assert child._comparison is child.settings is child.runs is None
        assert child._read_settings().config.mass_kg == 320 and child.patch_enabled.get()
        assert lab._read_settings() == original and entry.get() == "325" and snapshot() == before
        return child

    draft_button = _fitted(view.draft_button, "verified New comparison")
    cancelled = new_lab()
    cancelled.window.tk.call(cancelled.window.protocol("WM_DELETE_WINDOW"))
    root.update()
    assert cancelled._closed and not cancelled.window.winfo_exists() and snapshot() == before
    draft = new_lab()
    copied = draft._read_settings()
    assert view.cursor is first_cursor and _grip_frame(view, saved_a, 14) == first["grip_map"][3]
    _phase("first_history")
    removed = sha256(b"temporary missing selection").hexdigest()
    discarded = directory / (removed + ".json")
    with discarded.open("xb") as output:
        output.write(b"{}")
    choose_recent(removed, "removed")
    assert first_cursor.scale.get() == 14 and snapshot() == before
    refusals = 0
    for rid, expected in ((damaged, "missing or damaged"), (other, "Incompatible"),
                          (resealed, "numerical replay failed"),
                          (reversed_force, "numerical replay failed"),
                          (changed_grip, "numerical replay failed"),
                          (changed_contact, "numerical replay failed"),
                          (changed_patch, "numerical replay failed")):
        first_cursor.tabs.select(2)
        root.update()
        assert grip.canvas.winfo_viewable() and first_cursor.tabs.index("current") == 2
        if rid == damaged:
            choose_recent(rid)
        else:
            _edit(view.entry, rid)
        assert view.draft_button.cget("state") == "disabled"
        verify()
        assert expected in view.status.get(), view.status.get()
        assert view.draft_button.cget("state") == "disabled"
        view.draft_button.invoke()
        assert tuple(item for item in app._dynamics_labs if not item._closed) == (lab, draft)
        assert lab._read_settings() == original and draft._read_settings() == copied
        refusals += 1
        assert "Previous" in view.report_title.get() and view.canvas is canvas
        if rid == damaged:
            layout["damaged"] = _history_layout(view, "damaged", a.stem)
        assert view.report.get("1.0", "end-1c") == previous
        assert view.cursor is first_cursor and first_cursor.scale.get() == 14
        assert first_cursor.grip is grip and grip.details.get("1.0", "end-1c") == grip_text
        assert _grip_frame(view, saved_a, 14) == first["grip_map"][3]
        first_cursor.tabs.select(1)
        root.update()
        assert first_cursor.details.winfo_viewable() and first_cursor.clock.get() == clock
        assert first_cursor.details.get("1.0", "end-1c") == details
    _phase("refusals")
    first_cursor.next_button.invoke()
    root.update()
    assert first_cursor.clock.get().startswith("Sample 15 / 20")
    assert first_cursor.details.get("1.0", "end-1c").startswith("Run ID: " + a.stem)
    first_cursor.tabs.select(2)
    root.update()
    assert _grip_frame(view, saved_a, 15) == first["grip_map"][4]
    choose_recent(b.stem)
    verify()
    second = _inspect_history(view, b)
    assert view.canvas is not canvas and len(workers) == len(set(workers)) == 9
    assert view.cursor is not first_cursor and not first_cursor.scale.winfo_exists()
    assert not grip.canvas.winfo_exists()
    second["cursor"] = _inspect_wheels(root, view, b)
    saved_b = json.loads(b.read_bytes())
    second["grip_map"] = _inspect_grip_map(root, view, saved_b)
    assert _grip_changes(saved_b) == {}
    _jump_sample(view, saved_b, {}, 19)
    for disabled in (view.cursor.previous_change_button, view.cursor.next_change_button):
        disabled.invoke()
        root.update()
        _jump_sample(view, saved_b, {}, 19)
    layout["second"] = _history_layout(view, "no grip changes", b.stem)
    old_canvas, old_cursor = view.canvas, view.cursor
    old_plot = [old_canvas.coords(i) for i in old_canvas.find_all()]
    old_report = view.report.get("1.0", "end-1c")
    old_details = old_cursor.grip.details.get("1.0", "end-1c")
    old_files = set(directory.iterdir())
    choose_recent(journey_id)
    cancel_workers, attempts = [], []
    _phase("second_history")
    for side in ("A", "B"):
        worker, attempt = _cancel_history(root, lab, view, errors, journey_id, side)
        cancel_workers.append(worker)
        attempts.append(attempt)
        assert view.canvas is old_canvas and view.cursor is old_cursor
        assert [old_canvas.coords(i) for i in old_canvas.find_all()] == old_plot
        assert "Previous" in view.report_title.get() and view.report.get("1.0", "end-1c") == old_report
        assert old_cursor.grip.details.get("1.0", "end-1c") == old_details
        _history_layout(view, (side, "cancelled"), b.stem)
        _jump_sample(view, saved_b, {}, 19)
        assert _grip_frame(view, saved_b, 19) == second["grip_map"][-1]
        assert entry.get() == "325" and lab._read_settings() == original and lab.status.get() == prior_status
        assert lab.settings is lab.runs is None and draft._read_settings() == copied
        assert draft.source_run_id == a.stem and draft.settings is draft.runs is draft._comparison is None
        assert tuple(item for item in app._dynamics_labs if not item._closed) == (lab, draft)
        assert set(directory.iterdir()) == old_files and snapshot() == before
        _phase("cancel_a" if side == "A" else "cancel_b")
    verify(timeout=40)
    assert view.canvas is not old_canvas and view.cursor is not old_cursor
    assert view.draft_button.cget("state") == "normal" and view.entry.get() == journey_id
    _phase("journey_replay_ui")
    navigation = _navigation(root, view, journey, verify)
    navigation["unchanged_disabled"] = True
    layout["navigation"] = _history_layout(view, "jump after refusal", journey_id)
    assert len(workers) == len(set(workers)) == 11 and all(not worker.is_alive() for worker in workers)
    distinct = len(set(workers + cancel_workers))
    assert distinct == 13 and len(cancel_workers) == 2 and all(not w.is_alive() for w in cancel_workers)
    assert lab._comparison is None and entry.get() == "325" and snapshot() == before
    view.window.tk.call(view.window.protocol("WM_DELETE_WINDOW"))
    assert not view.window.winfo_exists()
    assert refusals == 7 and draft._read_settings() == copied
    _phase("navigation")
    records = _save_draft(root, draft, errors, a, snapshot, before)
    _phase("draft_saves")
    assert lab._read_settings() == original and original.config.mass_kg == 325 and entry.get() == "325"
    assert lab.settings is lab.runs is lab._comparison is None and lab.status.get() == prior_status
    print("DRAFT_SAVES=" + json.dumps({
        "source_id": a.stem, "source_sha256": first["sha256"],
        "source_inputs_sha256": _draft_hash(saved_a["inputs"]), "source_runs_sha256": _draft_hash(saved_a["runs"]),
        "original_mass_kg": 325, "settings": 35, "cancelled_without_save": True, "refusals": refusals,
        "source_preserved": True, "draft_button": draft_button, "compact_draft_button": compact_button,
        "workers_drained": 2, "records": records,
    }))
    _choose_lab_close(root, lab, "discard")
    assert lab._closed and not lab.window.winfo_exists()
    print("LAB_LAYOUT_HISTORY=" + json.dumps(dict(layout, closed=True)))
    print("LAB_CANCEL=" + json.dumps({
        "run_id": journey_id, "sha256": journey_sha, "prior_id": b.stem, "prior_index": 19,
        "attempts": attempts, "cancelled_workers": len(cancel_workers), "normal_workers": len(workers),
        "distinct_workers": distinct, "files_unchanged": True, "prior_preserved": True,
        "drafts_preserved": True, "retry_verified": True, "states_per_car": 801,
    }, separators=(",", ":")))
    print("LAB_HISTORY=" + json.dumps(dict(
        records=[first, second], boundaries=21, plotted_lines=8, drained=len(workers),
        navigation=navigation,
        recent_picker=dict(
            selected=[b.stem, journey_id], cancel=True, window_close=True,
            vanished_refused=True, damaged_refused=True, explicit_verify=True,
        ),
        preserved=True, incompatible=True, damaged=True, resealed_refused=True,
        cursor_preserved=True, reversed_force_refused=True, changed_grip_refused=True,
        grip_map_preserved=True, changed_contact_refused=True, changed_patch_refused=True,
        terminal_state_only=True, marker_indices=[0, 1, 2, 14, 15, 20, 19],
        file_picker=hosted_x11, clipboard=clipboard in ("x11-tk", "windows-tk"),
        clipboard_result=clipboard,
    )))


def _draft_reopen(root, source_id, source_sha, match_id, match_sha, edit_id, edit_sha):
    """An independent desktop must verify the exact two derived files and show their source."""
    _phase("tk_create")
    import re
    import tkinter as tk

    from lapsim.experiments.dynamics_record import default_dynamics_run_directory
    from lapsim.ui.app import LapSimDesktop
    _phase("desktop_imports")

    directory = default_dynamics_run_directory().resolve(strict=True)
    assert directory.is_relative_to(Path.cwd().resolve(strict=True))
    pins = {source_id: source_sha, match_id: match_sha, edit_id: edit_sha}
    assert len(pins) == 3 and all(re.fullmatch("[0-9a-f]{64}", rid) for rid in pins)
    paths = {rid: directory / f"{rid}.json" for rid in pins}
    assert all(p.is_file() and not p.is_symlink() for p in paths.values())

    def snapshot():
        return {rid: (sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns) for rid, p in paths.items()}

    prior = snapshot()
    assert {rid: item[0] for rid, item in prior.items()} == pins
    files = set(directory.iterdir())
    errors = []

    def failed(*exc):
        errors.append("".join(traceback.format_exception(*exc)))
        root.quit()

    root.report_callback_exception = failed
    _phase("inputs")
    app = LapSimDesktop(root)
    _phase("desktop_init")
    root.update()
    _phase("first_update")
    button, = (w for w in app._walk_widgets(root)
               if isinstance(w, tk.Button) and w.cget("text") == "Four-wheel lab")
    button.invoke()
    root.update()
    lab, = app._dynamics_labs
    _phase("lab_open")
    lab.history_button.invoke()
    root.update()
    view = lab._history
    assert view is not None and view.window.winfo_viewable()
    _lab_window(view.window, "draft reopen")
    workers, verified = [], []
    _phase("history_open")
    for rid in (match_id, edit_id):
        _edit(view.entry, rid)
        assert view.draft_button.cget("state") == "disabled"
        job = _draft_job(root, lab, view.verify_button, errors)
        workers.append(job.worker)
        _phase("verify_match_ui" if rid == match_id else "verify_edit_ui")
        info = _inspect_history(view, paths[rid])
        assert info["run_id"] == rid and info["sha256"] == pins[rid]
        assert view.cursor.tabs.index("current") == 0 and view.draft_button.cget("state") == "normal"
        assert view.entry.get() == rid and view.report.winfo_viewable()
        lineage = "Settings copied from: " + source_id
        assert view.report.get("1.0", "end-1c").splitlines().count(lineage) == 1
        start = view.report.search(lineage, "1.0", stopindex="end", exact=True)
        assert start
        view.report.see(start)
        root.update_idletasks()
        assert view.report.bbox(start) and view.report.bbox(f"{start}+{len(lineage)-1}c")
        verified.append({"run_id": rid, "sha256": info["sha256"], "source_id": source_id,
                         "report_sha256": info["report_sha256"]})
        assert set(directory.iterdir()) == files and snapshot() == prior
        _phase("inspect_match" if rid == match_id else "inspect_edit")
    assert len(set(workers)) == 2 and all(not worker.is_alive() for worker in workers)
    view.window.tk.call(view.window.protocol("WM_DELETE_WINDOW"))
    assert not view.window.winfo_exists()
    lab.window.tk.call(lab.window.protocol("WM_DELETE_WINDOW"))
    root.tk.call(root.protocol("WM_DELETE_WINDOW"))
    assert lab._closed and app._closed and not app._owned_after_ids and not errors, errors
    assert set(directory.iterdir()) == files and snapshot() == prior
    print("DRAFT_REOPEN=" + json.dumps({"verified": verified, "workers_drained": 2, "closed": True}))


def _read_pairs():
    from dataclasses import asdict
    from lapsim.dynamics import PlanarVehicleConfig
    from lapsim.experiments.dynamics_record import (
        DynamicsComparisonRecord, default_dynamics_run_directory,
    )
    from lapsim.ui.dynamics_lab import SYNTHETIC_CONFIG

    directory = default_dynamics_run_directory().resolve()
    assert directory.is_relative_to(Path.cwd().resolve())
    evidence = {}
    for path in directory.glob("*.json"):
        before = path.read_bytes(), path.stat().st_mtime_ns
        # The record reader reintegrates both trajectories, including road status.
        record = DynamicsComparisonRecord.load(path)
        assert (path.read_bytes(), path.stat().st_mtime_ns) == before
        data = record.to_dict()
        mass = data["inputs"]["vehicle_config"]["mass_kg"]
        assert path.stem == record.run_id and mass in (300, 310, 320)
        assert data["inputs"]["environment"]["wind_world_x_mps"] == (-5 if mass == 320 else 0)
        assert data["validity"]["both_runs_within_declared_road_domain"]
        assert set(data["runs"]) == {"A", "B"}
        count = 800 if mass == 310 else 20
        if mass == 310:
            inputs = data["inputs"]
            config = PlanarVehicleConfig(**(SYNTHETIC_CONFIG | {"mass_kg": 310.0}))
            assert inputs["vehicle_config"] == asdict(config)
            assert inputs["output_step_s"] == 0.01 and inputs["initial_state"]["u_mps"] == 12
            assert inputs["equal_total_required"] is True
            env = inputs["environment"]
            assert env["wind_world_y_mps"] == 0 and env["air_density_kgpm3"] == 1.225
            assert env["drag_area_m2"] == 0.8 and env["road"]["base_friction_multiplier"] == 1
            assert env["road"]["valid_domain"] is None
            assert env["road"]["patches"] == [dict(
                x_min_m=25, x_max_m=55, y_min_m=-20, y_max_m=20,
                friction_multiplier=0.6, material_id="assumed_low_grip",
            )]
            for side, torques in (("A", [0, 0, 120, 120]), ("B", [0, 0, 110, 130])):
                assert len(inputs["controls"][side]) == count
                assert all(ctrl["drive_torques_nm"] == torques and ctrl["steering_angles_rad"] == [0]*4
                           for ctrl in inputs["controls"][side])
        for run in data["runs"].values():
            assert run["times_s"] == [i * 0.01 for i in range(count + 1)]
            assert len(run["states"]) == count + 1 and len(run["evaluations"]) == count
            first = run["evaluations"][0]
            assert first["apparent_air_speed_mps"] == (17 if mass == 320 else 12)
            grip = [w["road_friction_multiplier"] for w in first["wheels"]]
            assert grip == ([1, 0.6, 1, 0.6] if mass == 320 else [1] * 4)
        evidence[str(int(mass))] = [record.run_id, sha256(before[0]).hexdigest()]
    assert set(evidence) == {"300", "310", "320"}
    print("PAIR_REPLAY=" + json.dumps(evidence, sort_keys=True))


def _descendants(widget):
    for child in widget.winfo_children():
        yield child
        yield from _descendants(child)


def _switch_profile(root, app, target, action, *, name=None, refusal=None, blocked=False, change=None,
                    lab=None, lab_action=None, unchanged=None, delete_request=None,
                    setup_action=None, setup_disabled=False, recovery=False):
    """Answer the unsaved-edits prompt from the profile menu, Delete or WM close."""
    import tkinter as tk

    source = app.profile_var.get()
    inputs = app._run_input_signature()
    replies, failures = [], []
    limit = time.monotonic() + 5

    def dismiss():
        dialog = getattr(app, "profile_switch_dialog", None)
        if dialog is None and delete_request is not None:
            dialog = app.delete_dialog
        if dialog is None and lab is not None:
            dialog = lab.close_dialog
        if dialog is not None and dialog.winfo_exists():
            if not failures:
                failures.append("Garage prompt did not close")
            dialog.tk.call(dialog.protocol("WM_DELETE_WINDOW"))

    def answer():
        try:
            dialog = app.profile_switch_dialog
            if dialog is not None and dialog.winfo_viewable() and dialog.grab_current() is dialog:
                buttons = app.profile_switch_buttons
                entry = app.profile_switch_name
                # Wait for mapped children too. A grab alone can precede
                # the layout of the action row on X11.
                ready = entry.winfo_viewable() and min(entry.winfo_width(), entry.winfo_height()) > 1
                if ready and all(w.winfo_viewable() and w.winfo_width() >= w.winfo_reqwidth()
                                 and w.winfo_height() >= w.winfo_reqheight() for w in buttons.values()):
                    assert dialog is entry.winfo_toplevel()
                    _fitted(entry, "Garage copy name", natural=False)
                    assert entry.cget("state") == ("disabled" if blocked else "normal")
                    for key, label in (("save", "Save copy"), ("discard", "Discard"), ("cancel", "Cancel")):
                        button = buttons[key]
                        assert button.winfo_toplevel() is dialog and button.cget("text") == label
                        assert button.cget("state") == ("disabled" if key == "save" and blocked else "normal")
                        _fitted(button, ("Garage switch", label))
                    assert app.profile_var.get() == source and app._run_input_signature() == inputs
                    if unchanged is not None:
                        unchanged()
                    if not replies:
                        if name is not None:
                            _edit(entry, name)
                        if change is not None:
                            change()
                        if refusal is not None:
                            previous = app.profile_switch_notice.get()
                            buttons["save" if change is None else "discard"].invoke()
                            notice = app.profile_switch_notice.get()
                            assert notice != previous and refusal in notice.casefold(), notice
                            replies.append("refused")
                            # Let the actual error label render before the next action.
                            root.after(15, answer)
                            return
                    if replies or blocked:
                        notice = app.profile_switch_notice.get()
                        if recovery:
                            assert blocked and notice == "Garage save: Copy unconfirmed. Choose Review saved cars."
                        else:
                            assert (refusal or "unavailable") in notice.casefold(), notice
                        labels = [w for w in _descendants(dialog)
                                  if isinstance(w, tk.Label) and w.cget("text") == notice]
                        assert len(labels) == 1
                        label = labels[0]
                        if (not label.winfo_viewable() or label.winfo_width() < label.winfo_reqwidth()
                                or label.winfo_height() < label.winfo_reqheight()) and time.monotonic() < limit:
                            root.after(15, answer)
                            return
                        _fitted(label, "Garage switch notice")
                        if name is not None:
                            assert entry.get() == name
                    buttons[action].invoke()
                    replies.append(action)
                    return
            if time.monotonic() >= limit:
                raise TimeoutError("Garage prompt did not map or fit")
            root.after(15, answer)
        except (AssertionError, AttributeError, KeyError, OSError, ValueError, tk.TclError) as error:
            failures.append(error)
            dismiss()

    if action is not None:
        root.after(15, answer)
    guard = root.after(5500, dismiss)
    if delete_request is not None:
        delete_request(replies)
    elif target is not None:
        _select(app.profile_menu, app.profile_id_to_display[target])
    else:
        def after_garage():
            assert replies == [action] and app.profile_switch_dialog is None
            if unchanged is not None:
                unchanged()

        with _setup_close(root, app, setup_action, name=_JOINT_SETUP, disabled=setup_disabled,
                          unchanged=after_garage) as setup_replies:
            if lab_action is None:
                root.tk.call(root.protocol("WM_DELETE_WINDOW"))
            else:
                def check_order():
                    assert setup_action is not None and setup_replies == [setup_action]
                    assert unchanged is not None
                    after_garage()

                _choose_lab_close(root, lab, lab_action, desktop=True, before_reply=check_order)
    if not app._closed:
        root.after_cancel(guard)
    expected = [] if action is None else (["refused", action] if refusal is not None else [action])
    assert not failures and replies == expected, (target, action, failures, replies)
    if delete_request is not None:
        root.update()
        assert app.profile_switch_dialog is app.delete_dialog is None
        assert not app._closed and app._lap_job is None and not app.run_in_progress
        return
    if target is None:
        assert app.profile_switch_dialog is None
        if recovery and action == "save":
            assert setup_disabled and setup_action == "discard" and lab is None
            root.update()
            assert not app._closed and app._root_close is None and app._run_input_signature() == inputs
            assert app.status_text.get() == "Garage save: Copy unconfirmed. Choose Review saved cars."
            assert app.status_label.cget("text") == app.status_text.get()
            _fitted(app.status_label, "Unconfirmed exit copy")
            return
        if "cancel" not in (action, setup_action, lab_action):
            assert app._closed and not app._owned_after_ids and not app._dynamics_labs
            return
        root.update()
        assert not app._closed and app._root_close is None and app._run_input_signature() == inputs
        assert app.status_text.get() == "Close cancelled. Your edits are still open.", app.status_text.get()
        return
    root.update()
    assert not app._closed and app._lap_job is None and not app.run_in_progress
    assert app.profile_switch_dialog is None
    if action == "cancel":
        assert app.profile_var.get() == source and app._run_input_signature() == inputs
    else:
        assert app.profile_display_to_id[app.profile_var.get()] == target


def _switch_damaged(root, app):
    from lapsim.ui.garage import default_profile_path

    path = default_profile_path()
    original = (path.read_bytes(), path.stat().st_mtime_ns)
    assert original[0] == b"[]" and app._profile_store_blocked and not app.saved_profiles
    assert "Saved profiles unavailable" in app.profile_warning_label.cget("text")
    mass = app.entry_by_key["mass_kg"]
    _show_setting(app, {}, "mass", mass)
    _edit(mass, "1e-")
    _show_setting(app, {}, "profile", app.profile_menu)
    _switch_profile(root, app, "repository_baseline", "cancel", blocked=True)
    assert mass.get() == "1e-" and mass.cget("state") == "normal"
    _switch_profile(root, app, "repository_baseline", "discard", blocked=True)
    assert mass.cget("state") == app.save_profile_button.cget("state") == "disabled"
    assert (path.read_bytes(), path.stat().st_mtime_ns) == original


def _garage_values():
    return {
        "mass_kg": "1550.00", "peak_power_kw": "144.665775168123", "wheelbase_m": "2.731",
        "tire_radius_m": "0.333", "tire_mu": "0.943", "drag_area_m2": "0.613", "top_speed_kph": "183.25",
    }


def _comparison_slots(app, first, second):
    """Check visible Compare choices after Tk has processed the menu rebuild."""
    app.root.update_idletasks()
    assert app._active_tab == "Analysis" and not app._pending_input_invalidation
    for menu, variable, profile_id in (
        (app.compare_a_menu, app.compare_a_var, first),
        (app.compare_b_menu, app.compare_b_var, second),
    ):
        _fitted(menu, "Compare selector", natural=False)
        assert str(menu.cget("textvariable")) == str(variable)
        expected = "Choose car again" if profile_id is None else app.profile_id_to_display[profile_id]
        assert variable.get() == expected and menu.cget("state") == "normal"
    assert "Choose car again" not in app.profile_display_to_id
    return [first, second]


def _blocked_comparison(app, first, second, missing, *, stale=False):
    """Record only the native error call. The installed Compare handler must refuse before dispatch."""
    from unittest.mock import patch

    from lapsim.experiments import default_run_directory
    from lapsim.ui import app as ui

    slots = _comparison_slots(app, first, second)
    assert app._read_run_settings() == (0.8, 1.0) and app._read_road_grip_multiplier() == 1.0
    button = app.compare_button
    _fitted(button, "Run comparison")
    assert button.cget("text") == "Run comparison" and button.cget("state") == "normal"

    def idle():
        assert app._lap_job is None and not app.run_in_progress and app.result_queue.empty()
        assert app._active_run_input_signature is None
        return app._run_input_signature(), app.run_started_at, app._result_generation

    seen = []

    def record(title, message, *, parent):
        assert title == "Check comparison" and parent is app.root
        seen.append(message)
        return "ok"

    store, runs = app.profile_store.path, default_run_directory()
    before, files = idle(), (_current_stamp(store), _edit_snapshot(runs))
    with patch.object(ui.messagebox, "showerror", record):
        button.invoke()
        assert idle() == before
        app.root.update()
    if stale:
        assert missing in ("car A", "car B")
        expected = f"Saved {missing} changed or is missing. Choose Review saved cars, then select {missing} again."
        assert idle() == before and seen == [expected]
    else:
        assert idle() == before and seen == [f"Choose {missing} again after the Garage change."]
    assert (_current_stamp(store), _edit_snapshot(runs)) == files
    return {"slots": slots, "refusal": seen[0]}


def _switch_pair(root, app, stock, loaded, saved, *, deleting=False):
    """Run two saved setups with a different draft still open in the Garage."""
    from dataclasses import asdict

    from lapsim.experiments import default_run_directory
    from lapsim.ui.course_catalog import COURSE_OPTIONS, SYNTHETIC_DEMO_COURSE_ID
    from lapsim.ui.garage import CAR_INPUT_KEYS

    store = app.profile_store.path
    original = store.read_bytes(), store.stat().st_mtime_ns
    runs = default_run_directory().resolve()
    assert runs.is_relative_to(Path.cwd().resolve()) and not _edit_snapshot(runs)
    profiles = app.profile_id_to_display
    factory = "prius_2026_le"
    _show_setting(app, {}, "profile", app.profile_menu)
    _switch_profile(root, app, saved.profile_id, None)
    assert all(float(app.entry_by_key[k].get()) == getattr(loaded, k) for k in CAR_INPUT_KEYS)
    _show_setting(app, {}, "course", app.course_menu)
    _select(app.course_menu, next(c.label for c in COURSE_OPTIONS if c.course_id == SYNTHETIC_DEMO_COURSE_ID))
    draft = _garage_values()
    assert set(draft) == set(CAR_INPUT_KEYS)
    if deleting:
        # Editing a displayed input invalidates the plot. Test an incomplete
        # value before the pair, keeping all seven later edits intact.
        radius = app.entry_by_key["tire_radius_m"]
        _show_setting(app, {}, "radius", radius)
        _edit(radius, "3e-")
        _delete_choice(root, app, saved, "cancel", name="Bad radius", refusal="radius")
        assert radius.get() == "3e-" and not _edit_snapshot(runs)
    # Cell size stays in the fixed Calculation settings panel below the
    # scrollable Garage. Check all its actual parents and the panel boundary.
    step = app.entry_by_key["solver_step_m"]
    cell = _fitted(step, "cell size", natural=False)
    viewport = _fitted(app.settings_canvas, "settings viewport", natural=False)
    assert cell[1] >= viewport[3], (cell, viewport)
    _edit(step, "1")
    for key, value in {**draft, "torque_request_percent": "80", "road_grip_percent": "100"}.items():
        entry = app.entry_by_key[key]
        _show_setting(app, {}, key, entry)
        _edit(entry, value)
    slots = {}
    if deleting:
        # Neither changing the Garage car nor editing all fields may silently refill these slots.
        slots["both"] = _blocked_comparison(app, None, None, "cars A and B")
    _select(app.compare_a_menu, profiles[factory])
    if deleting:
        _comparison_slots(app, factory, None)
    _select(app.compare_b_menu, profiles[saved.profile_id])
    root.update()
    if deleting:
        slots["reselected"] = _comparison_slots(app, factory, saved.profile_id)
    assert app.cell_count_text.get() == "Centerline grid: 392 cells"
    pair = _compare_profiles(root, app, (stock, loaded), saved.profile_id, SYNTHETIC_DEMO_COURSE_ID)
    app.tab_buttons["Analysis"].invoke()
    root.update()
    _show_setting(app, {}, "profile", app.profile_menu)
    before = _edit_snapshot(runs)
    ids = app._displayed_run_records
    assert set(before) == {runs / (run_id + ".json") for _, run_id in ids}
    playback, results, evidence = app.driver_playback, app._comparison_results, app._evidence_window
    assert playback is not None and results is not None and evidence is not None

    def traces():
        return [(line.get_label(), line.get_xydata().tobytes()) for line in app.speed_ax.lines]

    lines = traces()
    assert len(lines) == 2

    def display_retained():
        assert app.profile_var.get() == profiles[saved.profile_id]
        assert {key: app.entry_by_key[key].get() for key in CAR_INPUT_KEYS} == draft
        assert app.driver_playback is playback and app._comparison_results is results
        assert app._displayed_run_records == ids and app._evidence_window is evidence and evidence.winfo_viewable()
        assert app.canvas_widget.winfo_viewable() and traces() == lines and _edit_snapshot(runs) == before

    def retained():
        display_retained()
        assert (store.read_bytes(), store.stat().st_mtime_ns) == original

    retained()
    if deleting:
        _delete_pair(root, app, saved, pair, before, evidence, display_retained, slots)
        return
    _switch_profile(root, app, saved.profile_id, None)
    retained()
    _switch_profile(root, app, factory, "cancel")
    retained()
    _switch_profile(root, app, factory, "cancel", name=saved.name, refusal="already")
    retained()
    copy_name = "Garage precision copy"
    _switch_profile(root, app, factory, "save", name=copy_name)
    assert app.status_label.cget("text") == "Copy saved · run again with the selected car"
    assert all(float(app.entry_by_key[k].get()) == getattr(stock, k) for k in CAR_INPUT_KEYS)
    assert not app._displayed_run_records and app._comparison_results is app.driver_playback is None
    assert app._evidence_window is None and not evidence.winfo_exists()
    assert _edit_snapshot(runs) == before
    previous, copied = app.profile_store.list_profiles()
    assert previous == saved and copied.profile_id != saved.profile_id and copied.name == copy_name
    assert copied.inputs == {k: float(v) for k, v in draft.items()}
    assert app.saved_profiles == {saved.profile_id: saved, copied.profile_id: copied}
    assert app.profile_var.get() == profiles[factory]
    assert app.profile_var.get() != app.profile_id_to_display[copied.profile_id]
    print("SWITCH_PAIR=" + json.dumps(dict(
        pair, source=asdict(saved), copy=asdict(copied), target=factory,
        original_sha256=sha256(original[0]).hexdigest(), profile_sha256=sha256(store.read_bytes()).hexdigest(),
        same_selection=True, cancelled=True, duplicate_refused=True, plots_preserved=True, retired_on_switch=True,
        stamps={p.stem: stamp for p, (_, stamp) in before.items()},
    )))


def _delete_choice(root, app, selected, action, final=None, *, name=None, refusal=None, damage=None,
                   setup_change=None, external=None, before_reset=None):
    """Drive the real two decisions and check the file before each consent."""
    import tkinter as tk

    button = app.delete_profile_button
    _show_setting(app, {}, "delete", button)
    assert button.cget("state") == "normal" and button.cget("text") == "Delete saved"
    assert app.profile_display_to_id[app.profile_var.get()] == selected.profile_id
    path = app.profile_store.path
    signature, profiles = app._run_input_signature(), app.saved_profiles.copy()
    errors, choices, messages = [], [], []

    def snapshot():
        assert path.resolve(strict=True) == path and path.stat().st_nlink == 1
        assert not list(path.parent.glob(".car_profiles_*.tmp"))
        return path.read_bytes(), path.stat().st_mtime_ns

    original = expected = snapshot()

    def unchanged():
        assert app._run_input_signature() == signature and app.saved_profiles == profiles
        assert snapshot() == expected

    def answer(replies):
        nonlocal expected
        dialog = app.delete_dialog
        try:
            if time.monotonic() >= deadline:
                raise TimeoutError("Delete confirmation did not map and fit")
            if dialog is None or not dialog.winfo_viewable() or dialog.grab_current() is not dialog:
                root.after(15, answer, replies)
                return
            assert app.profile_switch_dialog is None and replies == ([] if action is None else [action])
            unchanged()
            buttons = app.delete_buttons
            message = app.delete_message
            widgets = [message, buttons["delete"], buttons["cancel"]]
            if choices:
                notice = app.delete_notice.get()
                if setup_change is not None:
                    assert "Centerline setups changed" in notice, notice
                elif external is not None:
                    assert notice == "Saved profiles changed on disk. Choose Review saved cars before continuing."
                else:
                    assert ("changed" if damage == "changed" else "Cannot read") in notice, notice
                label, = (w for w in _descendants(dialog) if isinstance(w, tk.Label) and w.cget("text") == notice)
                widgets.append(label)
            if any(not w.winfo_viewable() or w.winfo_width() < w.winfo_reqwidth()
                   or w.winfo_height() < w.winfo_reqheight() for w in widgets):
                root.after(15, answer, replies)
                return
            for widget in widgets:
                assert widget.winfo_toplevel() is dialog
                _fitted(widget, "Delete confirmation")
            text = message.cget("text")
            consequence = (f'Save the edits as "{name}" and select it.' if name is not None
                           else "LapSim will select the built-in Prius.")
            assert text == f'Delete "{selected.name}" from this computer?\n{consequence}', text
            messages.append(text)
            assert buttons["delete"].cget("text") == "Delete" and buttons["cancel"].cget("text") == "Cancel"
            assert buttons["cancel"].cget("state") == "normal"
            assert buttons["delete"].cget("state") == ("disabled" if choices else "normal")
            if (setup_change is not None or external is not None) and not choices:
                assert damage is None and final == "cancel"
                if external is not None:
                    assert setup_change is None
                    external()
                    expected = snapshot()
                    assert expected[0] != original[0]
                else:
                    assert setup_change is not None
                    setup_change()
                buttons["delete"].invoke()
                unchanged()
                choices.append("refused")
                root.after(15, answer, replies)
                return
            if damage is not None and not choices:
                # Only the fixture edits this temporary file. Do it after the
                # named confirmation maps, then require refusal through Cancel.
                data = json.loads(original[0])
                target, = (p for p in data["profiles"] if p["profile_id"] == selected.profile_id)
                target["inputs"]["mass_kg"] += 1.0
                raw = (json.dumps(data, indent=2) + "\n").encode() if damage == "changed" else b"[]"
                path.write_bytes(raw)
                expected = snapshot()
                assert expected[0] == raw != original[0]
                if damage == "changed":
                    other = {p.profile_id: p for p in app.profile_store.list_profiles()}
                    assert other.keys() == profiles.keys() and other[selected.profile_id] != selected
                buttons["delete"].invoke()
                unchanged()
                choices.append("refused")
                root.after(15, answer, replies)
                return
            buttons[final].invoke()
            choices.append(final)
        except (AssertionError, AttributeError, KeyError, OSError, ValueError, tk.TclError) as exc:
            errors.append(exc)
            if dialog is not None and dialog.winfo_exists():
                dialog.tk.call(dialog.protocol("WM_DELETE_WINDOW"))

    def request(replies):
        if final is not None:
            root.after(15, answer, replies)
        button.invoke()

    deadline = time.monotonic() + 5
    _switch_profile(root, app, None, action, name=name, refusal=refusal, unchanged=unchanged, delete_request=request)
    if setup_change is not None or external is not None:
        assert not errors and choices == ["refused", "cancel"], (errors, choices)
    else:
        assert not errors and choices == ([] if final is None else (["refused", "cancel"] if damage else [final])), (
            action, final, errors, choices,
        )
    if final != "delete":
        unchanged()
        if damage:
            if before_reset is not None:
                before_reset()
                unchanged()
            # Reset only our injected bytes after establishing no application write.
            path.write_bytes(original[0])
            assert snapshot()[0] == original[0]
        return
    assert selected.profile_id not in app.saved_profiles and selected.profile_id not in app.profile_id_to_display
    assert {p.profile_id: p for p in app.profile_store.list_profiles()} == app.saved_profiles
    assert app._car_text() == app._car_baseline and snapshot()[0] != original[0]
    status = ("Saved the edited copy and deleted the original." if action == "save"
              else "Deleted the selected saved profile.")
    assert app.status_label.cget("text") == app.status_text.get() == status, app.status_text.get()
    confirmation, = messages
    return confirmation


def _stale_deletions(root, app):
    """Change only disposable files while the installed Delete confirmation holds the grab."""
    from dataclasses import replace

    from lapsim.ui.course_catalog import COURSE_OPTIONS, SYNTHETIC_DEMO_COURSE_ID
    from lapsim.ui.garage import ProfileStore

    path = app.profile_store.path
    assert path == _delete_home() / "local/LapSim/car_profiles.json"
    other = ProfileStore(path)
    _, sibling, _, _, vanish, old = other.list_profiles()
    assert sibling.name == "Untouched Prius" and vanish.name == "Vanishing A" and old.name == "Temporary pair"
    _show_setting(app, {}, "course", app.course_menu)
    _select(app.course_menu, next(c.label for c in COURSE_OPTIONS if c.course_id == SYNTHETIC_DEMO_COURSE_ID))
    request = app.entry_by_key["torque_request_percent"]
    _show_setting(app, {}, "request", request)
    _edit(request, "80")
    cases = {}
    for slot, target in (("A", vanish), ("B", old)):
        _show_setting(app, {}, "profile", app.profile_menu)
        _switch_profile(root, app, target.profile_id, None if slot == "A" else "discard")
        first, second = (target, sibling) if slot == "A" else (sibling, target)
        _select(app.compare_a_menu, app.profile_id_to_display[first.profile_id])
        _select(app.compare_b_menu, app.profile_id_to_display[second.profile_id])
        radius = app.entry_by_key["tire_radius_m"]
        _show_setting(app, {}, "radius", radius)
        _edit(radius, "3e-")
        draft, missing = app._car_text(), f"car {slot}"
        ids = first.profile_id, second.profile_id
        _comparison_slots(app, *ids)

        def change(target=target, slot=slot):
            other.delete(target.profile_id)
            if slot == "B":
                setup = target.setup()
                other.save(target.name, replace(setup, mass_kg=setup.mass_kg + 10))

        _delete_choice(root, app, target, "discard", "cancel", external=change)
        stamp = _current_stamp(path)
        assert stamp is not None
        current = {p.profile_id: p for p in other.list_profiles()}
        assert target.profile_id not in current and current[sibling.profile_id] == sibling
        assert app.saved_profiles[target.profile_id] == target and app._car_text() == draft
        stale = _blocked_comparison(app, *ids, missing, stale=True)
        _review_reload(root, app, "cancel", "Removed", [target.name])
        assert _blocked_comparison(app, *ids, missing, stale=True) == stale
        assert app._car_text() == draft and _current_stamp(path) == stamp
        _review_reload(root, app, "removed" if slot == "A" else "replaced", "Removed", [target.name])
        assert app.saved_profiles == current and app._car_baseline == ()
        assert app.profile_var.get() == app.profile_id_to_display["prius_2026_le"]
        if slot == "A":
            assert all(p.name != target.name for p in current.values())
            after = _blocked_comparison(app, None, sibling.profile_id, missing)
            _select(app.compare_a_menu, app.profile_id_to_display["prius_2026_le"])
            chosen = _comparison_slots(app, "prius_2026_le", sibling.profile_id)
        else:
            new, = (p for p in current.values() if p.name == target.name)
            assert new.profile_id != target.profile_id and new.inputs != target.inputs
            after = _blocked_comparison(app, sibling.profile_id, None, missing)
            _select(app.compare_b_menu, app.profile_id_to_display[new.profile_id])
            chosen = _comparison_slots(app, sibling.profile_id, new.profile_id)
        assert app._car_text() == draft and radius.get() == "3e-" and _current_stamp(path) == stamp
        cases[slot] = {
            "stale": stale, "cancel_retry": True, "after_review": after, "reselected": chosen,
            "store_sha256": sha256(stamp[0]).hexdigest(), "draft_preserved": True,
        }
    _show_setting(app, {}, "profile", app.profile_menu)
    _switch_profile(root, app, sibling.profile_id, "discard")
    print("STALE_SLOTS=" + json.dumps(cases, separators=(",", ":")))


def _dependency_folder():
    folder = _delete_home() / "local/LapSim/centerline_setups"
    assert folder.resolve() == folder
    return folder


def _save_dependency(root, app, profile, name, cells):
    """Bind a genuine setup, including edits, to its selected Garage source."""
    folder = _dependency_folder()
    assert app.profile_store.path.parent == folder.parent
    prior, store = _edit_snapshot(folder), _current_stamp(app.profile_store.path)
    fields = {key: value.get() for key, value in app.inputs.items()}
    parts = (app.profile_id_to_display[profile.profile_id], f"{cells} cells", fields["mass_kg"])
    _setup_dialog(root, app, "save", dependency=(name, parts))
    after = _edit_snapshot(folder)
    path, = after.keys() - prior.keys()
    raw, _ = after.pop(path)
    assert after == prior and _current_stamp(app.profile_store.path) == store
    assert path.name == sha256(raw).hexdigest() + ".json"
    data = json.loads(raw)
    assert data["name"] == name and data["format"] == "lapsim.centerline.v1"
    assert data["setup"]["profile_id"] == profile.profile_id and data["setup"]["cells"] == cells
    assert data["setup"]["inputs"] == fields
    return path


def _keep_dependency(root, app, selected, matches, *, damaged=None, switch_to=None):
    """The first modal must explain the block, even for a car with unsaved edits."""
    import tkinter as tk

    button = app.delete_profile_button
    _show_setting(app, {}, "delete", button)
    assert button.cget("state") == "normal" and button.cget("text") == "Delete saved"
    assert app.profile_display_to_id[app.profile_var.get()] == selected.profile_id
    folder = _dependency_folder()
    setups, store = _edit_snapshot(folder), _current_stamp(app.profile_store.path)
    signature, profiles = app._run_input_signature(), app.saved_profiles.copy()
    errors, answers = [], []
    deadline = time.monotonic() + 5

    def dismiss():
        if not errors:
            errors.append("Unexpected nested prompt or unresolved dependency review")
        for prompt in (app.profile_switch_dialog, app.delete_dialog):
            if prompt is not None and prompt.winfo_exists():
                prompt.tk.call(prompt.protocol("WM_DELETE_WINDOW"))

    def answer():
        nonlocal pending
        dialog = app.delete_dialog
        try:
            assert app.profile_switch_dialog is None, "Unexpected car-edit prompt before dependency review"
            if time.monotonic() >= deadline:
                raise TimeoutError("Dependency review did not map and fit")
            if dialog is None or not dialog.winfo_viewable() or dialog.grab_current() is not dialog:
                pending = root.after(15, answer)
                return
            assert dialog.title() == "Keep saved profile" and set(app.delete_buttons) == {"cancel"}
            cancel, message, body = app.delete_buttons["cancel"], app.delete_message, app.delete_dependencies
            if (not body.winfo_viewable() or min(body.winfo_width(), body.winfo_height()) <= 1
                    or any(not w.winfo_viewable() or w.winfo_width() < w.winfo_reqwidth()
                           or w.winfo_height() < w.winfo_reqheight() for w in (message, cancel))):
                pending = root.after(15, answer)
                return
            for widget in (message, body, cancel):
                assert widget.winfo_toplevel() is dialog
                _fitted(widget, "Keep saved profile", natural=widget is not body)
            assert cancel.cget("text") == "Cancel" and cancel.cget("state") == "normal"
            assert [w for w in _descendants(dialog) if isinstance(w, tk.Button)] == [cancel]
            assert body.cget("state") == "disabled"
            rows = body.get("1.0", "end-1c").splitlines()
            heading = f"Keep “{selected.name}”\n"
            if damaged is not None:
                heading += "Cannot check 1 setup file."
                assert rows[0] == f"Unavailable · {damaged.name}"
            else:
                heading += ("1 saved setup uses this car." if len(matches) == 1
                            else f"{len(matches)} saved setups use this car.")
                assert sorted(rows) == sorted(f"{p.stem[:12]} · {name}" for p, name in matches.items())
            assert message.cget("text") == heading, message.cget("text")
            # X11 may map the Text before it has laid out the visible lines.
            if not all(body.bbox(f"{line}.0") and body.bbox(f"{line}.end-1c")
                       for line in range(1, (len(matches) or 1) + 1)):
                pending = root.after(15, answer)
                return
            if switch_to is not None:
                _select(app.profile_menu, app.profile_id_to_display[switch_to.profile_id])
                assert app.profile_display_to_id[app.profile_var.get()] == selected.profile_id
                assert dialog.grab_current() is dialog
            if damaged is None:
                cancel.invoke()
            else:
                dialog.tk.call(dialog.protocol("WM_DELETE_WINDOW"))
            answers.append(heading)
        except (AssertionError, AttributeError, KeyError, OSError, ValueError, tk.TclError) as exc:
            errors.append(exc)
            dismiss()

    pending = root.after(15, answer)
    guard = root.after(5500, dismiss)
    try:
        button.invoke()
    finally:
        root.after_cancel(pending)
        root.after_cancel(guard)
    root.update()
    assert not errors and len(answers) == 1 and app.delete_dialog is app.profile_switch_dialog is None, errors
    assert app._run_input_signature() == signature and app.saved_profiles == profiles
    assert _edit_snapshot(folder) == setups and _current_stamp(app.profile_store.path) == store


def _review_unavailable(root, app, selected, parked, originals, blocked, retained):
    """Review real renamed and damaged copies without committing a restore."""
    folder = _dependency_folder()
    first, second = blocked
    renamed = folder / "Other plan.json"
    valid = f"{second.stem[:12]} · {blocked[second]}"
    rows = {"renamed": f"Unavailable · {renamed.name}", "valid": valid, "damaged": f"Unavailable · {first.name}"}
    store = _current_stamp(app.profile_store.path)
    selections, counts = [], []

    def exercise(sequence):
        before = _edit_snapshot(folder)
        status = app.status_text.get()

        def inspect(menu, body, restore):
            labels = menu.get(0, "end")
            assert sorted(labels) == sorted(rows[k] for k in set(sequence))
            counts.append(len(labels))
            assert not menu.curselection() and restore.cget("state") == "disabled"
            for kind in sequence:
                index = labels.index(rows[kind])
                menu.selection_clear(0, "end")
                menu.selection_set(index)
                menu.event_generate("<<ListboxSelect>>")
                expected = "normal" if kind == "valid" else "disabled"
                assert restore.cget("state") == expected
                root.update_idletasks()
                assert menu.curselection() == (index,) and menu.bbox(index)
                assert body.cget("state") == "disabled" and restore.cget("state") == expected
                text = body.get("1.0", "end-1c")
                if kind == "valid":
                    assert text.startswith(f"{blocked[second]} · {second.stem[:12]}\n")
                    assert "392 cells" in text and selected.name in text
                    assert "Unavailable" not in text and "Cannot restore" not in text
                    visible = (blocked[second], "392 cells")
                else:
                    assert text.startswith(f"Cannot restore this setup.\n{rows[kind]}\n")
                    assert blocked[second] not in text and "392 cells" not in text
                    visible = (rows[kind], "backup", "centerline_setups")
                for part in visible:
                    start = body.search(part, "1.0", stopindex="end")
                    assert start and body.bbox(start) and body.bbox(f"{start}+{len(part) - 1}c"), (kind, part)
                selections.append({"kind": kind, "label": labels[index], "enabled": expected == "normal",
                                   "preview_sha256": sha256(text.encode()).hexdigest()})

        _setup_dialog(root, app, "cancel", inspect_list=inspect)
        assert _edit_snapshot(folder) == before and _current_stamp(app.profile_store.path) == store
        assert app.status_text.get() == status and app._car_text() != app._car_baseline
        retained()

    # Sole renamed file: same valid bytes, no canonical filename to mask a
    # false "no setups" result. Garage must also protect this unknown source.
    assert not _edit_snapshot(folder)
    (parked / first.name).rename(renamed)
    assert _edit_snapshot(folder) == {renamed: originals[first]}
    exercise(("renamed",))
    _keep_dependency(root, app, selected, {}, damaged=renamed)
    retained()
    # Require both error rows to clear an enabled, genuinely valid selection.
    (parked / second.name).rename(second)
    with first.open("xb") as stream:
        assert stream.write(b"[]") == 2
    exercise(("valid", "renamed", "valid", "damaged"))
    assert counts == [1, 3]
    assert selections[0] == selections[2] and selections[1] == selections[3]
    renamed.rename(parked / first.name)
    second.rename(parked / second.name)
    assert _current_stamp(parked / first.name) == originals[first]
    assert _current_stamp(parked / second.name) == originals[second]
    print("UNAVAILABLE_REVIEW=" + json.dumps({
        "source_id": selected.profile_id, "renamed_file": renamed.name, "renamed_setup_id": first.stem,
        "valid_setup_id": second.stem, "damaged_file": first.name, "sole_rows": counts[0], "mixed_rows": counts[1],
        "selections": selections, "cancelled": len(counts), "backup_guidance": True, "dirty_preserved": True,
        "plots_preserved": True, "files_unchanged": True, "deletion_refused": True,
    }))


def _delete_pair(root, app, source, pair, before, evidence, retained, slots):
    from dataclasses import asdict

    from lapsim.ui.garage import CAR_INPUT_KEYS
    from lapsim.ui.presets import VehicleSetup

    store = app.profile_store
    selected, survivor, discard, clean = store.list_profiles()
    assert selected == source and survivor.name == "Untouched Prius"
    original = sha256(store.path.read_bytes()).hexdigest()
    name = "Replacement Prius"

    def check_changed():
        # The selected B still exists under its old ID, but its mass changed on disk.
        retained()
        stale = _blocked_comparison(app, "prius_2026_le", selected.profile_id, "car B", stale=True)
        retained()
        _review_reload(root, app, "cancel", "Changed", [selected.name])
        retained()
        assert _comparison_slots(app, "prius_2026_le", selected.profile_id) == stale["slots"]
        print("STALE_PLOT=" + json.dumps(stale, separators=(",", ":")))

    for action, final, options in (
        ("cancel", None, {}),
        ("cancel", None, {"name": survivor.name, "refusal": "already"}),
        ("save", "cancel", {"name": name}),
        ("discard", "cancel", {}),
        ("save", "cancel", {"name": name, "damage": "changed", "before_reset": check_changed}),
        ("discard", "cancel", {"damage": "malformed"}),
    ):
        _delete_choice(root, app, selected, action, final, **options)
        retained()
    folder = _dependency_folder()
    assert not _edit_snapshot(folder) and app._car_text() != app._car_baseline
    blocked = {}
    for label in ("First lap plan", "Second lap plan"):
        blocked[_save_dependency(root, app, selected, label, 392)] = label
        retained()
    _keep_dependency(root, app, selected, blocked, switch_to=survivor)
    retained()
    # Move only our own fixtures out of the scanned directory. A setup
    # appearing after the final confirmation opens must still veto deletion.
    parked = _delete_home() / "parked"
    parked.mkdir()
    originals = _edit_snapshot(folder)
    first, second = blocked
    for item in blocked:
        item.rename(parked / item.name)
    _review_unavailable(root, app, selected, parked, originals, blocked, retained)
    _keep_dependency(root, app, selected, {}, damaged=first)
    retained()
    first.rename(parked / "damaged")
    _delete_choice(root, app, selected, "discard", "cancel",
                   setup_change=lambda: (parked / first.name).rename(first))
    assert _edit_snapshot(folder) == {first: originals[first]}
    retained()
    first.rename(parked / first.name)
    assert not _edit_snapshot(folder)
    assert sha256(store.path.read_bytes()).hexdigest() == original
    slots["after_vetoes"] = _comparison_slots(app, "prius_2026_le", selected.profile_id)
    assert slots["after_vetoes"] == slots["reselected"]
    confirmations = {"save": _delete_choice(root, app, selected, "save", "delete", name=name)}
    assert not app._displayed_run_records and app._comparison_results is app.driver_playback is None
    assert app._evidence_window is None and not evidence.winfo_exists()
    profiles = store.list_profiles()
    copied, = (p for p in profiles if p.name == name)
    assert copied.profile_id != selected.profile_id
    assert copied.inputs == {k: float(v) for k, v in _garage_values().items()}
    assert app.profile_var.get() == app.profile_id_to_display[copied.profile_id]
    assert all(float(app.entry_by_key[k].get()) == copied.inputs[k] for k in CAR_INPUT_KEYS)
    assert len(profiles) == 4 and all(p in profiles for p in (survivor, discard, clean))
    slots["save"] = _blocked_comparison(app, "prius_2026_le", None, "car B")
    _select(app.compare_b_menu, app.profile_id_to_display[survivor.profile_id])
    _comparison_slots(app, "prius_2026_le", survivor.profile_id)
    runs = next(iter(before)).parent
    assert _edit_snapshot(runs) == before
    _show_setting(app, {}, "profile", app.profile_menu)
    _switch_profile(root, app, survivor.profile_id, None)
    step = app.entry_by_key["solver_step_m"]
    _fitted(step, "cell size", natural=False)
    _edit(step, "0.25")
    root.update()
    label = "Keep this setup"
    kept = _save_dependency(root, app, survivor, label, 785)
    saved = _edit_snapshot(folder)
    assert set(saved) == {kept}
    _edit(step, "1")
    root.update()

    def replace_setup():
        # Both files were genuinely saved, neither refers to the deletion
        # target. Even a readable, unrelated replacement requires review.
        kept.rename(parked / kept.name)
        (parked / second.name).rename(second)

    for target, dirty in ((discard, True), (clean, False)):
        _show_setting(app, {}, "profile", app.profile_menu)
        _switch_profile(root, app, target.profile_id, None)
        if dirty:
            _select(app.compare_a_menu, app.profile_id_to_display[target.profile_id])
            _comparison_slots(app, target.profile_id, survivor.profile_id)
            mass = app.entry_by_key["mass_kg"]
            _show_setting(app, {}, "mass", mass)
            _edit(mass, "1580.25")
            confirmations["discard"] = _delete_choice(root, app, target, "discard", "delete")
            slots["discard"] = _blocked_comparison(app, None, survivor.profile_id, "car A")
            _select(app.compare_a_menu, app.profile_id_to_display[copied.profile_id])
            _comparison_slots(app, copied.profile_id, survivor.profile_id)
        else:
            _select(app.compare_b_menu, app.profile_id_to_display[target.profile_id])
            _edit(step, "1e-")
            _comparison_slots(app, copied.profile_id, target.profile_id)
            _delete_choice(root, app, target, None, "cancel")
            _comparison_slots(app, copied.profile_id, target.profile_id)
            assert step.get() == "1e-"
            _delete_choice(root, app, target, None, "cancel", setup_change=lambda: kept.rename(parked / kept.name))
            assert not _edit_snapshot(folder)
            (parked / kept.name).rename(kept)
            assert _edit_snapshot(folder) == saved
            _delete_choice(root, app, target, None, "cancel", setup_change=replace_setup)
            assert _edit_snapshot(folder) == {second: originals[second]}
            second.rename(parked / second.name)
            (parked / kept.name).rename(kept)
            assert _edit_snapshot(folder) == saved
            confirmations["clean"] = _delete_choice(root, app, target, None, "delete")
            slots["clean"] = _comparison_slots(app, copied.profile_id, None)
            assert step.get() == "1e-"
            slots["unfinished_step"] = step.get()
            _edit(step, "1")
            _select(app.compare_b_menu, app.profile_id_to_display[survivor.profile_id])
            slots["final"] = _comparison_slots(app, copied.profile_id, survivor.profile_id)
        assert app.profile_var.get() == app.profile_id_to_display["prius_2026_le"]
        assert all(float(app.entry_by_key[k].get()) == getattr(VehicleSetup(), k) for k in CAR_INPUT_KEYS)
        assert _edit_snapshot(runs) == before
        assert _edit_snapshot(folder) == saved
    assert store.list_profiles() == (survivor, copied)
    print("SLOTS_SAVED=" + json.dumps(slots, separators=(",", ":")))
    print("DEPENDENCIES_SAVED=" + json.dumps({
        "source_id": source.profile_id, "count": len(blocked),
        "blocked": [{"setup_id": p.stem, "name": n} for p, n in blocked.items()],
        "retained": {"profile_id": survivor.profile_id, "setup_id": kept.stem, "name": label, "cells": 785},
        "stamp": saved[kept][1], "damaged_refused": True, "guarded_selection": True,
        "late_addition_refused": True, "late_removal_refused": True, "late_replacement_refused": True,
        "dirty_preserved": True, "plots_preserved": True, "unrelated_deleted": True,
    }))
    print("DELETE_PAIR=" + json.dumps({
        **pair, "source": asdict(source), "copy": asdict(copied), "survivor": asdict(survivor),
        "original_sha256": original, "profile_sha256": sha256(store.path.read_bytes()).hexdigest(),
        "stamps": {p.stem: stamp for p, (_, stamp) in before.items()}, "store_stamp": store.path.stat().st_mtime_ns,
        "discarded_id": discard.profile_id, "clean_id": clean.profile_id,
        "discard_profile": asdict(discard), "clean_profile": asdict(clean), "confirmations": confirmations,
        "invalid_refused": True, "duplicate_refused": True, "cancelled": True, "save_vetoed": True,
        "discard_vetoed": True, "changed_refused": True, "damaged_refused": True, "plots_preserved": True,
        "retired_on_delete": True, "copy_selected": True, "discard_deleted": True, "clean_vetoed": True,
        "clean_deleted": True, "factory_selected": True,
    }))


def _switch_reload(root, app):
    """Reopen exact bytes, then simulate a target changing in a disposable second store."""
    from dataclasses import asdict

    from lapsim.ui.garage import CAR_INPUT_KEYS

    store = app.profile_store.path.resolve(strict=True)
    assert store == Path.cwd().resolve() / "garage-reload/LapSim/car_profiles.json"
    original = store.read_bytes(), store.stat().st_mtime_ns
    source, copied = app.profile_store.list_profiles()
    for profile in (source, copied):
        _show_setting(app, {}, "profile", app.profile_menu)
        _switch_profile(root, app, profile.profile_id, None)
        assert all(float(app.entry_by_key[k].get()) == profile.inputs[k] for k in CAR_INPUT_KEYS)
    radius = app.entry_by_key["tire_radius_m"]
    _show_setting(app, {}, "radius", radius)
    _edit(radius, "3e-")
    _show_setting(app, {}, "profile", app.profile_menu)
    _switch_profile(root, app, source.profile_id, "cancel", name="Invalid radius", refusal="radius")
    assert radius.get() == "3e-" and app.profile_display_to_id[app.profile_var.get()] == copied.profile_id
    _switch_profile(root, app, source.profile_id, "discard")
    assert all(float(app.entry_by_key[k].get()) == source.inputs[k] for k in CAR_INPUT_KEYS)
    assert (store.read_bytes(), store.stat().st_mtime_ns) == original

    mass = app.entry_by_key["mass_kg"]
    _show_setting(app, {}, "mass", mass)
    _edit(mass, "1510.000")
    _show_setting(app, {}, "profile", app.profile_menu)
    data = json.loads(original[0])
    assert data["profiles"][1] == asdict(copied)
    data["profiles"][1]["inputs"]["mass_kg"] += 1.0
    changed = (json.dumps(data, indent=2) + "\n").encode()

    def change_target():
        assert store.read_bytes() == original[0]
        store.write_bytes(changed)
        same, different = app.profile_store.list_profiles()
        assert same == source and different.profile_id == copied.profile_id and different.inputs != copied.inputs

    _switch_profile(root, app, copied.profile_id, "cancel", change=change_target, refusal="changed")
    assert mass.get() == "1510.000" and store.read_bytes() == changed
    print("SWITCH_RELOAD=" + json.dumps({
        "source": asdict(source), "copy": asdict(copied), "profile_sha256": sha256(original[0]).hexdigest(),
        "reloaded_fields": len(CAR_INPUT_KEYS), "invalid_refused": True, "invalid_cancelled": True,
        "discarded": True, "changed_target_refused": True,
    }))


def _delete_home():
    """Allow only the fresh supervisor's synthetic Garage and run directory."""
    home = Path.cwd().resolve(strict=True)
    assert home.name.startswith("lapsim-delete-")
    _check_garage_environment(home)
    return home


def _check_garage_environment(home):
    for key, child in (("HOME", ""), ("USERPROFILE", ""), ("LOCALAPPDATA", "local"),
                       ("XDG_DATA_HOME", "xdg"), ("MPLCONFIGDIR", "mpl")):
        folder = Path(os.environ[key])
        assert folder == folder.resolve() == home / child and folder.is_absolute()


def _current_home():
    home = Path.cwd().resolve(strict=True)
    assert home.name.startswith("lapsim-current-")
    _check_garage_environment(home)
    return home


def _current_stamp(path):
    assert path.resolve() == path and not path.is_symlink()
    assert not list(path.parent.glob(".car_profiles_*.tmp"))
    if not path.exists():
        return None
    assert path.is_file() and path.stat().st_nlink == 1
    return path.read_bytes(), path.stat().st_mtime_ns


def _current_prompt(root, app, name, *, cancel=False, error=None, change=None, unconfirmed=False):
    """Answer the actual askstring while it owns the grab. An invalid car must not ask."""
    import tkinter as tk

    button = app.save_profile_button
    _show_setting(app, {}, "save", button)
    assert button.cget("state") == "normal" and button.cget("text") == "Save current"
    path = app.profile_store.path
    previous = app.status_text.get()
    signature, profiles = app._run_input_signature(), app.saved_profiles.copy()
    expected = _current_stamp(path)
    replies, failures = [], []
    action = "Cancel" if cancel else "OK"

    def prompts():
        return [w for w in root.winfo_children() if isinstance(w, tk.Toplevel) and w.title() == "Save car profile"]

    def answer():
        nonlocal pending, expected
        try:
            if time.monotonic() >= limit:
                raise TimeoutError("Save current name prompt did not map and fit")
            windows = prompts()
            if windows:
                dialog, = windows
                assert name is not None
                if dialog.winfo_viewable() and dialog.grab_current() is dialog:
                    entry, = (w for w in _descendants(dialog) if isinstance(w, tk.Entry))
                    buttons = {w.cget("text"): w for w in _descendants(dialog) if isinstance(w, tk.Button)}
                    assert set(buttons) == {"OK", "Cancel"}
                    widgets = (entry, *buttons.values())
                    if all(w.winfo_viewable() and w.winfo_width() >= w.winfo_reqwidth()
                           and w.winfo_height() >= w.winfo_reqheight() for w in widgets):
                        for widget in widgets:
                            _fitted(widget, "Save current name prompt")
                            assert widget.cget("state") == "normal"
                        assert app._run_input_signature() == signature and _current_stamp(path) == expected
                        _edit(entry, name)
                        if change is not None:
                            change()
                            expected = _current_stamp(path)
                        buttons[action].invoke()
                        replies.append(action)
                        return
            pending = root.after(15, answer)
        except (AssertionError, AttributeError, KeyError, OSError, ValueError, tk.TclError) as exc:
            failures.append(exc)
            for dialog in prompts():
                dialog.tk.call(dialog.protocol("WM_DELETE_WINDOW"))

    limit = time.monotonic() + 5
    pending = root.after(15, answer)
    try:
        button.invoke()
    finally:
        root.after_cancel(pending)
    root.update()
    assert not failures and not prompts() and replies == ([] if name is None else [action]), (failures, replies)
    assert not app._closed and not app.run_in_progress and app._lap_job is None
    status = app.status_text.get()
    assert app.status_label.cget("text") == status
    if unconfirmed:
        assert error is None and not cancel
        assert app._run_input_signature() == signature and app.saved_profiles == profiles
        _fitted(app.status_label, "Unconfirmed Garage copy")
        assert status == "Garage save: Copy unconfirmed. Choose Review saved cars.", status
        if name is None:
            assert status == previous and _current_stamp(path) == expected
        else:
            assert status != previous and _current_stamp(path) != expected
    elif error is not None or cancel:
        assert app._run_input_signature() == signature and app.saved_profiles == profiles
        assert _current_stamp(path) == expected
        if cancel:
            assert status == previous
        else:
            _fitted(app.status_label, "Garage save refusal")
            assert error is not None and status != previous, status
            assert status.startswith("Garage save: ") and error.casefold() in status.casefold(), status
    else:
        assert status == "Saved a new car profile.", status
        assert app.profile_var.get() == f"Saved: {name}" and app._car_baseline == app._car_text()
        assert len(app.saved_profiles) == len(profiles) + 1 and _current_stamp(path) != expected
    return status


def _current_lap(root, app, runs, profile):
    """Keep a real saved result visible during subsequent refused Garage writes."""
    from dataclasses import asdict

    from lapsim.experiments import RunRecord
    from lapsim.ui.course_catalog import COURSE_OPTIONS, SYNTHETIC_DEMO_COURSE_ID

    _show_setting(app, {}, "course", app.course_menu)
    _select(app.course_menu, next(c.label for c in COURSE_OPTIONS if c.course_id == SYNTHETIC_DEMO_COURSE_ID))
    for key, raw in (("torque_request_percent", "80"), ("road_grip_percent", "100")):
        entry = app.entry_by_key[key]
        _show_setting(app, {}, key, entry)
        _edit(entry, raw)
    _edit(app.entry_by_key["solver_step_m"], "1")
    root.update()
    assert app.cell_count_text.get() == "Centerline grid: 392 cells" and not _edit_snapshot(runs)
    app.run_button.invoke()
    job = app._lap_job
    assert job is not None and job.kind == "single" and app.run_in_progress

    def observe():
        if app.run_in_progress:
            root.after(20, observe)
        else:
            root.quit()

    root.after(20, observe)
    root.mainloop()
    assert not job.worker.is_alive() and job.terminal[2] is None
    assert app._lap_job is None and not app.run_in_progress and app.result_queue.empty()
    app.tab_buttons["Analysis"].invoke()
    root.update()
    result, playback, receipt = app._last_result, app.driver_playback, app._displayed_save_receipt
    assert result.completed and playback is not None and receipt is not None
    assert receipt.path == runs / f"{receipt.run_id}.json"
    snapshot = _edit_snapshot(runs)
    assert set(snapshot) == {receipt.path}
    raw, _ = snapshot[receipt.path]
    assert len(raw) == receipt.byte_count and sha256(raw).hexdigest() == receipt.file_sha256
    record = RunRecord.load(receipt.path).to_dict()
    assert record["run_id"] == receipt.run_id and record["settings"]["profile_id"] == profile.profile_id
    assert record["settings"]["track"]["id"] == SYNTHETIC_DEMO_COURSE_ID
    assert record["settings"]["solver"]["requested_maximum_cell_length_m"] == 1.0
    assert record["settings"]["driver"]["torque_request_fraction"] == 0.8
    assert record["settings"]["conditions"]["road_grip_multiplier"] == 1.0
    assert record["configuration"]["user_overrides"] == asdict(profile.setup(0.8))
    assert record["telemetry"]["sample_count"] == 392 and record["result"]["completed_laps"] == 1

    def traces():
        return [(line.get_label(), line.get_xydata().tobytes()) for line in app.speed_ax.lines]

    shown = traces()
    assert shown and any(len(line.get_xdata()) == 392 for line in app.speed_ax.lines)

    def retained():
        assert app._last_result is result and app.driver_playback is playback
        assert app._displayed_save_receipt is receipt and app._displayed_run_records == (("Lap result", receipt.run_id),)
        assert app.canvas_widget.winfo_viewable() and traces() == shown and _edit_snapshot(runs) == snapshot

    retained()
    return {
        "path": str(receipt.path), "run_id": receipt.run_id, "file_sha256": receipt.file_sha256,
        "byte_count": receipt.byte_count, "mass_kg": profile.inputs["mass_kg"],
        "lap_s": result.lap_times_s[0], "kwh": result.pack_energy_kwh,
    }, retained


_PORTABLE_ID = "imported:practice_circle@r1"
_PORTABLE_NAME = "Circle 128"


def _portable_circle():
    """The practice-circle fixture, also available in the installed-only probe."""
    from math import pi

    from lapsim.courses.course_bundle import CourseBundle, course_geometry_sha256
    from lapsim.courses.spatial_track import SpatialTrack
    from lapsim.courses.track import Curve, Track

    track = SpatialTrack.from_track(
        Track.from_segments([Curve(radius_m=10.0, span_rad=2 * pi)]), maximum_cell_length_m=2.0,
    )
    assert track.cell_count == 32
    return CourseBundle.from_dict({
        "schema_version": 1, "course_id": "practice_circle", "revision": "r1", "label": "Practice circle",
        "description": "Synthetic import exercise for course provenance.", "source_kind": "synthetic",
        "provenance": {"source_name": "Analytic circle", "source_sha256": None,
                       "processing_method": "Exact circular arcs", "review_note": "No measured course or boundaries"},
        "coordinate_frame": {"type": "local_cartesian_right_handed_xy", "units": "m", "origin": "Start",
                             "x_axis": "east", "y_axis": "north"},
        "travel_direction": "counterclockwise", "boundary_status": "absent",
        "ai_defaults": {"width_source": "assumed_uniform", "half_width_m": 2.5, "vehicle_width_m": 1.8,
                        "safety_margin_m": 0.2},
        "geometry": {"model": "piecewise_constant_curvature_arcs", "closed": True,
                     "distance_m": list(track.distance_m), "x_m": list(track.x_m), "y_m": list(track.y_m),
                     "curvature_per_m": list(track.curvature_per_m)},
        "geometry_sha256": course_geometry_sha256(track),
    })


def _circle_lap(root, app, profile, runs, setup_path, loaded_digest):
    from dataclasses import asdict
    from math import cos, sin

    def fingerprint(value):
        return sha256((json.dumps(value, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()).hexdigest()

    document = json.loads(setup_path.read_bytes())
    setup = document["setup"]
    assert document["name"] == _PORTABLE_NAME and fingerprint(document) == setup_path.stem
    assert setup["profile_id"] == profile.profile_id and setup["saved_car_sha256"] == fingerprint(asdict(profile))
    fields = {key: repr(value) for key, value in profile.inputs.items()}
    fields.update(solver_step_m="0.5", torque_request_percent="80", road_grip_percent="100")
    assert {k: v.get() for k, v in app.inputs.items()} == setup["inputs"] == fields
    assert app.course_spec.course_id == setup["course_id"] == _PORTABLE_ID
    assert app.profile_var.get() == app.profile_id_to_display[profile.profile_id]
    assert app.cell_count_text.get() == "Centerline grid: 128 cells" and setup["cells"] == 128
    assert app._car_text() == app._car_baseline
    lap, record, receipt = _run_restored_lap(root, app, runs)
    settings, trace = record["settings"], record["telemetry"]
    assert record["run_id"] == receipt.run_id and record["configuration"]["selected_profile_id"] == profile.profile_id
    assert record["configuration"]["user_overrides"] == asdict(profile.setup(0.8))
    assert settings["profile_id"] == profile.profile_id and settings["track"]["id"] == _PORTABLE_ID
    assert settings["solver"]["requested_maximum_cell_length_m"] == 0.5
    assert settings["driver"]["torque_request_fraction"] == 0.8 and settings["conditions"]["road_grip_multiplier"] == 1
    assert trace["sample_count"] == settings["track"]["cell_count"] == 128 and len(trace["channels"]) == 198
    assert len(trace["sample_time_s"]) == len(trace["sample_distance_m"]) == 128
    assert all(len(c["values"]) == 128 for c in trace["channels"].values())
    source = dict(settings["track"]["source_course"])
    assert source == json.loads(app.course_source_json) and source["selected_course_id"] == _PORTABLE_ID
    assert source.pop("loaded_bundle_file_sha256") == loaded_digest
    assert fingerprint(source) == setup["course_sha256"]
    bundle = app.imported_courses[_PORTABLE_ID]
    assert source["bundle_sha256"] == bundle.bundle_sha256
    assert source["source_geometry_sha256"] == bundle.geometry_sha256
    grid = settings["track"]["geometry"]
    assert _draft_hash(grid) == settings["track"]["geometry_sha256"] == setup["grid_sha256"] != bundle.geometry_sha256
    assert grid["closed"] is True and grid["curvature_per_m"] == [0.1] * 128
    assert len(grid["distance_m"]) == 129 and grid["distance_m"][::4] == list(bundle.track.distance_m)
    for s, x, y in zip(grid["distance_m"], grid["x_m"], grid["y_m"], strict=True):
        assert abs(x - 10 * sin(s / 10)) < 1e-12 and abs(y - 10 * (1 - cos(s / 10))) < 1e-12
    # Independent original-model circle, using the ordinary replay tolerances.
    for key, value, tolerance in (
        ("lap_s", 6.517317272441512, 0.01), ("kwh", 0.01007591763603805, 1e-5),
        ("final_soc", 0.999702363686707, 1e-5), ("start_mps", 9.65375304222107, 0.01),
        ("end_mps", 9.640796149529187, 0.01), ("peak_mps", 9.640796149529187, 0.01),
        ("distance_m", 62.83185307179587, 1e-8),
    ):
        assert abs(lap[key] - value) <= tolerance, (key, lap[key], value)
    return lap, record, receipt


def _circle_write(root, app, profile, runs, fill):
    """Exercise the actual post-picker import handler, without automating a native picker."""
    home = _current_home()
    store = app.profile_store.path
    folder = store.parent / "centerline_setups"
    courses = runs.parent / "courses"
    assert not _edit_snapshot(folder) and not _edit_snapshot(courses) and not _edit_snapshot(runs)
    assert courses.resolve() == courses and folder.resolve() == folder
    garage = _current_stamp(store)
    circle = _portable_circle()
    source = home / "original-circle.json"
    raw = (json.dumps(circle.to_dict(), indent=1, sort_keys=True) + "\n").encode()
    with source.open("xb") as stream:
        assert stream.write(raw) == len(raw)
    original = _current_stamp(source)
    app._import_course_bundle(source)
    root.update()
    local = courses / (circle.bundle_sha256 + ".json")
    copied = _edit_snapshot(courses)
    assert set(copied) == {local} and json.loads(copied[local][0]) == json.loads(raw) == circle.to_dict()
    incoming, portable = sha256(raw).hexdigest(), sha256(copied[local][0]).hexdigest()
    assert len({incoming, portable, circle.bundle_sha256}) == 3
    fill({"solver_step_m": "0.5", "torque_request_percent": "80", "road_grip_percent": "100"})
    _setup_dialog(root, app, "save", circle=True)
    saved = _edit_snapshot(folder)
    setup, = saved
    lap, record, receipt = _circle_lap(root, app, profile, runs, setup, incoming)
    assert _current_stamp(store) == garage and _edit_snapshot(folder) == saved
    assert _edit_snapshot(courses) == copied and _current_stamp(source) == original
    # Keep this record separate so the existing 392-cell control still starts
    # with an empty run folder and must publish a new file.
    first = home / "first-circle-lap.json"
    assert not first.exists()
    receipt.path.rename(first)
    assert sha256(first.read_bytes()).hexdigest() == lap["file_sha256"]
    source.rename(home / "trusted-circle.json")
    assert not source.exists() and _current_stamp(home / "trusted-circle.json") == original
    return {
        "profile_id": profile.profile_id, "course_id": _PORTABLE_ID, "setup_id": setup.stem,
        "manifest": circle.to_dict(), "bundle_sha256": circle.bundle_sha256,
        "source_geometry_sha256": circle.geometry_sha256, "original_sha256": incoming, "copy_sha256": portable,
        "grid_sha256": record["settings"]["track"]["geometry_sha256"],
        "grid": record["settings"]["track"]["geometry"],
        "original": lap,
    }


def _circle_refusals(root, app, profile, runs, proof, retained):
    from lapsim.courses.course_bundle import CourseBundle

    home = _current_home()
    backup = home / "trusted-circle.json"
    store = app.profile_store.path
    folder = store.parent / "centerline_setups"
    setups = _edit_snapshot(folder)
    local = runs.parent / "courses" / (proof["bundle_sha256"] + ".json")
    copy, garage, trusted = _current_stamp(local), _current_stamp(store), _current_stamp(backup)
    assert copy and garage and trusted and sha256(trusted[0]).hexdigest() == proof["original_sha256"]
    assert sha256(copy[0]).hexdigest() == proof["copy_sha256"]
    other = CourseBundle.from_dict({**proof["manifest"], "description": "Different practice circle"})
    alternate = other.save(home / "competing.json")
    changed = _current_stamp(alternate)
    assert changed and other.bundle_sha256 != proof["bundle_sha256"]
    messages = {}

    def refuse_import(path, key, text):
        signature = app._run_input_signature()
        prior = _edit_snapshot(local.parent)
        try:
            app._import_course_bundle(path)
        except ValueError as error:
            assert text in str(error)
            messages[key] = str(error)
        else:
            raise AssertionError(f"Unexpected successful import: {key}")
        root.update()
        assert _edit_snapshot(local.parent) == prior and _edit_snapshot(folder) == setups
        assert app._run_input_signature() == signature and _current_stamp(store) == garage
        retained()

    refuse_import(alternate, "conflict", "new revision")
    preview = _setup_dialog(root, app, "cancel", circle=True)
    retained()
    # Substitute only our own profile after the genuine preview was displayed.
    parked_car = home / "parked-car.json"
    altered = json.loads(garage[0])
    car, = (row for row in altered["profiles"] if row["profile_id"] == profile.profile_id)
    car["inputs"]["mass_kg"] += 1
    replacement = home / "changed-car.json"
    with replacement.open("xb") as stream:
        stream.write(json.dumps(altered).encode())
    different = _current_stamp(replacement)

    def change_car():
        store.rename(parked_car)
        replacement.rename(store)

    assert _setup_dialog(root, app, "changed_source", circle=True, intervene=change_car) == preview
    messages["car"] = app.status_text.get()
    assert _current_stamp(store) == different and _edit_snapshot(folder) == setups
    retained()
    store.rename(replacement)
    parked_car.rename(store)
    assert _current_stamp(store) == garage

    sibling = local.with_name(other.bundle_sha256 + ".json")
    assert not sibling.exists()
    assert _setup_dialog(
        root, app, "ambiguous_course", circle=True, intervene=lambda: alternate.rename(sibling),
    ) == preview
    messages["ambiguous"] = app.status_text.get()
    assert _edit_snapshot(local.parent) == {local: copy, sibling: changed}
    assert _edit_snapshot(folder) == setups and _current_stamp(store) == garage
    retained()
    sibling.rename(alternate)
    assert _edit_snapshot(local.parent) == {local: copy} and _current_stamp(alternate) == changed

    def change_course():
        local.rename(home / "prior-copy.json")
        alternate.rename(local)

    assert _setup_dialog(root, app, "changed_course", circle=True, intervene=change_course) == preview
    messages["course"] = app.status_text.get()
    assert _current_stamp(local) == changed and _edit_snapshot(folder) == setups
    retained()
    refuse_import(backup, "reimport", "The imported course has changed")
    assert _current_stamp(local) == changed and _current_stamp(backup) == trusted
    # Only the fixture operator moves the offending copy aside. No automatic repair.
    local.rename(alternate)
    assert not local.exists()
    prior_course = app.course_var.get()
    app._import_course_bundle(backup)
    root.update()
    assert app.course_spec.course_id == _PORTABLE_ID
    restored = _current_stamp(local)
    assert restored and restored[0] == copy[0] and _current_stamp(home / "prior-copy.json") == copy
    assert _current_stamp(alternate) == changed and _current_stamp(backup) == trusted
    assert _current_stamp(store) == garage and _edit_snapshot(folder) == setups
    _show_setting(app, {}, "course", app.course_menu)
    _select(app.course_menu, prior_course)
    root.update()
    assert app.course_var.get() == prior_course
    print("CIRCLE_WRITE=" + json.dumps({
        **proof, "notices": messages, "changed_sha256": sha256(changed[0]).hexdigest(),
        "changed_bundle_sha256": other.bundle_sha256, "cancelled": True, "prior_preserved": True,
        "ambiguous_preserved": True, "changed_copy_preserved": True, "explicit_recovery": True,
    }))


def _circle_reopen(root, app, profile, runs):
    from lapsim.desktop import _retained_lap_report
    from lapsim.experiments import RunRecord

    home = _current_home()
    assert not (home / "original-circle.json").exists()
    store = app.profile_store.path
    folder = store.parent / "centerline_setups"
    setups, garage = _edit_snapshot(folder), _current_stamp(store)
    setup, = setups
    courses = _edit_snapshot(runs.parent / "courses")
    local, = courses
    digest = sha256(courses[local][0]).hexdigest()
    bundle = app.imported_courses[_PORTABLE_ID]
    assert local.stem == bundle.bundle_sha256 and bundle.source_file_sha256 == digest
    first = home / "first-circle-lap.json"
    previous = RunRecord.load(first).to_dict()
    _setup_dialog(root, app, "restore", circle=True)
    lap, record, receipt = _circle_lap(root, app, profile, runs, setup, digest)
    assert previous["telemetry"] == record["telemetry"] and previous["result"] == record["result"]
    old = dict(previous["settings"]["track"]["source_course"])
    new = dict(record["settings"]["track"]["source_course"])
    assert old.pop("loaded_bundle_file_sha256") == sha256((home / "trusted-circle.json").read_bytes()).hexdigest()
    assert new.pop("loaded_bundle_file_sha256") == digest and old == new
    snapshot = _edit_snapshot(runs)
    report = _retained_lap_report(receipt.path, receipt.run_id, receipt.file_sha256, expected_bytes=receipt.byte_count)
    assert report["status"] == "passed" and report["record_unchanged"] is True
    assert report["file_sha256"] == receipt.file_sha256 and report["run_id"] == receipt.run_id
    replay = report["replay"]
    assert replay["replay_completed"] and replay["model_agreement"] and not replay["mismatch_reasons"]
    assert replay["recorded_sample_count"] == replay["replayed_sample_count"] == 128
    assert replay["run_id"] == receipt.run_id != previous["run_id"]
    assert report["source_runtime_match"] is (not replay["provenance_warnings"])
    metrics = replay["metrics"]
    assert len(metrics) == 17 and all(m["passed"] and 0 <= m["maximum_absolute_error"] <= m["tolerance"]
                                      for m in metrics)
    assert _edit_snapshot(runs) == snapshot and _edit_snapshot(local.parent) == courses
    assert _edit_snapshot(folder) == setups and _current_stamp(store) == garage
    print("CIRCLE_REOPEN=" + json.dumps({
        "restored": lap, "original_absent": True, "telemetry_identical": True, "replay": {
            "run_id": replay["run_id"], "samples": replay["replayed_sample_count"], "metrics": len(metrics),
            "max_errors": {m["name"]: m["maximum_absolute_error"] for m in metrics},
            "tolerances": {m["name"]: m["tolerance"] for m in metrics},
            "source_runtime_match": report["source_runtime_match"],
        },
    }))


def _current_saves(root, app, mode):
    """Three real desktop launches, deliberately sequential under the same supervisor."""
    from dataclasses import asdict, replace

    from lapsim.experiments import default_run_directory
    from lapsim.ui.garage import CAR_INPUT_KEYS, ProfileStore
    from lapsim.ui.presets import VehicleSetup

    home = _current_home()
    path = app.profile_store.path
    runs = default_run_directory()
    assert path == path.resolve() == home / "local/LapSim/car_profiles.json"
    assert runs == runs.resolve() == home / ("local" if os.name == "nt" else "xdg") / "LapSim/runs"
    assert not app._profile_store_blocked and len(CAR_INPUT_KEYS) == 7
    prior = app.profile_store.list_profiles()
    assert app.saved_profiles == {p.profile_id: p for p in prior}
    stock = VehicleSetup()
    loaded = replace(stock, mass_kg=stock.mass_kg + 75)
    first_values = _garage_values()
    names = ("Current precision", "Current +75 kg", "Other writer")
    setups = (VehicleSetup(**{k: float(v) for k, v in first_values.items()}), loaded, stock)
    entries = app.entry_by_key

    def fill(values):
        for key, value in values.items():
            widget = entries[key]
            if key == "solver_step_m":
                _fitted(widget, key, natural=False)
            else:
                _show_setting(app, {}, key, widget)
            _edit(widget, value)
        root.update()

    def selected(profile):
        assert app.profile_var.get() == app.profile_id_to_display[profile.profile_id]
        assert {key: float(entries[key].get()) for key in CAR_INPUT_KEYS} == profile.inputs

    def emit(**fields):
        profiles = app.profile_store.list_profiles()
        assert all(p.name == names[i] and p.setup() == setups[i] for i, p in enumerate(profiles))
        state = _current_stamp(path)
        assert state is not None
        print("CURRENT=" + json.dumps({
            "profiles": [asdict(p) for p in profiles], "digest": sha256(state[0]).hexdigest(),
            "stamp": state[1], **fields,
        }))

    if mode == "--garage-current-first":
        assert not prior and _current_stamp(path) is None and not _edit_snapshot(runs)
        unfinished = {"solver_step_m": "1e-", "torque_request_percent": "8e-"}
        fill({**first_values, **unfinished, "tire_radius_m": "3e-"})
        radius = _current_prompt(root, app, None, error="radius")
        assert "positive" in radius and entries["tire_radius_m"].get() == "3e-"
        fill({"tire_radius_m": first_values["tire_radius_m"]})
        _current_prompt(root, app, names[0], cancel=True)
        assert not path.exists() and {k: entries[k].get() for k in CAR_INPUT_KEYS} == first_values
        _current_prompt(root, app, names[0])
        first, = app.profile_store.list_profiles()
        selected(first)
        assert all(entries[k].get() == value for k, value in unfinished.items())
        assert not _edit_snapshot(runs)
        emit(unfinished=unfinished, radius=radius)
        return

    for i, profile in enumerate(prior):
        assert profile.name == names[i] and profile.setup() == setups[i]
        _show_setting(app, {}, "profile", app.profile_menu)
        _switch_profile(root, app, profile.profile_id, None)
        selected(profile)
    if mode == "--garage-current-reopen":
        assert len(prior) == 3
        _circle_reopen(root, app, prior[1], runs)
        emit(reloaded_fields=len(CAR_INPUT_KEYS))
        return

    assert mode == "--garage-current-second" and len(prior) == 1 and not _edit_snapshot(runs)
    fill({k: repr(getattr(loaded, k)) for k in CAR_INPUT_KEYS})
    # A second file handle in this process holds the real lock only for
    # this attempt. The two successful Save current actions use distinct apps.
    other = ProfileStore(path)
    with other._writer_guard():
        busy = _current_prompt(root, app, names[1], error="Garage is busy")
    _current_prompt(root, app, names[1])
    first, second = other.list_profiles()
    assert first == prior[0] and second.setup() == loaded and first.profile_id != second.profile_id
    selected(second)
    circle = _circle_write(root, app, second, runs, fill)
    lap, retained = _current_lap(root, app, runs, second)
    original = path.read_bytes()
    _current_prompt(root, app, "Cancelled", cancel=True)
    retained()
    duplicate = _current_prompt(root, app, first.name, error="already")
    retained()

    def substitute(raw):
        assert _current_stamp(path) is not None and path.read_bytes() == original
        path.write_bytes(raw)
        assert path.read_bytes() == raw

    def change_selected():
        data = json.loads(original)
        data["profiles"][1]["inputs"]["mass_kg"] += 1.0
        substitute((json.dumps(data, indent=2) + "\n").encode())
        same, changed = other.list_profiles()
        assert same == first and changed.profile_id == second.profile_id and changed != second

    messages = {"busy": busy, "duplicate": duplicate}
    for key, change, reason in (
        ("changed", change_selected, "changed on disk"),
        ("malformed", lambda: substitute(b"[]"), "Cannot read the saved profiles"),
    ):
        messages[key] = _current_prompt(root, app, "Stale copy", error=reason, change=change)
        retained()
        # Refusal verified the injected bytes and stamp through dialog exit.
        # Restore only this test's disposable file before the next attempt.
        path.write_bytes(original)
        assert other.list_profiles() == (first, second)

    messages["external"] = _current_prompt(
        root, app, "Late copy", error="changed on disk", change=lambda: other.save(names[2], stock),
    )
    retained()
    selected(second)
    previous, saved, external = other.list_profiles()
    assert previous == first and saved == second and external.setup() == stock
    assert app.saved_profiles == {p.profile_id: p for p in (first, second)}
    _circle_refusals(root, app, second, runs, circle, retained)
    emit(lap=lap, messages=messages, second_sha256=sha256(original).hexdigest())


def _review_home():
    home = Path.cwd().resolve(strict=True)
    assert home.name.startswith("lapsim-review-")
    _check_garage_environment(home)
    return home


def _review_reload(root, app, case, heading=None, names=(), intervene=None):
    """Use the mapped review dialog. Never accept a preview of different bytes."""
    import tkinter as tk

    button = app.reload_profile_button
    _show_setting(app, {}, "review", button)
    assert button.cget("text") == "Review saved cars…" and button.cget("state") == "normal"
    path = app.profile_store.path
    stamp = _current_stamp(path)
    inputs, baseline = app._run_input_signature(), app._car_baseline
    previous, profiles = app.status_text.get(), app.saved_profiles.copy()
    recovering = case in ("recover", "recover_cancel")
    accept = "Select saved copy" if recovering else "Reload list"
    action = "Cancel" if case in ("cancel", "recover_cancel") else accept
    replies, errors = [], []

    def dialogs():
        return [w for w in root.winfo_children()
                if isinstance(w, tk.Toplevel) and w.title() == "Review saved cars"]

    def dismiss():
        for dialog in dialogs():
            if not errors:
                errors.append("Garage review did not close after the requested action")
            dialog.tk.call(dialog.protocol("WM_DELETE_WINDOW"))

    def answer():
        nonlocal pending, stamp
        try:
            if time.monotonic() >= limit:
                raise TimeoutError("Garage review did not map and fit")
            windows = dialogs()
            if windows:
                dialog, = windows
                assert case != "damaged"
                if dialog.winfo_viewable() and dialog.grab_current() is dialog:
                    body, = (w for w in _descendants(dialog) if isinstance(w, tk.Text))
                    buttons = {w.cget("text"): w for w in _descendants(dialog) if isinstance(w, tk.Button)}
                    assert {accept, "Cancel"} <= buttons.keys()
                    if (body.winfo_viewable() and min(body.winfo_width(), body.winfo_height()) > 1
                            and all(w.winfo_viewable() and w.winfo_width() >= w.winfo_reqwidth()
                                    and w.winfo_height() >= w.winfo_reqheight() for w in buttons.values())):
                        _fitted(body, "Garage changes", natural=False)
                        assert body.cget("state") == "disabled"
                        for label in (accept, "Cancel"):
                            _fitted(buttons[label], label)
                            assert buttons[label].cget("state") == "normal"
                        text = body.get("1.0", "end-1c")
                        assert heading and all(f"{heading}: {n!r}" in text for n in names), text
                        if recovering:
                            assert text.startswith(f"Recover saved copy: {names[0]!r}"), text
                        if case in ("changed", "removed", "replaced"):
                            slot = "A" if case == "removed" else "B"
                            if case == "replaced":
                                assert f"Added: {names[0]!r}" in text
                            assert f"Choose comparison car {slot} again" in text and "unsaved Prius draft" in text
                            if case == "changed":
                                key = app.profile_display_to_id[app.profile_var.get()]
                                prior = profiles[key].inputs["mass_kg"]
                                assert f"{prior} → {prior + 1.0} kg" in text
                        assert app._run_input_signature() == inputs and app._car_baseline == baseline
                        assert app.saved_profiles == profiles and _current_stamp(path) == stamp
                        if intervene is not None:
                            intervene()
                            updated = _current_stamp(path)
                            assert updated != stamp
                            stamp = updated
                        replies.append({"heading": heading, "names": names, "action": action})
                        buttons[action].invoke()
                        return
            pending = root.after(15, answer)
        except (AssertionError, AttributeError, KeyError, OSError, ValueError, tk.TclError) as exc:
            errors.append(exc)
            dismiss()

    limit = time.monotonic() + 5
    pending = root.after(15, answer)
    guard = root.after(5500, dismiss)
    try:
        button.invoke()
    finally:
        root.after_cancel(pending)
        root.after_cancel(guard)
    root.update()
    assert not errors and not dialogs() and len(replies) == int(case != "damaged"), (case, errors, replies)
    assert not app._closed and app._lap_job is None and not app.run_in_progress
    assert _current_stamp(path) == stamp
    status = app.status_text.get()
    assert app.status_label.cget("text") == status and button.cget("state") == "normal"
    if case not in ("changed", "removed", "replaced", "recover"):
        assert app._run_input_signature() == inputs and app._car_baseline == baseline
    if case in ("damaged", "cancel", "stale", "recover_cancel"):
        assert app.saved_profiles == profiles
        if case in ("cancel", "recover_cancel"):
            assert status == previous
        else:
            assert status.startswith("Garage reload:") and status != previous, status
            if case == "stale":
                assert "changed" in status.casefold(), status
    else:
        assert status.startswith("Garage reloaded"), status
        if recovering:
            assert status == "Garage reloaded. Saved copy selected.", status
        assert app.saved_profiles == {p.profile_id: p for p in app.profile_store.list_profiles()}
    if case != "cancel":
        _fitted(app.status_label, "Garage reload feedback")
    return status, replies[0] if replies else None


def _setup_grid_observations():
    """Fingerprint both built-in synthetic grids without starting another lap."""
    from itertools import pairwise

    from lapsim.courses.course_bundle import course_geometry_sha256
    from lapsim.ui import centerline_setup as setup
    from lapsim.ui.course_catalog import (
        COURSE_OPTIONS,
        SYNTHETIC_DEMO_COURSE_ID,
        SYNTHETIC_FSAE_COURSE_ID,
        course_source_metadata,
        load_course,
        solver_track_for_course,
    )

    # One representative inside each distinct subdivision interval up to the
    # 5,000-cell cap. Near-identical lengths have different binary breakpoints.
    demo = (
        1.0, 0.49802047260183796, 0.4960409453036582, 0.4960409453036511,
        0.3730204726518273, 0.25, 0.24901023632591543, 0.2480204726518291,
        0.24802047265182556, 0.20734356965924758, 0.16666666666666902, 0.16600682421727694,
        0.16534698176788606, 0.1653469817678837, 0.14517349088394302, 0.12500000000000175,
        0.12450511816295771, 0.12401023632591456, 0.12401023632591278, 0.11200511816295736,
        0.10000000000000141, 0.09960409453036617, 0.09920818906073164, 0.09920818906073021,
        0.0912707611970326, 0.08333333333333451, 0.08300341210863847, 0.08267349088394303,
        0.08267349088394185, 0.07705103115625736, 0.07142857142857244, 0.0711457818074044,
        0.07086299218623689, 0.07086299218623587, 0.06668149609311856, 0.06250000000000087,
        0.06225255908147886, 0.06200511816295728, 0.06200511816295639, 0.058780336859256536,
        0.05555555555555634, 0.05533560807242565, 0.05511566058929535, 0.05511566058929457,
        0.05255783029464779, 0.050000000000000704, 0.049802047265183086, 0.04960409453036582,
        0.04960409453036511, 0.04752931999245575, 0.045454545454546094, 0.04527458842289372,
        0.04509463139124166, 0.045094631391241015, 0.04338064902895427, 0.041666666666667254,
        0.041501706054319236,
    )
    practice = (
        20.766869257417, 0.49543692601170347, 0.49087385212340345, 0.3704369260616999,
        0.24999999999998576, 0.24771846303083753, 0.24543692606170173, 0.2060517963641833,
    )
    for marker, course_id, steps, expected in (
        ("SETUP_GRID_DEMO", SYNTHETIC_DEMO_COURSE_ID, demo, 57),
        ("SETUP_GRID_PRACTICE", SYNTHETIC_FSAE_COURSE_ID, practice, 8),
    ):
        spec = next(c for c in COURSE_OPTIONS if c.course_id == course_id)
        track = load_course(course_id)
        source = course_source_metadata(spec, track)
        grids = []
        patterns = set()
        for step in steps:
            grid = solver_track_for_course(course_id, track, step)
            # Recover the actual split vector from retained source stations,
            # independently of the solver's ceil and threshold decisions.
            index = {station: i for i, station in enumerate(grid.distance_m)}
            stops = [index[station] for station in track.distance_m]
            splits = tuple(b - a for a, b in pairwise(stops))
            assert min(splits) > 0 and sum(splits) == grid.cell_count <= 5000
            patterns.add(splits)
            invariant = _draft_hash({
                "closed": grid.closed, "distance_m": grid.distance_m,
                "curvature_per_m": grid.curvature_per_m, "splits": splits,
            })
            # Compare 0.1-micrometre bins across hosts for diagnostics only.
            # Keep the exact full-precision geometry digest separate.
            xy_bins = _draft_hash({
                "x_m": [round(x * 10_000_000) for x in grid.x_m],
                "y_m": [round(y * 10_000_000) for y in grid.y_m],
            })
            grids.append([step, grid.cell_count, course_geometry_sha256(grid), invariant, xy_bins])
        counts = [row[1] for row in grids]
        assert counts == sorted(set(counts)) and len(counts) == len(patterns) == expected
        print(marker + "=" + json.dumps({
            "course_id": course_id, "revision": source["revision"],
            "course_sha256": setup._digest(source), "source_geometry_sha256": source["source_geometry_sha256"],
            "grids": grids,
        }, separators=(",", ":")))


# Complete synthetic v1 files from the two independent installed diagnostics.
# Verify each original before use. Only the rejection case combines identities.
_PEER_SETUPS = {
    "25312db1f65954a2410785d77d025ae839b5f0d99663ecabc97454508e5f06d6": br"""{
  "format": "lapsim.centerline.v1",
  "name": "Before readback",
  "setup": {
    "base_profile_sha256": null,
    "cells": 392,
    "course_id": "synthetic_rounded_rectangle_v1",
    "course_label": "Synthetic loop \u00b7 AI demo",
    "course_sha256": "b1e4d4224b01b2402ca2eee1aca3c90e723acdf714a180b55a91137c60a4c5c3",
    "effective_vehicle_sha256": "10d81c4eb66a3f7d6c75e3a524199ee24c13da05d3badcbaafccc9e429e5da75",
    "grid_sha256": "a094b5c46cda594bf131c36d48b434cf35b7bf4c1198cd36bce5980d96569784",
    "inputs": {
      "drag_area_m2": "0.59",
      "mass_kg": "1404.77556989",
      "peak_power_kw": "144.665775168",
      "road_grip_percent": "100",
      "solver_step_m": "1",
      "tire_mu": "0.95",
      "tire_radius_m": "0.3329",
      "top_speed_kph": "180.0",
      "torque_request_percent": "80",
      "wheelbase_m": "2.7508199999999996"
    },
    "mode": "Centerline (default)",
    "profile_id": "prius_2026_le",
    "profile_label": "Built-in: 2026 Prius LE benchmark",
    "road_grip_multiplier": 1.0,
    "run": {
      "laps": 1,
      "maximum_brake_pressure_psi": 300.0,
      "maximum_driving_time_s": 3600.0,
      "minimum_moving_speed_mps": 0.05,
      "path_curvature_tolerance_per_m": 1e-09,
      "path_speed_tolerance_mps": 0.06,
      "regenerative_braking_soc_threshold": null,
      "starting_speed_mps": null
    },
    "saved_car_sha256": null,
    "solver": {
      "air_density_kgpm3": 1.225,
      "convergence_tolerance_mps": 0.005,
      "gravity_mps2": 9.81,
      "maximum_brake_pressure_psi": 300.0,
      "maximum_entry_iterations": 20,
      "maximum_passes": 120,
      "steady_state_iterations": 24
    },
    "torque_request_fraction": 0.8
  }
}
""",
    "8f186b4f3005dfc2fd26bc5c531f2dcd620595e6fa6f0b156d9f0c0654eb7a8e": br"""{
  "format": "lapsim.centerline.v1",
  "name": "Before readback",
  "setup": {
    "base_profile_sha256": null,
    "cells": 392,
    "course_id": "synthetic_rounded_rectangle_v1",
    "course_label": "Synthetic loop \u00b7 AI demo",
    "course_sha256": "ab8cffb248dd2cfd83a4cc6bb911e84ddae58227c531a23481104b5a153da9f7",
    "effective_vehicle_sha256": "10d81c4eb66a3f7d6c75e3a524199ee24c13da05d3badcbaafccc9e429e5da75",
    "grid_sha256": "4fccd2e3626db26e27c5c3e1ed0f4f7f6e43f0e87dcab3881b83973b1b5819bb",
    "inputs": {
      "drag_area_m2": "0.59",
      "mass_kg": "1404.77556989",
      "peak_power_kw": "144.665775168",
      "road_grip_percent": "100",
      "solver_step_m": "1",
      "tire_mu": "0.95",
      "tire_radius_m": "0.3329",
      "top_speed_kph": "180.0",
      "torque_request_percent": "80",
      "wheelbase_m": "2.7508199999999996"
    },
    "mode": "Centerline (default)",
    "profile_id": "prius_2026_le",
    "profile_label": "Built-in: 2026 Prius LE benchmark",
    "road_grip_multiplier": 1.0,
    "run": {
      "laps": 1,
      "maximum_brake_pressure_psi": 300.0,
      "maximum_driving_time_s": 3600.0,
      "minimum_moving_speed_mps": 0.05,
      "path_curvature_tolerance_per_m": 1e-09,
      "path_speed_tolerance_mps": 0.06,
      "regenerative_braking_soc_threshold": null,
      "starting_speed_mps": null
    },
    "saved_car_sha256": null,
    "solver": {
      "air_density_kgpm3": 1.225,
      "convergence_tolerance_mps": 0.005,
      "gravity_mps2": 9.81,
      "maximum_brake_pressure_psi": 300.0,
      "maximum_entry_iterations": 20,
      "maximum_passes": 120,
      "steady_state_iterations": 24
    },
    "torque_request_fraction": 0.8
  }
}
""",
}


def _peer_stop(root, app):
    """Hold the actual first accepted cell for Stop, then wait for its worker to leave."""
    from lapsim.ui.app import _LapStopped

    def until(ready):
        def poll():
            if not app.run_in_progress or ready():
                root.quit()
            else:
                root.after(15, poll)

        root.after(0, poll)
        root.mainloop()
        assert ready()

    step, stop = app.step_lap_button, app.stop_lap_button
    assert step.cget("state") == "normal" and stop.cget("state") == "disabled"
    _fitted(step, "Step restored lap")
    step.invoke()
    job = app._lap_job
    assert job is not None and job.kind == "single" and app.run_in_progress
    until(lambda: job.paused and step.cget("state") == "normal")
    root.update_idletasks()
    cell = job.accepted
    initial_terminal = job.terminal
    assert job.worker.is_alive() and initial_terminal is None and cell.cell_index == 0 and cell.cell_count == 392
    assert "Paused at cell 1/392" in app.status_text.get() and stop.cget("state") == "normal"
    _fitted(stop, "Stop restored lap")
    stop.invoke()
    assert job.stop_requested and stop.cget("state") == "disabled"
    until(lambda: not app.run_in_progress)
    assert job.accepted is cell and not job.saving and not job.worker.is_alive()
    terminal = job.terminal
    assert terminal is not None and terminal[:2] == ("single", None) and isinstance(terminal[2], _LapStopped)
    assert app._lap_job is None and app.result_queue.empty() and app.progress_queue.empty()
    assert app._displayed_save_receipt is None and "Nothing saved" in app.status_text.get()
    return cell


def _provenance_copy(receipt, case, directory):
    """Change only source/runtime metadata on a disposable synthetic lap."""
    from lapsim.experiments import RunRecord

    data = RunRecord.load(receipt.path).to_dict()
    original_id = data.pop("run_id")
    assert original_id == receipt.run_id
    source = data["configuration"]["base_profile_manifest"]
    runtime = data["runtime"]
    if case == "known":
        commit = source["code_commit"]
        source["code_commit"] = ("1" if commit[0] == "0" else "0") + commit[1:]
        platform = runtime["platform"]
        platform["system"] = "Windows" if platform["system"] == "Linux" else "Linux"
    elif case == "unknown":
        source.update(code_commit=None, dirty_worktree=None)
        del runtime["dependencies"]["scipy"]
    else:
        assert case == "mixed"
        source["dirty_worktree"] = True
        del runtime["platform"]["release"]
    if case != "unknown":
        python = runtime["python"]
        python["version"] = "3.11.1" if python["version"] != "3.11.1" else "3.11.2"
    return _save_synthetic_copy(data, directory, receipt)


def _save_synthetic_copy(data, directory, receipt):
    from lapsim.desktop import _publish_lap_report
    from lapsim.experiments import RunRecord
    from lapsim.ui.app import _receipt_fields

    body = json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False)
    record = RunRecord(sha256(body.encode()).hexdigest(), body)
    assert record.run_id != receipt.run_id
    copy = record.save_with_receipt(directory / (record.run_id + ".json"))
    sidecar = directory / "receipt.json"
    _publish_lap_report(sidecar, _receipt_fields(copy))
    moved = copy.path.rename(directory / "moved.json")
    return copy, sidecar, moved


def _moved_verifier(root, app, receipt):
    """Observe each genuine worker and preserve the original mapped result."""
    app.tab_buttons["Analysis"].invoke()
    root.update()
    result, playback = app._last_result, app.driver_playback
    inputs = app._run_input_signature()
    buttons = app.verify_moved_lap_button, app.verify_lap_button, app.run_button, app.saved_runs_button

    def plot():
        assert app.canvas_widget.winfo_viewable() and app._displayed_save_receipt is receipt
        assert any(len(line.get_xdata()) == 392 for line in app.speed_ax.lines)
        return [line.get_xydata().tobytes() for axis in (app.course_ax, app.speed_ax) for line in axis.lines]

    shown = plot()

    def verify(case, sidecar, moved, count):
        assert app._lap_job is None and not app.run_in_progress and app.result_queue.empty()
        assert all(button.cget("state") == "normal" for button in buttons)
        _fitted(app.verify_moved_lap_button, case)
        calls, reports = [], []
        start = time.monotonic()
        with _observe_receipt_replay(app, sidecar, None, calls, reports):
            _choose_moved_lap(root, app, case, sidecar, moved)
            job = app._lap_job
            assert app.run_in_progress and job is not None and job.kind == "verify_receipt"
            assert all(button.cget("state") == "disabled" for button in buttons)
            until = time.monotonic() + 20
            while app.run_in_progress and time.monotonic() < until:
                root.update()
                time.sleep(0.01)
        assert app._lap_job is None and not app.run_in_progress and app.result_queue.empty()
        assert job.worker.ident is not None and not job.worker.is_alive() and calls == [job.worker] * count
        report, = reports
        status = app.status_text.get()
        assert job.terminal == ("verify_receipt", status, None) and app.status_label.cget("text") == status
        _fitted(app.status_label, case)
        assert all(button.cget("state") == "normal" for button in buttons)
        assert app._last_result is result and app.driver_playback is playback
        assert app._displayed_run_records == (("Lap result", receipt.run_id),)
        assert app._run_input_signature() == inputs and plot() == shown
        elapsed = round((time.monotonic() - start) * 1000, 3)
        return job.worker, report, status, len(calls), elapsed

    return verify


def _verify_provenance(receipt, metrics, telemetry_sha256, verify):
    """Observe the actual moved-lap worker and its rendered result, without a native picker."""
    cases = {
        "known": ("Different — commit, Python, platform", (
            "Current source commit differs from the saved run.",
            "Current python differs from the saved run.",
            "Current platform differs from the saved run.",
        )),
        "unknown": ("Unknown — commit, saved worktree, dependencies", (
            "Source commit is unavailable for the saved run or current checkout.",
            "The saved worktree state is unavailable.",
            "The dependencies information is incomplete or unavailable.",
        )),
        "mixed": ("Different — Python · Uncommitted — saved worktree · Unknown — platform", (
            "The saved worktree has uncommitted changes.",
            "Current python differs from the saved run.",
            "The platform information is incomplete or unavailable.",
        )),
    }
    workers, observed = set(), {}
    for case, (label, warnings) in cases.items():
        directory = _review_home() / case
        directory.mkdir()
        copy, sidecar, moved = _provenance_copy(receipt, case, directory)
        before = _edit_snapshot(directory)
        assert set(before) == {sidecar, moved}
        assert _draft_hash(json.loads(before[moved][0])["telemetry"]) == telemetry_sha256
        worker, report, status, calls, elapsed = verify(case, sidecar, moved, 392)
        workers.add(worker)
        assert report["status"] == "passed" and report["record_unchanged"] is True
        assert report["run_id"] == copy.run_id and report["file_sha256"] == copy.file_sha256
        assert report["record_bytes"] == copy.byte_count and report["source_runtime_match"] is False
        replay = report["replay"]
        assert replay["run_id"] == copy.run_id and replay["replay_completed"] and replay["model_agreement"]
        assert replay["recorded_sample_count"] == replay["replayed_sample_count"] == 392
        assert replay["metrics"] == metrics and tuple(replay["provenance_warnings"]) == warnings
        assert status == f"Replay passed · 392 samples · 17 metrics · {label} · {copy.run_id[:12]}", status
        assert _edit_snapshot(directory) == before
        observed[case] = {
            "run_id": copy.run_id, "file_sha256": copy.file_sha256,
            "receipt_sha256": sha256(before[sidecar][0]).hexdigest(),
            "calls": calls, "status": status, "source_runtime_match": report["source_runtime_match"],
            "provenance_warnings": replay["provenance_warnings"],
            "max_errors": {m["name"]: m["maximum_absolute_error"] for m in replay["metrics"]},
            "elapsed_ms": elapsed,
        }
    assert len(workers) == len(cases)
    return {
        "control_run_id": receipt.run_id, "telemetry_sha256": telemetry_sha256, "cases": observed,
        "workers_exited": len(workers), "plots_preserved": True, "inputs_preserved": True, "files_unchanged": True,
    }


def _recovery_files(receipt, folder):
    """Create new synthetic files and receipts without touching the displayed save."""
    from lapsim.desktop import _publish_lap_report
    from lapsim.experiments import RunRecord
    from lapsim.ui.app import _receipt_fields

    original = RunRecord.load(receipt.path)
    assert original.run_id == receipt.run_id
    cases = {}
    for case in ("model", "v1", "damaged", "disagreement"):
        data = original.to_dict()
        del data["run_id"]
        track = data["settings"]["track"]
        if case == "model":
            config = data["configuration"]
            vehicle = config["effective_vehicle_config"]
            vehicle["fields"]["aero"]["class"] = "ExternalAero"
            config["effective_vehicle_config_sha256"] = _draft_hash(vehicle)
        elif case == "v1":
            data["schema_version"] = 1
            del track["geometry"]
        elif case == "damaged":
            pin = track["geometry_sha256"]
            track["geometry_sha256"] = ("1" if pin[0] == "0" else "0") + pin[1:]
        else:
            data["result"]["pack_energy_kwh"] += 0.125
        directory = folder / case
        directory.mkdir()
        copy, sidecar, moved = _save_synthetic_copy(data, directory, receipt)
        cases[case] = (copy, sidecar, moved)

    # Three attempts with one original receipt. Even with the original
    # present the chosen missing or changed bytes must never fall back to it.
    sidecar = folder / "original.json"
    _publish_lap_report(sidecar, _receipt_fields(receipt))
    raw = receipt.path.read_bytes()
    assert len(raw) == receipt.byte_count and sha256(raw).hexdigest() == receipt.file_sha256
    assert raw.endswith(b"\n")
    for case, content in (("missing", None), ("altered", raw[:-1] + b" "), ("retry", raw)):
        path = folder / f"{case}.json"
        if content is not None:
            with path.open("xb") as stream:
                assert stream.write(content) == len(raw)
        cases[case] = (receipt, sidecar, path)
    return cases


def _verify_recovery(home, receipt, telemetry_sha256, verify):
    """Keep failed preflight, completed disagreement and exact retry distinct."""
    identity = "original lap missing or changed. Check the receipt and saved lap."
    expected = {
        "model": ("replay", "This lap uses an unsupported model. Try the version that saved it."),
        "v1": ("replay", "This v1 lap cannot replay. Choose a completed v2 lap."),
        "damaged": ("decode", "Cannot validate the lap data. Get a fresh copy and its receipt."),
        "disagreement": ("disagreement", "Replay results differ. Check the model and settings before using this lap."),
        "missing": ("read", identity),
        "altered": ("file_sha256", identity),
        "retry": (None, ""),
    }
    assert home.name.startswith("lapsim-close-")
    _check_garage_environment(home)
    folder = home / "recovery"
    folder.mkdir()
    cases = _recovery_files(receipt, folder)
    assert list(cases) == list(expected)
    retained = _edit_snapshot(receipt.path.parent)
    originals = {p: _current_stamp(p) for _, sidecar, lap in cases.values() for p in (sidecar, lap)}
    workers, outcomes, measured = set(), {}, {}
    for case, (copy, sidecar, lap) in cases.items():
        failure, hint = expected[case]
        sidecar_stamp, file_stamp = originals[sidecar], originals[lap]
        assert sidecar_stamp is not None
        if case == "missing":
            assert file_stamp is None
        else:
            assert file_stamp is not None and len(file_stamp[0]) == copy.byte_count
            assert (sha256(file_stamp[0]).hexdigest() == copy.file_sha256) is (case != "altered")
            assert _draft_hash(json.loads(file_stamp[0])["telemetry"]) == telemetry_sha256

        count = 392 if case in ("disagreement", "retry") else 0
        worker, report, status, calls, elapsed = verify(case, sidecar, lap, count)
        workers.add(worker)
        assert report["expected_run_id"] == copy.run_id and report["expected_file_sha256"] == copy.file_sha256
        assert report.get("failure") == failure and report["status"] == ("failed" if failure else "passed")
        if failure:
            assert status == "Replay failed · " + hint, (case, status)
        else:
            assert status == f"Replay passed · 392 samples · 17 metrics · source and runtime match · {receipt.run_id[:12]}"
        if file_stamp is not None:
            assert report["record_bytes"] == copy.byte_count and report["file_sha256"] == sha256(file_stamp[0]).hexdigest()
        if case in ("model", "v1", "disagreement", "retry"):
            assert report["run_id"] == copy.run_id
        replay = report["replay"]
        if count:
            assert report["record_unchanged"] is True and report["source_runtime_match"] is True
            assert replay["run_id"] == copy.run_id and replay["replay_completed"] and not replay["provenance_warnings"]
            assert replay["recorded_sample_count"] == replay["replayed_sample_count"] == count
            agrees = case == "retry"
            assert replay["model_agreement"] is agrees and bool(replay["mismatch_reasons"]) == (not agrees)
            failures = [m["name"] for m in replay["metrics"] if not m["passed"]]
            assert failures == ([] if agrees else ["pack_energy_kwh"])
            # The supervisor compares both complete reports to the independent
            # CLI replay of this exact save after the desktop exits.
            assert len(replay["metrics"]) == 17
            measured[case] = replay["metrics"]
        else:
            assert replay is None
        assert _current_stamp(sidecar) == sidecar_stamp and _current_stamp(lap) == file_stamp
        assert _edit_snapshot(receipt.path.parent) == retained
        outcomes[case] = {
            "run_id": copy.run_id, "file_sha256": copy.file_sha256, "receipt_sha256": sha256(sidecar_stamp[0]).hexdigest(),
            "observed_sha256": report.get("file_sha256"), "calls": calls, "status": status,
            "failure": report.get("failure"), "bytes": copy.byte_count,
            "max_errors": {m["name"]: m["maximum_absolute_error"] for m in replay["metrics"]} if replay else {},
            "elapsed_ms": elapsed,
        }
    assert len(workers) == len(cases)
    assert all(_current_stamp(path) == stamp for path, stamp in originals.items())
    return {
        "control_run_id": receipt.run_id, "telemetry_sha256": telemetry_sha256, "cases": outcomes,
        "measured": measured, "workers_exited": len(workers),
        "plots_preserved": True, "inputs_preserved": True, "files_unchanged": True,
    }


def _report_recovery(attempt, lap, metrics):
    assert attempt["control_run_id"] == lap["run_id"] and attempt["workers_exited"] == 7
    assert attempt["telemetry_sha256"] == lap["telemetry_sha256"]
    retry = attempt["cases"]["retry"]
    assert retry["run_id"] == lap["run_id"] and retry["file_sha256"] == lap["file_sha256"]
    assert retry["bytes"] == lap["byte_count"]
    assert retry["max_errors"] == {m["name"]: m["maximum_absolute_error"] for m in metrics}
    measured = attempt.pop("measured")
    assert measured["retry"] == metrics
    for actual, control in zip(measured["disagreement"], metrics, strict=True):
        if control["name"] == "pack_energy_kwh":
            assert actual == {**control, "passed": False, "maximum_absolute_error": 0.125}
            assert actual["maximum_absolute_error"] > control["tolerance"]
        else:
            assert actual == control
    print("REPLAY_RECOVERY=" + json.dumps({**attempt, "clean_exit": True}, separators=(",", ":")))


def _peer_setup(root, app):
    """A fresh desktop compares its own control with the other host's unedited setup."""
    from lapsim.desktop import _retained_lap_report
    from lapsim.experiments import default_run_directory

    home, runs = _review_home(), default_run_directory()
    store = app.profile_store.path
    folder = store.parent / "centerline_setups"
    prior, garage, setups = _edit_snapshot(runs), _current_stamp(store), _edit_snapshot(folder)
    old, = prior
    local, = setups
    assert folder.resolve(strict=True) == folder and setups[local][0] == _PEER_SETUPS[local.stem]
    other, = set(_PEER_SETUPS) - {local.stem}
    original, incoming = (json.loads(_PEER_SETUPS[k]) for k in (local.stem, other))
    here, there = original["setup"], incoming["setup"]
    assert here.keys() == there.keys()
    assert {k for k in here if here[k] != there[k]} == {"course_sha256", "grid_sha256"}
    assert here["profile_id"] == "prius_2026_le" and here["cells"] == 392
    expected = there["inputs"]
    assert len(expected) == 10
    dependency = ("Before readback", (here["profile_label"], "392 cells", "max 1 m", *expected.values()))

    def controls():
        assert app.course_spec.course_id == here["course_id"] and app.course_var.get() == here["course_label"]
        assert app.profile_var.get() == here["profile_label"] and app._car_text() == app._car_baseline
        assert app.driving_mode_var.get() == here["mode"] and app.cell_count_text.get() == "Centerline grid: 392 cells"
        assert {k: item.get() for k, item in app.inputs.items()} == expected
        assert _current_stamp(store) == garage

    prior_profile = app.profile_display_to_id[app.profile_var.get()]
    prior_course = app.course_var.get()
    assert prior_profile != here["profile_id"]
    _setup_dialog(root, app, "restore", dependency=dependency)
    controls()
    control, reference, first = _run_restored_lap(root, app, runs)
    app.tab_buttons["Analysis"].invoke()
    root.update()
    visible = _edit_snapshot(runs)
    assert set(visible) == {old, first.path} and visible[old] == prior[old]

    def plot():
        assert app.canvas_widget.winfo_viewable() and app._displayed_save_receipt is first
        assert any(len(line.get_xdata()) == 392 for line in app.speed_ax.lines)
        return [(line.get_label(), line.get_xydata().tobytes()) for line in app.speed_ax.lines]

    shown = plot()

    def deposit(raw):
        path = folder / (sha256(raw).hexdigest() + ".json")
        with path.open("xb") as stream:
            stream.write(raw)
        assert path.read_bytes() == raw
        return path

    peer = deposit(_PEER_SETUPS[other])
    assert peer.stem == other
    # A well-formed, rehashed negative with a genuine source and the wrong grid.
    bad = dict(incoming, setup=dict(there, grid_sha256=here["grid_sha256"]))
    mixed = deposit((json.dumps(bad, sort_keys=True, indent=2, allow_nan=False) + "\n").encode())
    staged = _edit_snapshot(folder)
    assert set(staged) == {local, peer, mixed} and staged[local] == setups[local]
    rows = [f"{p.stem[:12]} · Before readback" for p in sorted(staged)]
    index = sorted(staged).index(peer)

    def reject(menu, body, button):
        assert list(menu.get(0, "end")) == rows and not menu.curselection()
        for row, enabled in ((index, True), (sorted(staged).index(mixed), False)):
            menu.selection_clear(0, "end")
            menu.selection_set(row)
            menu.event_generate("<<ListboxSelect>>")
            assert menu.curselection() == (row,) and body.cget("state") == "disabled"
            text = body.get("1.0", "end-1c")
            if enabled:
                assert text.startswith("Before readback · " + other[:12])
                assert button.cget("state") == "normal"
            else:
                assert button.cget("state") == "disabled" and text.startswith("Cannot restore this setup.")
                assert mixed.name in text

    _setup_dialog(root, app, "cancel", inspect_list=reject)
    assert plot() == shown and _edit_snapshot(runs) == visible and _edit_snapshot(folder) == staged
    controls()
    preview = _setup_dialog(root, app, "cancel", dependency=dependency, peer_row=(rows, index))
    assert plot() == shown and _edit_snapshot(runs) == visible and _edit_snapshot(folder) == staged
    controls()

    # Change the form through the menu first. This must really apply the
    # selected setup, not merely leave a matching set of controls in place.
    _show_setting(app, {}, "profile", app.profile_menu)
    _switch_profile(root, app, prior_profile, None)
    _show_setting(app, {}, "course", app.course_menu)
    _select(app.course_menu, prior_course)
    for key, raw in (("torque_request_percent", "75"), ("road_grip_percent", "85")):
        _show_setting(app, {}, key, app.entry_by_key[key])
        _edit(app.entry_by_key[key], raw)
    _edit(app.entry_by_key["solver_step_m"], "2")
    root.update()
    assert app.profile_var.get() != here["profile_label"] and app.course_var.get() != here["course_label"]
    assert all(app.inputs[k].get() != expected[k] for k in (
        "torque_request_percent", "road_grip_percent", "solver_step_m",
    ))
    applied = _setup_dialog(root, app, "restore", dependency=dependency, peer_row=(rows, index))
    assert applied == preview
    controls()
    assert _edit_snapshot(runs) == visible and _edit_snapshot(folder) == staged
    boundary = _peer_stop(root, app)
    controls()
    assert _edit_snapshot(runs) == visible and _edit_snapshot(folder) == staged

    # Identical cells and model may yield the same record ID. Retain this
    # extra control separately, never moving a pre-existing Garage record.
    def retain(source, name, snapshot):
        target = home / name
        assert not target.exists() and not target.is_symlink()
        assert _current_stamp(source) == snapshot
        source.rename(target)
        assert _current_stamp(target) == snapshot

    retain(first.path, "peer-control.json", visible[first.path])
    assert _edit_snapshot(runs) == prior
    lap, record, receipt = _run_restored_lap(root, app, runs)
    controls()
    assert record["result"] == reference["result"]
    assert record["settings"] == reference["settings"] and record["configuration"] == reference["configuration"]
    trace = record["telemetry"]
    assert trace == reference["telemetry"] and len(trace["channels"]) == 198
    assert all(len(c["values"]) == 392 for c in trace["channels"].values())
    assert len(trace["sample_time_s"]) == len(trace["sample_distance_m"]) == trace["sample_count"] == 392
    assert boundary.elapsed_time_s == trace["sample_time_s"][0]
    assert boundary.total_distance_m == trace["sample_distance_m"][0]
    assert boundary.speed_mps == trace["channels"]["vehicle.speed_mps"]["values"][0]
    track = record["settings"]["track"]
    assert track["id"] == here["course_id"] and track["cell_count"] == 392
    assert _draft_hash(track["geometry"]) == track["geometry_sha256"] == here["grid_sha256"]
    source = (json.dumps(track["source_course"], sort_keys=True, indent=2, allow_nan=False) + "\n").encode()
    assert sha256(source).hexdigest() == here["course_sha256"]
    assert record["settings"]["profile_id"] == record["configuration"]["selected_profile_id"] == here["profile_id"]
    vehicle = record["configuration"]["effective_vehicle_config"]
    vehicle_bytes = (json.dumps(vehicle, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()
    assert sha256(vehicle_bytes).hexdigest() == here["effective_vehicle_sha256"]
    assert record["settings"]["solver"]["path_constraint_settings"] == here["solver"]
    assert record["settings"]["solver"]["requested_maximum_cell_length_m"] == 1.0
    assert record["settings"]["driver"]["torque_request_fraction"] == 0.8
    assert record["settings"]["conditions"]["road_grip_multiplier"] == 1.0
    assert lap["telemetry_sha256"] == control["telemetry_sha256"]
    saved = _edit_snapshot(runs)
    report = _retained_lap_report(receipt.path, receipt.run_id, receipt.file_sha256, expected_bytes=receipt.byte_count)
    assert report["status"] == "passed" and report["record_unchanged"] is True
    assert report["file_sha256"] == receipt.file_sha256 and report["run_id"] == receipt.run_id
    replay = report["replay"]
    assert replay["replay_completed"] and replay["model_agreement"] and not replay["mismatch_reasons"]
    assert replay["recorded_sample_count"] == replay["replayed_sample_count"] == 392
    assert replay["run_id"] == receipt.run_id and report["source_runtime_match"] is True
    metrics = replay["metrics"]
    assert len({m["name"] for m in metrics}) == len(metrics) == 17
    assert all(m["passed"] and 0 <= m["maximum_absolute_error"] <= m["tolerance"] for m in metrics)
    assert _edit_snapshot(runs) == saved and _edit_snapshot(folder) == staged
    assert _current_stamp(store) == garage and peer.read_bytes() == _PEER_SETUPS[other]
    verify = _moved_verifier(root, app, receipt)
    verification = _verify_provenance(receipt, metrics, lap["telemetry_sha256"], verify)
    controls()
    assert _edit_snapshot(runs) == saved and _edit_snapshot(folder) == staged
    print("PROVENANCE=" + json.dumps(verification, separators=(",", ":")))
    return {
        "saved_id": local.stem, "received": {"setup_id": other, "utf8": peer.read_bytes().decode("utf-8")},
        "mixed_id": mixed.stem, "preview_sha256": preview, "inputs": expected, "control": control, "lap": lap,
        "effective_vehicle_sha256": sha256(vehicle_bytes).hexdigest(),
        "local_course_sha256": here["course_sha256"], "local_grid_sha256": track["geometry_sha256"],
        "stop": {"cell": boundary.cell_index + 1, "time_s": boundary.elapsed_time_s,
                 "distance_m": boundary.total_distance_m, "speed_mps": boundary.speed_mps},
        "replay": {"run_id": replay["run_id"], "samples": replay["replayed_sample_count"],
                   "source_runtime_match": report["source_runtime_match"],
                   "max_errors": {m["name"]: m["maximum_absolute_error"] for m in metrics},
                   "tolerances": {m["name"]: m["tolerance"] for m in metrics}},
        "prior_run_id": old.stem, "prior_sha256": sha256(prior[old][0]).hexdigest(),
        "cancel_preserved": True, "mixed_refused": True, "restored": True, "no_save_on_stop": True,
        "workers_exited": True, "telemetry_identical": True,
        "stamps": [staged[peer][1], staged[mixed][1], saved[receipt.path][1], visible[first.path][1]],
    }


def _review_setup(root, app, *, saving):
    """A built-in source remains available when the external writer removes the saved car."""
    from lapsim.ui.course_catalog import COURSE_OPTIONS, SYNTHETIC_DEMO_COURSE_ID

    folder = app.profile_store.path.parent / "centerline_setups"
    assert folder.resolve() == folder == _review_home() / "local/LapSim/centerline_setups"
    before, store = _edit_snapshot(folder), _current_stamp(app.profile_store.path)
    if saving:
        assert not before and app.profile_var.get() == app.profile_id_to_display["prius_2026_le"]
        _show_setting(app, {}, "course", app.course_menu)
        _select(app.course_menu, next(c.label for c in COURSE_OPTIONS if c.course_id == SYNTHETIC_DEMO_COURSE_ID))
        for key, raw in (("torque_request_percent", "80"), ("road_grip_percent", "100")):
            _show_setting(app, {}, key, app.entry_by_key[key])
            _edit(app.entry_by_key[key], raw)
        _edit(app.entry_by_key["solver_step_m"], "1")
        root.update()
    name = "Before readback"
    _setup_dialog(root, app, "save" if saving else "cancel",
                  dependency=(name, (app.profile_id_to_display["prius_2026_le"], "392 cells", "max 1 m")))
    after = _edit_snapshot(folder)
    assert (saving or after == before) and _current_stamp(app.profile_store.path) == store
    (path, (raw, _)), = after.items()
    assert path.name == sha256(raw).hexdigest() + ".json"
    doc = json.loads(raw)
    assert doc["format"] == "lapsim.centerline.v1" and doc["name"] == name
    assert doc["setup"]["profile_id"] == "prius_2026_le" and doc["setup"]["cells"] == 392
    return after


def _recover_saved_copy(root, app, other, protected, records, runs, setups, *, closing=None):
    """Lose exactly the first target read after a real, successful Garage publication."""
    from unittest.mock import patch

    from lapsim.ui.garage import CAR_INPUT_KEYS, ProfileStore

    path = other.path
    assert path == app.profile_store.path == _review_home() / "local/LapSim/car_profiles.json"
    before = _current_stamp(path)
    assert before is not None
    original = other.list_profiles()
    if closing is None:
        name, source = "Recovered draft", "prius_2026_le"
    else:
        name, source = "Exit checkpoint", closing.profile_id
        assert original[-1] == closing and app.profile_var.get() == app.profile_id_to_display[source]
        mass = app.entry_by_key["mass_kg"]
        _show_setting(app, {}, "mass", mass)
        _edit(mass, "1601.250")
        root.update()
        assert mass.get() == "1601.250" and app._car_text() != app._car_baseline
    values = {k: app.entry_by_key[k].get() for k in CAR_INPUT_KEYS}
    assert [app.inputs[k].get() for k in ("solver_step_m", "torque_request_percent")] == ["1e-", "8e-"]
    signature, baseline = app._run_input_signature(), app._car_baseline
    lock = path.with_name(path.name + ".lock")
    lock_owner = lock.lstat()
    assert lock.is_file() and not lock.is_symlink() and lock_owner.st_nlink == 1
    read, replace = Path.read_bytes, Path.replace
    publications, faults = [], []

    def publish(stage, target):
        if target != path:
            return replace(stage, target)
        assert stage.parent == path.parent and stage.match(".car_profiles_*.tmp")
        owner, raw = stage.lstat(), read(stage)
        result = replace(stage, target)
        assert not stage.exists() and os.path.samestat(owner, path.lstat())
        publications.append(raw)
        return result

    def readback(file):
        if file == path and publications and not faults:
            assert sys._getframe(1).f_code is ProfileStore._write.__code__
            faults.append("post-replace")
            raise OSError("Hosted check: interrupted first Garage readback")
        return read(file)

    def unchanged():
        assert _edit_snapshot(runs) == records
        assert _edit_snapshot(path.parent / "centerline_setups") == setups
        assert os.path.samestat(lock_owner, lock.lstat())
        assert not app.run_in_progress and app._lap_job is None and app.result_queue.empty()

    def pending():
        if closing is None:
            protected(_garage_values())
        assert app._car_baseline == baseline
        review = app._pending_profile_copy
        assert app._run_input_signature() == signature and review is not None
        assert review.store is app.profile_store and review.path == path and review.candidate == copy
        assert review.source_id == source and review.fields == app._car_text()
        assert review.previous == app.saved_profiles == {p.profile_id: p for p in original}
        assert _current_stamp(path) == committed
        unchanged()

    busy = None
    with patch.object(Path, "replace", publish), patch.object(Path, "read_bytes", readback):
        if closing is None:
            with other._writer_guard():
                busy = _current_prompt(root, app, name, error="Garage is busy")
            assert not publications and not faults and app._pending_profile_copy is None
            assert _current_stamp(path) == before and other.list_profiles() == original
            protected(_garage_values())
            unchanged()
            warning = _current_prompt(root, app, name, unconfirmed=True)
        else:
            def preflight():
                assert not publications and not faults and app._pending_profile_copy is None
                assert _current_stamp(path) == before and other.list_profiles() == original
                unchanged()

            _switch_profile(root, app, None, "save", name=name, setup_action="discard",
                            setup_disabled=True, recovery=True, unchanged=preflight)
            warning = app.status_text.get()
        committed = _current_stamp(path)
        assert committed is not None and publications == [committed[0]] and faults == ["post-replace"]
        saved = other.list_profiles()
        copy = saved[-1]
        assert saved[:-1] == original and copy.name == name and copy.profile_id not in app.saved_profiles
        assert copy.inputs == {k: float(v) for k, v in values.items()}
        pending()
        if closing is None:
            assert _current_prompt(root, app, None, unconfirmed=True) == warning
        else:
            _switch_profile(root, app, None, "cancel", blocked=True, recovery=True, unchanged=pending)
            pending()
            _switch_profile(root, app, None, "discard", blocked=True, recovery=True, unchanged=pending,
                            setup_action="cancel", setup_disabled=True)
        pending()
        notice, cancel = _review_reload(root, app, "recover_cancel", "Added", [name])
        assert notice == (warning if closing is None else "Close cancelled. Your edits are still open.")
        pending()
        status, select = _review_reload(root, app, "recover", "Added", [name])
        assert app._pending_profile_copy is None and app.profile_var.get() == app.profile_id_to_display[copy.profile_id]
        assert app._car_text() == app._car_baseline == tuple(values.values())
        assert app._run_input_signature()[2:] == signature[2:] and app._run_input_signature()[0] == signature[0]
        assert _current_stamp(path) == committed and other.list_profiles() == saved
        assert publications == [committed[0]] and faults == ["post-replace"]
        unchanged()
    assert Path.read_bytes is read and Path.replace is replace
    proof = {
        "warning": warning, "decisions": [cancel, select], "status": status,
        "before_sha256": sha256(before[0]).hexdigest(), "published_sha256": sha256(committed[0]).hexdigest(),
        "profile_id": copy.profile_id, "raw": {k: app.entry_by_key[k].get() for k in CAR_INPUT_KEYS},
        "replacements": len(publications),
        "injected_readbacks": len(faults), "retry_blocked": True, "cancel_preserved": True,
        "lock_retained": True, "no_stage": True, "selected_clean": True,
    }
    if closing is None:
        assert busy is not None
        return {**proof, "busy": busy}

    # Only remove our new, separately named copy after the real review.
    # The original three IDs and exact file bytes must survive the round trip.
    from dataclasses import asdict

    assert len(original) == 3 and len(setups) == 1 and copy.profile_id != source
    assert all(json.loads(raw)["setup"]["profile_id"] != copy.profile_id for raw, _ in setups.values())
    assert other.list_profiles() == (*original, copy) and _current_stamp(path) == committed
    _delete_choice(root, app, copy, None, "delete")
    assert other.list_profiles() == original and path.read_bytes() == before[0]
    assert app.saved_profiles == {p.profile_id: p for p in original}
    _show_setting(app, {}, "profile", app.profile_menu)
    _switch_profile(root, app, source, None)
    assert app._run_input_signature()[2:5] == signature[2:5]
    assert [app.inputs[k].get() for k in ("solver_step_m", "torque_request_percent")] == ["1e-", "8e-"]
    unchanged()
    return {**proof, "source_id": source, "temporary": asdict(copy), "setup_veto": True,
            "cleanup": "Delete saved", "restored_sha256": sha256(path.read_bytes()).hexdigest()}


def _review_live(root, app):
    import tkinter as tk
    from dataclasses import asdict, replace

    from lapsim.experiments import default_run_directory
    from lapsim.ui.garage import CAR_INPUT_KEYS, ProfileStore
    from lapsim.ui.presets import VehicleSetup

    path, runs = app.profile_store.path, default_run_directory()
    other = ProfileStore(path)
    source, = other.list_profiles()
    stock = VehicleSetup()
    assert source.setup() == replace(stock, mass_kg=stock.mass_kg + 75)
    setups = _review_setup(root, app, saving=True)
    _show_setting(app, {}, "profile", app.profile_menu)
    _switch_profile(root, app, source.profile_id, None)
    factory = app.profile_id_to_display["prius_2026_le"]
    _select(app.compare_a_menu, factory)
    _select(app.compare_b_menu, app.profile_id_to_display[source.profile_id])
    lap, retained = _current_lap(root, app, runs, source)
    records = _edit_snapshot(runs)
    app.saved_runs_button.invoke()
    root.update()
    window = app._evidence_window
    details, = (w for w in _descendants(window) if isinstance(w, tk.Text))
    evidence = details.get("1.0", "end")
    assert lap["run_id"] in evidence
    notices, reviewed = {}, {}

    def review(case, heading=None, names=(), intervene=None):
        status, observed = _review_reload(root, app, case, heading, names, intervene)
        if case != "cancel":
            notices[case] = status
        if observed:
            reviewed[case] = observed
        assert _edit_snapshot(runs) == records
        if case not in ("changed", "removed"):
            retained()
            assert window is app._evidence_window and window.winfo_viewable()
            assert details.get("1.0", "end") == evidence

    # Change only the disposable store, including once between preview and consent.
    initial = _current_stamp(path)
    assert initial is not None
    path.write_bytes(b"[]")
    review("damaged")
    assert path.read_bytes() == b"[]"
    path.write_bytes(initial[0])
    external = other.save("External Prius", stock)
    review("cancel", "Added", [external.name])
    review("stale", "Added", [external.name], lambda: other.save("During review", replace(stock, mass_kg=1500)))
    old, added, later = other.list_profiles()
    assert old == source and added == external and later.name == "During review"
    review("added", "Added", [external.name, later.name])
    assert app.profile_var.get() == app.profile_id_to_display[source.profile_id]
    for menu in (app.profile_menu, app.compare_a_menu, app.compare_b_menu):
        choices = menu["menu"]
        labels = [choices.entrycget(i, "label") for i in range(choices.index("end") + 1)]
        assert all(labels.count(app.profile_id_to_display[p.profile_id]) == 1 for p in (external, later))

    # Editing a vehicle retires the old plot normally. The reload must retain
    # every raw character, even when a field is not yet a number.
    entries = app.entry_by_key
    raw = {**_garage_values(), "tire_radius_m": "3e-"}
    unfinished = {"solver_step_m": "1e-", "torque_request_percent": "8e-"}
    for key, value in {**raw, **unfinished}.items():
        if key != "solver_step_m":
            _show_setting(app, {}, key, entries[key])
        _edit(entries[key], value)
    root.update()
    assert app._last_result is app._evidence_window is None and not window.winfo_exists()

    def protected(fields):
        assert app.profile_var.get() == factory and app._car_baseline == ()
        assert app.profile_display_to_id[factory] not in app.saved_profiles
        assert app.vehicle_label_var.get() == "Unsaved Prius inputs"
        assert {k: entries[k].get() for k in CAR_INPUT_KEYS} == fields
        assert all(entries[k].get() == v for k, v in unfinished.items())

    state = _current_stamp(path)
    assert state is not None
    data = json.loads(state[0])
    row, = (p for p in data["profiles"] if p["profile_id"] == source.profile_id)
    row["inputs"]["mass_kg"] += 1.0
    path.write_bytes((json.dumps(data, indent=2) + "\n").encode())
    changed, _, _ = other.list_profiles()
    assert changed.profile_id == source.profile_id and changed != source
    review("changed", "Changed", [source.name])
    protected(raw)
    assert app.compare_a_var.get() == factory and app.compare_b_var.get() == "Choose car again"
    _show_setting(app, {}, "profile", app.profile_menu)
    _switch_profile(root, app, external.profile_id, "cancel")
    protected(raw)
    _show_setting(app, {}, "radius", entries["tire_radius_m"])
    _edit(entries["tire_radius_m"], _garage_values()["tire_radius_m"])
    root.update()
    recovery = _recover_saved_copy(root, app, other, protected, records, runs, setups)
    first, second, third, recovered = other.list_profiles()
    assert (first, second, third) == (changed, external, later)
    assert recovered.inputs == {k: float(v) for k, v in _garage_values().items()}
    assert app.profile_var.get() == app.profile_id_to_display[recovered.profile_id]
    assert app.compare_b_var.get() == "Choose car again"
    assert all(entries[k].get() == v for k, v in unfinished.items())

    _show_setting(app, {}, "profile", app.profile_menu)
    _switch_profile(root, app, changed.profile_id, None)
    _select(app.compare_a_menu, app.profile_id_to_display[changed.profile_id])
    _select(app.compare_b_menu, app.profile_id_to_display[external.profile_id])
    root.update()
    clean = {k: entries[k].get() for k in CAR_INPUT_KEYS}
    assert app._car_baseline == app._car_text() and {k: float(v) for k, v in clean.items()} == changed.inputs
    other.delete(changed.profile_id)
    review("removed", "Removed", [changed.name])
    protected(clean)
    assert app.compare_a_var.get() == "Choose car again"
    assert app.compare_b_var.get() == app.profile_id_to_display[external.profile_id]
    assert changed.profile_id not in app.profile_id_to_display
    _show_setting(app, {}, "profile", app.profile_menu)
    _switch_profile(root, app, recovered.profile_id, "discard")
    assert app._car_text() == app._car_baseline and _edit_snapshot(runs) == records
    assert other.list_profiles() == (external, later, recovered)
    recovery["close"] = _recover_saved_copy(root, app, other, protected, records, runs, setups, closing=recovered)
    assert app._car_text() == app._car_baseline and other.list_profiles() == (external, later, recovered)
    assert _edit_snapshot(path.parent / "centerline_setups") == setups
    (setup, (_, stamp)), = setups.items()
    print("RECOVERY_LIVE=" + json.dumps({**recovery, "setup_id": setup.stem, "setup_stamp": stamp}))
    print("REVIEW_LIVE=" + json.dumps({
        "source": asdict(source), "changed": asdict(changed), "external": asdict(external),
        "later": asdict(later), "recovered": asdict(recovered), "lap": lap, "raw": raw,
        "unfinished": unfinished, "notices": notices, "reviewed": reviewed,
        "profile_sha256": sha256(path.read_bytes()).hexdigest(), "stamp": path.stat().st_mtime_ns,
        "prior_preserved": True, "protected": True, "changed_unbound": True, "removed_unbound": True,
        "saved_protected": True,
    }))


# E09 installed acceptance contract, frozen against #226 (c4017254).
# Save and Cancel must not change the car. Restore is preview-only until
# confirmed against the same setup and original saved profile. Failed or
# cancelled decisions preserve every input, displayed result and saved file.
# Two fresh Tk applications and the retained CLI must agree on this lap.
_SETUP_CAR = "Controlled copy"
_SETUP_NAME = "Controlled Centerline"
_SETUP_INPUTS = {"solver_step_m": "0.25", "torque_request_percent": "75", "road_grip_percent": "85"}
_SETUP_MASS_KG = 1550.25
_SETUP_CELLS = 785
_JOINT_SETUP = "Stopped Centerline"


@contextmanager
def _setup_close(root, app, action, *, name="", disabled=False, empty_name=False,
                 unchanged=None, intervene=None, deferred=None):
    """Answer only an expected, mapped Centerline close prompt, via its real controls."""
    import tkinter as tk

    replies, errors = [], []
    if action is None:
        yield replies
        return
    signature = app._run_input_signature()
    baseline = app._car_baseline
    labels = {"save": "Save setup", "discard": "Discard", "cancel": "Cancel"}
    limit = None if deferred is not None else time.monotonic() + 5

    def prompts():
        return [w for w in root.winfo_children()
                if isinstance(w, tk.Toplevel) and w.title() == "Unsaved Centerline setup"]

    def again():
        nonlocal timer
        timer = root.after(15, answer)

    def answer():
        nonlocal limit
        try:
            windows = prompts()
            if deferred is not None:
                # During an active comparison the root must keep waiting.
                # The existing supervisor deadline still bounds the worker.
                if deferred._comparison is not None:
                    assert not windows
                    again()
                    return
                if limit is None:
                    limit = time.monotonic() + 5
            if limit is None or time.monotonic() >= limit:
                raise TimeoutError(("Unresolved Centerline close prompt", action))
            if not windows or not windows[0].winfo_viewable() or windows[0].grab_current() is not windows[0]:
                again()
                return
            dialog, = windows
            controls = list(_descendants(dialog))
            field, = (w for w in controls if isinstance(w, tk.Entry))
            preview, = (w for w in controls if isinstance(w, tk.Text))
            buttons = {w.cget("text"): w for w in controls if isinstance(w, tk.Button)}
            if (not all(w.winfo_viewable() and min(w.winfo_width(), w.winfo_height()) > 1
                        for w in (field, preview))
                    or any(not w.winfo_viewable() or w.winfo_width() < w.winfo_reqwidth()
                           or w.winfo_height() < w.winfo_reqheight() for w in buttons.values())):
                again()
                return
            _fitted(field, "Exit setup name", natural=False)
            _fitted(preview, "Exit setup preview", natural=False)
            assert preview.cget("state") == "disabled"
            text = preview.get("1.0", "end-1c")
            if disabled:
                assert "Cannot save setup:" in text
            else:
                assert app.course_spec.label in text and field.cget("state") == "normal"
                assert all(item in text for item in (
                    f"{app.inputs['solver_step_m'].get()} m", f"{app.inputs['torque_request_percent'].get()}%",
                    f"{app.inputs['road_grip_percent'].get()}%",
                ))
            for key, label in labels.items():
                _fitted(buttons[label], ("Exit setup", label))
                assert buttons[label].cget("state") == ("disabled" if disabled and key == "save" else "normal")
            assert app._run_input_signature() == signature and app._car_baseline == baseline
            if unchanged is not None:
                unchanged()
            if empty_name:
                assert field.get() == "" and action == "cancel"
                if not replies:
                    buttons["Save setup"].invoke()
                    replies.append("refused")
                    again()
                    return
                notice, = (w for w in controls if isinstance(w, tk.Label)
                           and "Choose a setup name" in w.cget("text"))
                if not notice.winfo_viewable() or notice.winfo_height() < notice.winfo_reqheight():
                    again()
                    return
                _fitted(notice, "Invalid setup name")
            if action == "save":
                assert name and not disabled
                _edit(field, name)
            if intervene is not None:
                intervene()
            buttons[labels[action]].invoke()
            assert not dialog.winfo_exists(), ("Close decision did not dismiss", action)
            replies.append(action)
        except (AssertionError, AttributeError, KeyError, OSError, ValueError, tk.TclError) as error:
            errors.append(error)
            for window in prompts():
                window.tk.call(window.protocol("WM_DELETE_WINDOW"))
            if deferred is not None:
                root.quit()

    timer = root.after(15, answer)
    try:
        yield replies
    finally:
        if not app._closed:
            root.after_cancel(timer)
    assert replies == (["refused", action] if empty_name else [action]) and not errors, (action, replies, errors)
    if not app._closed:
        assert not prompts() and app._run_input_signature() == signature and app._car_baseline == baseline
    if action == "cancel":
        assert not app._closed and app._root_close is None
        assert app.status_text.get() == "Close cancelled. Your edits are still open."
    elif intervene is None and action == "discard" and deferred is not None:
        assert app._closed


def _setup_home():
    home = Path.cwd().resolve(strict=True)
    assert home.name.startswith("lapsim-setup-")
    _check_garage_environment(home)
    return home


def _setup_dialog(root, app, case, *, intervene=None, joint=False, dependency=None, inspect_list=None,
                  circle=False, request=None, cell_size=None, peer_row=None):
    """Use the visible controls and the dialog's nested Tk event loop."""
    import tkinter as tk

    from lapsim.ui.course_catalog import COURSE_OPTIONS, SYNTHETIC_DEMO_COURSE_ID

    saving = case in ("save", "save_cancel")
    verb = "Save" if saving else "Restore"
    button = app.save_setup_button if saving else app.restore_setup_button
    _show_setting(app, {}, "setup", button)
    assert button.cget("text") == verb + " setup…" and button.cget("state") == "normal"
    course = next(c.label for c in COURSE_OPTIONS if c.course_id == SYNTHETIC_DEMO_COURSE_ID)
    if circle:
        course = next(c.label for c in app.course_options if c.course_id == _PORTABLE_ID)
        dependency = (_PORTABLE_NAME, ("Saved: Current +75 kg", "128 cells", "max 0.5 m"))
    previous = app._run_input_signature(), app._car_baseline, app.saved_profiles.copy()
    cancel = case in ("save_cancel", "cancel", "dirty_cancel", "damaged")
    replies, errors = [], []

    def dialogs():
        return [w for w in root.winfo_children()
                if isinstance(w, tk.Toplevel) and w.title() == verb + " Centerline setup"]

    def dismiss():
        for dialog in dialogs():
            if not errors:
                errors.append("Setup prompt did not close")
            dialog.tk.call(dialog.protocol("WM_DELETE_WINDOW"))

    def answer():
        nonlocal pending
        try:
            if time.monotonic() >= limit:
                raise TimeoutError(("Setup dialog did not map and fit", case))
            windows = dialogs()
            if not windows or not windows[0].winfo_viewable() or windows[0].grab_current() is not windows[0]:
                pending = root.after(15, answer)
                return
            dialog, = windows
            widgets = list(_descendants(dialog))
            body, = (w for w in widgets if isinstance(w, tk.Text))
            buttons = {w.cget("text"): w for w in widgets if isinstance(w, tk.Button)}
            field, = (w for w in widgets if isinstance(w, tk.Entry if saving else tk.Listbox))
            if (not all(w.winfo_viewable() and min(w.winfo_width(), w.winfo_height()) > 1 for w in (field, body))
                    or any(not w.winfo_viewable() or w.winfo_width() < w.winfo_reqwidth()
                           or w.winfo_height() < w.winfo_reqheight() for w in buttons.values())):
                pending = root.after(15, answer)
                return
            for widget in (field, body, buttons[verb], buttons["Cancel"]):
                _fitted(widget, (case, widget.winfo_class()), natural=isinstance(widget, tk.Button))
            assert buttons["Cancel"].cget("state") == "normal"
            if inspect_list is not None:
                assert case == "cancel" and isinstance(field, tk.Listbox)
                inspect_list(field, body, buttons[verb])
                assert (app._run_input_signature(), app._car_baseline, app.saved_profiles) == previous
                replies.append(sha256(body.get("1.0", "end-1c").encode()).hexdigest())
                buttons["Cancel"].invoke()
                return
            if isinstance(field, tk.Entry):
                _edit(field, dependency[0] if dependency is not None else _SETUP_NAME)
            else:
                assert not field.curselection() and buttons[verb].cget("state") == "disabled"
                if peer_row is None:
                    assert field.size() == 1
                    index = 0
                else:
                    rows, index = peer_row
                    assert dependency and case in ("cancel", "restore") and list(field.get(0, "end")) == rows
                if dependency is not None:
                    assert dependency[0] in field.get(index)
                elif joint:
                    assert _JOINT_SETUP in field.get(0)
                else:
                    assert ("Unavailable" if case == "damaged" else _SETUP_NAME) in field.get(0)
                field.selection_set(index)
                field.event_generate("<<ListboxSelect>>")
                assert field.curselection() == (index,)
                if peer_row is not None:
                    assert body.get("1.0", "1.end") == f"Before readback · {field.get(index)[:12]}"
            assert body.cget("state") == "disabled"
            text = body.get("1.0", "end-1c")
            if case == "damaged":
                assert text.startswith("Cannot restore") and buttons[verb].cget("state") == "disabled"
            else:
                assert buttons[verb].cget("state") == "normal"
                parts = ((app.profile_id_to_display["prius_2026_le"], course, "392 cells", "max 1 m",
                          "80%", "100%", *_garage_values().values()) if joint else
                         (_SETUP_CAR, course, "785 cells", "0.25 m", "75%", "85%", "1550.25"))
                if dependency is not None:
                    parts = (course, "80%", "100%", *dependency[1])
                if request is not None:
                    assert case == "save_cancel" and request in ("0", "75", "100")
                    assert f"Driver request {request}% · uniform grip 85%" in text.splitlines()
                    parts = (_SETUP_CAR, course, "785 cells", "0.25 m", f"{request}%", "85%", "1550.25")
                if cell_size is not None:
                    raw, count = cell_size
                    assert case == "save_cancel" and request is None
                    assert f"Centerline · {count} cells · max {raw} m" in text.splitlines()
                    parts = (_SETUP_CAR, course, f"{count} cells", f"{raw} m", "75%", "85%", "1550.25")
                for part in parts:
                    assert part in text, (case, part)
            assert (app._run_input_signature(), app._car_baseline, app.saved_profiles) == previous
            if intervene is not None:
                intervene()
            replies.append(sha256(text.encode()).hexdigest())
            buttons["Cancel" if cancel else verb].invoke()
        except (AssertionError, AttributeError, KeyError, OSError, ValueError, tk.TclError) as exc:
            errors.append(exc)
            dismiss()

    limit = time.monotonic() + 5
    pending = root.after(15, answer)
    guard = root.after(5500, dismiss)
    try:
        button.invoke()
    finally:
        root.after_cancel(pending)
        root.after_cancel(guard)
    root.update()
    assert not dialogs() and len(replies) == 1 and not errors, (case, errors)
    assert app._lap_job is None and not app.run_in_progress and not app._closed
    if case != "restore":
        assert (app._run_input_signature(), app._car_baseline, app.saved_profiles) == previous
    if not cancel:
        status = app.status_text.get()
        expected = {"save": "Setup saved", "restore": "Setup restored"}.get(case, "Setup: ")
        assert app.status_label.cget("text") == status and status.startswith(expected), (case, status)
        reason = {
            "missing": "missing", "changed_source": "source car", "missing_source": "source car",
            "changed_course": "imported course has changed",
            "ambiguous_course": "conflicts",
            "dirty_car": "car edits", "unfinished": "cell size",
        }
        if case in reason:
            assert reason[case] in status.casefold(), (case, status)
        _fitted(app.status_label, "Setup feedback")
    return replies[0]


def _run_restored_lap(root, app, runs, *, on_start=None):
    """Dispatch the current form unchanged and consume its own completed save."""
    from lapsim.experiments import RunRecord

    assert app.run_button.cget("state") == "normal"
    _fitted(app.run_button, "Run restored setup")
    before = _edit_snapshot(runs)
    app.run_button.invoke()
    job = app._lap_job
    assert job is not None and job.kind == "single" and app.run_in_progress
    if on_start is not None:
        on_start(job)

    def observe():
        if app.run_in_progress:
            root.after(20, observe)
        else:
            root.quit()

    root.after(20, observe)
    root.mainloop()
    assert not job.worker.is_alive() and job.terminal[2] is None
    assert app._lap_job is None and not app.run_in_progress and app.result_queue.empty()
    result, receipt = app._last_result, app._displayed_save_receipt
    assert result.completed and receipt is not None and app.driver_playback is not None
    assert app._displayed_run_records == (("Lap result", receipt.run_id),)
    assert receipt.path == runs / f"{receipt.run_id}.json" and receipt.path not in before
    after = _edit_snapshot(runs)
    raw, _ = after.pop(receipt.path)
    assert after == before and len(raw) == receipt.byte_count and sha256(raw).hexdigest() == receipt.file_sha256
    record = RunRecord.load(receipt.path).to_dict()
    summary, trace = record["result"], record["telemetry"]
    assert summary["completed_laps"] == 1 and summary["status"] == "completed"
    assert len(trace["channels"]) == 198
    assert summary["lap_times_s"] == [result.lap_times_s[0]] and summary["pack_energy_kwh"] == result.pack_energy_kwh
    lap = {
        "run_id": receipt.run_id, "file_sha256": receipt.file_sha256, "byte_count": receipt.byte_count,
        "cells": trace["sample_count"], "channels": len(trace["channels"]),
        "lap_s": result.lap_times_s[0], "kwh": result.pack_energy_kwh,
        "final_soc": summary["final_state_of_charge"], "start_mps": summary["starting_speed_mps"],
        "end_mps": summary["ending_speed_mps"], "distance_m": summary["accepted_distance_m"],
        "peak_mps": max(trace["channels"]["vehicle.speed_mps"]["values"]),
        "telemetry_sha256": sha256(json.dumps(trace, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
    }
    return lap, record, receipt


def _setup_lap(root, app, profile, runs):
    """Check the controls *as restored*, without refilling any field before Run."""
    from dataclasses import asdict

    from lapsim.ui.course_catalog import SYNTHETIC_DEMO_COURSE_ID

    assert app.course_spec.course_id == SYNTHETIC_DEMO_COURSE_ID and app.course_var.get() == app.course_spec.label
    assert app.profile_var.get() == app.profile_id_to_display[profile.profile_id]
    assert app._car_baseline == app._car_text() and app.driving_mode_var.get() == "Centerline (default)"
    assert app._read_run_inputs() == (profile.setup(0.75), 0.25, 0.75) and app._read_road_grip_multiplier() == 0.85
    assert app.cell_count_text.get() == "Centerline grid: 785 cells"
    lap, record, receipt = _run_restored_lap(root, app, runs)
    settings, trace = record["settings"], record["telemetry"]
    assert record["run_id"] == receipt.run_id and settings["profile_id"] == profile.profile_id
    assert settings["track"]["id"] == SYNTHETIC_DEMO_COURSE_ID and "path_planning" not in settings
    assert settings["solver"]["requested_maximum_cell_length_m"] == 0.25
    assert settings["driver"]["torque_request_fraction"] == 0.75
    assert settings["conditions"]["road_grip_multiplier"] == 0.85
    assert record["configuration"]["user_overrides"] == asdict(profile.setup(0.75))
    assert trace["sample_count"] == settings["track"]["cell_count"] == _SETUP_CELLS
    assert len(trace["sample_time_s"]) == len(trace["sample_distance_m"]) == _SETUP_CELLS
    assert all(len(ch["values"]) == _SETUP_CELLS for ch in trace["channels"].values())
    # Frozen #226 Linux reference. Use existing replay bounds across OSes,
    # and exact telemetry equality between the two runs on this host.
    for field, reference, tolerance in (
        ("lap_s", 18.49164948875218, 0.01), ("kwh", 0.04358707451351725, 1e-5),
        ("final_soc", 0.9987071247337975, 1e-5), ("start_mps", 13.732979994945183, 0.01),
        ("end_mps", 9.740147235244903, 0.01),
        # Peak of the 785 recorded cell ends excludes the initial state.
        ("peak_mps", 13.711488786426553, 0.01),
        ("distance_m", 195.3982236861558, 1e-8),
    ):
        assert abs(lap[field] - reference) <= tolerance, (field, lap[field], reference)
    return lap


def _setup_restore(root, app, runs, profile, setup):
    from lapsim.ui.course_catalog import COURSE_OPTIONS, DEFAULT_COURSE_ID

    store = app.profile_store.path
    _show_setting(app, {}, "profile", app.profile_menu)
    _switch_profile(root, app, profile.profile_id, None)
    control, retained = _current_lap(root, app, runs, profile)
    records = _edit_snapshot(runs)
    garage, document = _current_stamp(store), _current_stamp(setup)
    assert garage is not None and document is not None
    originals = _edit_snapshot(setup.parent)
    previews = {}

    def intact():
        assert _current_stamp(store) == garage and _current_stamp(setup) == document
        assert _edit_snapshot(setup.parent) == originals
        assert _edit_snapshot(runs) == records

    def exercise(case, path, invalid=None):
        # Move the original aside intact. Any malformed bytes belong only
        # to this fixture. The other cases intervene after valid selection.
        parked = _setup_home() / (case + "-original")
        assert path.resolve(strict=True) == path and not parked.exists()
        injected = []

        def replace_in_fixture():
            intact()
            path.rename(parked)
            if invalid is not None:
                with path.open("xb") as output:
                    assert output.write(invalid) == len(invalid)
            injected.append(_current_stamp(path))

        if case == "damaged":
            replace_in_fixture()
            previews[case] = _setup_dialog(root, app, case)
        elif case == "exit_source":
            # Change only the fixture's source car *after* the exit preview.
            # The earlier plot, files and form must survive the refused save.
            with _setup_close(root, app, "save", name="Rejected source", unchanged=retained,
                              intervene=replace_in_fixture):
                root.tk.call(root.protocol("WM_DELETE_WINDOW"))
            root.update()
            assert not app._closed and app._root_close is None
            status = app.status_text.get()
            assert status.startswith("LapSim stayed open.") and "source car changed" in status, status
            assert app.status_label.cget("text") == status and app.run_button.cget("state") == "normal"
            _fitted(app.status_label, "Setup source changed")
            retained()
        else:
            previews[case] = _setup_dialog(root, app, case, intervene=replace_in_fixture)
        assert injected == [_current_stamp(path)]
        if invalid is not None:
            path.rename(_setup_home() / (case + "-injected"))
        parked.rename(path)
        intact()
        retained()

    with _setup_close(root, app, "cancel", empty_name=True, unchanged=retained):
        root.tk.call(root.protocol("WM_DELETE_WINDOW"))
    retained()
    intact()
    previews["cancel"] = _setup_dialog(root, app, "cancel")
    retained()
    intact()
    exercise("damaged", setup, b"[]")
    exercise("missing", setup)
    changed = json.loads(garage[0])
    car, = changed["profiles"]
    car["inputs"]["mass_kg"] += 1.0
    exercise("exit_source", store, (json.dumps(changed, indent=2) + "\n").encode())
    exercise("changed_source", store, (json.dumps(changed, indent=2) + "\n").encode())
    exercise("missing_source", store)

    # Entering edits normally retires the plot. Neither cancelling nor a
    # refused restore may alter unfinished strings or discard the saved lap.
    mass = app.entry_by_key["mass_kg"]
    _show_setting(app, {}, "mass", mass)
    original = mass.get()
    _edit(mass, "1551.000")
    root.update()
    assert app._last_result is app._displayed_save_receipt is None
    previews["dirty_cancel"] = _setup_dialog(root, app, "dirty_cancel")
    previews["dirty_car"] = _setup_dialog(root, app, "dirty_car")
    assert mass.get() == "1551.000"
    _show_setting(app, {}, "mass", mass)
    _edit(mass, original)
    root.update()
    assert app._car_text() == app._car_baseline
    _show_setting(app, {}, "profile", app.profile_menu)
    _switch_profile(root, app, "prius_2026_le", None)
    _show_setting(app, {}, "course", app.course_menu)
    _select(app.course_menu, next(c.label for c in COURSE_OPTIONS if c.course_id == DEFAULT_COURSE_ID))
    step = app.entry_by_key["solver_step_m"]
    _edit(step, "1e-")
    root.update()
    with _setup_close(root, app, "cancel", disabled=True, unchanged=intact):
        root.tk.call(root.protocol("WM_DELETE_WINDOW"))
    assert step.get() == "1e-" and app.run_button.cget("state") == "normal"
    intact()
    previews["unfinished"] = _setup_dialog(root, app, "unfinished")
    assert step.get() == "1e-" and app.course_spec.course_id == DEFAULT_COURSE_ID
    intact()
    _edit(step, "5")
    root.update()
    previews["restore"] = _setup_dialog(root, app, "restore")
    assert all(digest == previews["restore"] for case, digest in previews.items() if case != "damaged")
    assert previews["damaged"] != previews["restore"]
    intact()
    restored = _setup_lap(root, app, profile, runs)
    print("SETUP_VETO=" + json.dumps({
        "control_id": control["run_id"], "setup_id": setup.stem, "empty_name_refused": True,
        "cancelled": True, "stale_source_refused": True, "prior_preserved": True, "unfinished_disabled": True,
    }))
    return {
        "restored": restored, "previews": previews, "control_id": control["run_id"],
        "prior_preserved": True, "dirty_preserved": True, "damaged_refused": True,
        "missing_refused": True, "source_change_refused": True, "source_missing_refused": True,
    }


def _driver_request_checks(root, app, runs, profile, setup, lap, save_preview):
    """Use the real controls on the just-saved lap before the fresh Restore process."""
    start = time.monotonic()
    key = "torque_request_percent"
    entry = app.entry_by_key[key]
    store = app.profile_store.path
    files = _current_stamp(store), _edit_snapshot(setup.parent), _edit_snapshot(runs)
    original = {k: v.get() for k, v in app.inputs.items()}
    launch = app.run_started_at, app._result_generation
    assert original[key] == "75" and launch[0] > 0
    assert app.driving_mode_var.get() == "Centerline (default)"

    def idle():
        # Check before processing any queued results as well as after the Tk turn.
        assert app._lap_job is None and not app.run_in_progress and app.result_queue.empty()
        assert app._active_run_input_signature is None
        assert (app.run_started_at, app._result_generation) == launch

    def intact(raw):
        idle()
        assert entry.get() == raw and {k: v.get() for k, v in app.inputs.items()} == {**original, key: raw}
        assert app.profile_var.get() == app.profile_id_to_display[profile.profile_id]
        assert (_current_stamp(store), _edit_snapshot(setup.parent), _edit_snapshot(runs)) == files

    def traces():
        return [(line.get_label(), line.get_xydata().tobytes()) for line in app.speed_ax.lines]

    app.tab_buttons["Analysis"].invoke()
    root.update()
    result, playback, receipt = app._last_result, app.driver_playback, app._displayed_save_receipt
    assert result.completed and playback is not None and receipt.run_id == lap["run_id"]
    assert any(len(line.get_xdata()) == _SETUP_CELLS for line in app.speed_ax.lines)
    displayed = traces()
    previews = {"75": _setup_dialog(root, app, "save_cancel", request="75")}
    assert previews["75"] == save_preview
    assert app.canvas_widget.winfo_viewable() and traces() == displayed
    assert app._last_result is result and app.driver_playback is playback
    assert app._displayed_save_receipt is receipt and app._displayed_run_records == (("Lap result", receipt.run_id),)
    intact("75")

    controls = {
        "run": (app.run_button, "Run one lap"), "step": (app.step_lap_button, "Step lap"),
        "compare": (app.compare_button, "Run comparison"), "save": (app.save_setup_button, "Save setup…"),
    }
    refused = {}
    reveal = {}
    pair = ["prius_2026_le", profile.profile_id]
    for raw in ("100.000000000000001", "-1e-400", "1e-323", "1e-"):
        _show_setting(app, {}, key, entry)
        _edit(entry, raw)
        root.update()
        # A genuine edit retires the previous plot, but never its saved bytes.
        assert app._last_result is app.driver_playback is app._displayed_save_receipt is None
        assert not app._displayed_run_records
        if not refused:
            for menu, car in zip((app.compare_a_menu, app.compare_b_menu), pair, strict=True):
                _fitted(menu, "Compare selector", natural=False)
                _select(menu, app.profile_id_to_display[car])
            root.update()
            # Scroll the request away where the host has a constrained viewport.
            bar = app.settings_scrollbar
            for edge in (1.0, 0.0):
                bar.tk.call(bar.cget("command"), "moveto", edge)
                root.update_idletasks()
                viewport = _rect(app.settings_canvas)
                if _rect(entry)[1] < viewport[1] or _rect(entry)[3] > viewport[3]:
                    reveal["before"] = [_rect(entry), viewport]
                    break
            assert "before" in reveal, "Expected request outside the scrolled viewport"
        assert [app.profile_display_to_id[v.get()] for v in (app.compare_a_var, app.compare_b_var)] == pair
        assert pair[0] != pair[1] and app.saved_profiles[pair[1]] == profile
        signature = app._run_input_signature()
        feedback = {}
        reason = ("Finish the driver request entry." if raw == "1e-" else
                  "Driver request must be representable from 0 to 100%.")
        for action, (button, label) in controls.items():
            if action == "save":
                _show_setting(app, {}, "setup", button)
            _fitted(button, action)
            assert button.cget("text") == label and button.cget("state") == "normal"
            writes = []
            # Consecutive refusals can display identical text. Observe each real write.
            token = app.status_text.trace_add("write", lambda *_, log=writes: log.append(app.status_text.get()))
            try:
                button.invoke()
                idle()
            finally:
                app.status_text.trace_remove("write", token)
            root.update()
            expected = ("Setup: " if action == "save" else "") + reason
            actual = app.status_text.get()
            assert writes and writes[-1] == actual == expected, (raw, action, writes, actual)
            assert app.status_label.cget("text") == actual and app._run_input_signature() == signature
            _fitted(app.status_label, (action, "refusal"))
            shown = _fitted(entry, (action, "request"), natural=False)
            if not refused and action == "run":
                reveal["after"] = [shown, _rect(app.settings_canvas)]
            feedback[action] = actual
            intact(raw)
        refused[raw] = feedback

    # The reviewed 75% setup must not replace the incomplete draft.
    refused_preview = _setup_dialog(root, app, "request_invalid")
    assert app.status_text.get() == "Setup: Finish the driver request entry."
    intact("1e-")
    for raw, fraction in (("0", 0.0), ("100", 1.0), ("75", 0.75)):
        _show_setting(app, {}, key, entry)
        _edit(entry, raw)
        root.update()
        assert app._read_run_inputs() == (profile.setup(fraction), 0.25, fraction)
        if raw != "75":
            previews[raw] = _setup_dialog(root, app, "save_cancel", request=raw)
        intact(raw)
    assert len(set(previews.values())) == 3
    return {
        "setup_id": setup.stem, "first_run_id": receipt.run_id, "first_sha256": receipt.file_sha256,
        "telemetry_sha256": lap["telemetry_sha256"], "comparison": pair, "refused": refused,
        "previews": previews, "restore_refused_preview": refused_preview, "reveal": reveal,
        "elapsed_ms": round((time.monotonic() - start) * 1000, 3), "cancel_kept_plot": True,
        "retired_after_edit": True, "files_unchanged": True, "launch_unchanged": True,
    }


def _cell_size_checks(root, app, runs, profile, setup, requests):
    """Check each live entry point against the grid hint and the saved v1 setup."""
    from math import ceil

    start = time.monotonic()
    key = "solver_step_m"
    entry = app.entry_by_key[key]
    hint, = (item for item in entry.master.winfo_children()
             if item.winfo_class() == "Label" and str(item.cget("textvariable")) == str(app.cell_count_text))
    store = app.profile_store.path
    files = _current_stamp(store), _edit_snapshot(setup.parent), _edit_snapshot(runs)
    saved = files[1][setup][0]
    assert sha256(saved).hexdigest() == setup.stem == requests["setup_id"]
    assert json.loads(saved)["format"] == "lapsim.centerline.v1"
    record = runs / (requests["first_run_id"] + ".json")
    assert sha256(files[2][record][0]).hexdigest() == requests["first_sha256"]
    original = {k: v.get() for k, v in app.inputs.items()}
    assert original == json.loads(saved)["setup"]["inputs"] and original[key] == "0.25"
    launch = app.run_started_at, app._result_generation
    baseline = app._car_baseline, app._setup_baseline
    pair = ["prius_2026_le", profile.profile_id]
    assert pair == requests["comparison"] and pair[0] != pair[1]
    assert app.driving_mode_var.get() == "Centerline (default)"

    def idle():
        assert app._lap_job is None and not app.run_in_progress and app.result_queue.empty()
        assert app._active_run_input_signature is None and (app.run_started_at, app._result_generation) == launch

    def intact(raw):
        idle()
        assert (app._car_baseline, app._setup_baseline) == baseline
        assert entry.get() == raw and {k: v.get() for k, v in app.inputs.items()} == {**original, key: raw}
        assert app.profile_var.get() == app.profile_id_to_display[profile.profile_id]
        assert [app.profile_display_to_id[v.get()] for v in (app.compare_a_var, app.compare_b_var)] == pair
        assert app.saved_profiles[pair[1]] == profile
        assert app._last_result is app.driver_playback is app._displayed_save_receipt is None
        assert not app._displayed_run_records
        assert (_current_stamp(store), _edit_snapshot(setup.parent), _edit_snapshot(runs)) == files

    # The second budget case passes a whole-course length estimate, but not
    # the real per-arc subdivision required for this synthetic loop.
    coarse = ceil(app.track.length_m / 0.0391)
    refined = sum(ceil(length / 0.0391) for length in app.track.cell_length_m)
    assert coarse <= 5000 < refined == 5096
    invalid_hint = "Enter a valid size within the 5,000-cell limit"
    printable = "Use 1 to 512 printable characters for Cell size (max)."
    positive = "Cell size (max) must be finite and above 0 m."
    budget = "This Cell size (max) would exceed the 5000-cell compute cap."
    controls = {
        "run": (app.run_button, "Run one lap"), "step": (app.step_lap_button, "Step lap"),
        "compare": (app.compare_button, "Run comparison"), "save": (app.save_setup_button, "Save setup…"),
        "restore": (app.restore_setup_button, "Restore setup…"),
    }
    refused = {}
    restore_preview = _setup_dialog(root, app, "cancel")
    assert restore_preview == requests["restore_refused_preview"]
    intact("0.25")
    for raw, reason in (
        ("0.5\u00a0", printable), ("0" * 510 + "0.5", printable),
        ("1e-", "Enter a number for Cell size (max)."), ("NaN", positive), ("0", positive),
        ("200", "Cell size (max) must be within the course length."), ("0.01", budget), ("0.0391", budget),
    ):
        _edit(entry, raw)
        root.update()
        assert hint.cget("text") == app.cell_count_text.get() == invalid_hint, raw
        _fitted(hint, "invalid cell hint")
        # Fail before invoking any worker control if the shared preflight disagrees.
        try:
            app._read_run_settings()
        except ValueError as exc:
            assert str(exc) == reason, (raw, str(exc))
        else:
            raise AssertionError(("Unexpectedly accepted cell size", raw))
        signature = app._run_input_signature()
        if not refused:
            assert _setup_dialog(root, app, "cancel") == restore_preview
            intact(raw)
        feedback = {}
        for action, (button, label) in controls.items():
            if action == "save":
                _show_setting(app, {}, "setup", button)
            if action != "restore":
                _fitted(button, action)
            assert button.cget("text") == label and button.cget("state") == "normal"
            writes = []
            token = app.status_text.trace_add("write", lambda *_, log=writes: log.append(app.status_text.get()))
            try:
                if action == "restore":
                    assert _setup_dialog(root, app, "cell_invalid") == restore_preview
                else:
                    button.invoke()
                idle()
            finally:
                app.status_text.trace_remove("write", token)
            root.update()
            expected = ("Setup: " if action in ("save", "restore") else "") + reason
            actual = app.status_text.get()
            assert writes and writes[-1] == actual == expected, (raw, action, writes, actual)
            assert app.status_label.cget("text") == actual and app._run_input_signature() == signature
            assert hint.cget("text") == invalid_hint
            _fitted(app.status_label, (action, "refusal"))
            _fitted(entry, (action, "cell size"), natural=False)
            # Tk's last focus request within this window, independent of OS activation.
            assert root.focus_lastfor() is entry, (raw, action, root.focus_lastfor())
            feedback[action] = actual
            intact(raw)
        refused[raw] = feedback

    previews = {}
    for raw, count in ((" 0.5 ", 392), (" 0.25 ", 785), ("0.25", 785)):
        _edit(entry, raw)
        root.update()
        assert hint.cget("text") == app.cell_count_text.get() == f"Centerline grid: {count:,} cells"
        _fitted(hint, "valid cell hint")
        assert app._read_run_inputs() == (profile.setup(0.75), float(raw), 0.75)
        previews[raw] = _setup_dialog(root, app, "save_cancel", cell_size=(raw, count))
        intact(raw)
    assert previews["0.25"] == requests["previews"]["75"] and len(set(previews.values())) == 3

    # A draft that cannot be represented in a setup or instantiated by
    # the vehicle model must also fail Save current before its name prompt.
    garage = {}
    for field, text, message in (
        ("mass_kg", "1550.25\u00a0", "Mass (kg) must be a finite, positive number. "
         "Use 1 to 512 printable characters for each car input."),
        ("top_speed_kph", "5e-324", "Car inputs are outside the model range. Check speed, power and dimensions."),
    ):
        widget = app.entry_by_key[field]
        _show_setting(app, {}, field, widget)
        _edit(widget, text)
        root.update()
        status = _current_prompt(root, app, None, error=message)
        assert widget.get() == text and status == "Garage save: " + message
        garage[field] = [text, status]
        _show_setting(app, {}, field, widget)
        _edit(widget, original[field])
        root.update()
        intact("0.25")
    return {
        "setup_id": setup.stem, "first_run_id": record.stem, "first_sha256": requests["first_sha256"],
        "comparison": pair, "refused": refused, "invalid_hint": invalid_hint, "previews": previews,
        "restore_preview": restore_preview, "estimated_cells": coarse, "refined_cells": refined,
        "garage_refused": garage,
        "tk_focus_lastfor": key, "files_unchanged": True, "launch_unchanged": True, "cancel_kept_inputs": True,
        "elapsed_ms": round((time.monotonic() - start) * 1000, 3),
    }


def _setup_session(root, app, saving):
    from dataclasses import asdict, replace

    from lapsim.experiments import default_run_directory
    from lapsim.ui.course_catalog import COURSE_OPTIONS, SYNTHETIC_DEMO_COURSE_ID
    from lapsim.ui.presets import VehicleSetup

    home = _setup_home()
    runs = default_run_directory()
    store = app.profile_store.path
    assert store == store.resolve() == home / "local/LapSim/car_profiles.json"
    assert runs == runs.resolve() == home / ("local" if os.name == "nt" else "xdg") / "LapSim/runs"
    folder = store.parent / "centerline_setups"
    assert folder.resolve() == folder and not _edit_snapshot(runs)
    if saving:
        assert _current_stamp(store) is None and not _edit_snapshot(folder)
        mass = app.entry_by_key["mass_kg"]
        _show_setting(app, {}, "mass", mass)
        _edit(mass, str(_SETUP_MASS_KG))
        _current_prompt(root, app, _SETUP_CAR)
    profile, = app.profile_store.list_profiles()
    assert profile.name == _SETUP_CAR and profile.setup() == replace(VehicleSetup(), mass_kg=_SETUP_MASS_KG)
    garage = _current_stamp(store)
    assert garage is not None
    preview = None
    if saving:
        _show_setting(app, {}, "course", app.course_menu)
        _select(app.course_menu, next(c.label for c in COURSE_OPTIONS if c.course_id == SYNTHETIC_DEMO_COURSE_ID))
        for key, value in _SETUP_INPUTS.items():
            field = app.entry_by_key[key]
            if key != "solver_step_m":
                _show_setting(app, {}, key, field)
            _edit(field, value)
        root.update()
        _setup_dialog(root, app, "save_cancel")
        assert not _edit_snapshot(folder) and _current_stamp(store) == garage
        preview = _setup_dialog(root, app, "save")
        assert not _edit_snapshot(runs) and _current_stamp(store) == garage
    setups = _edit_snapshot(folder)
    setup, = setups
    assert setup.suffix == ".json" and len(setup.stem) == 64 and bytes.fromhex(setup.stem).hex() == setup.stem
    assert sha256(setups[setup][0]).hexdigest() == setup.stem
    document = json.loads(setups[setup][0].decode("utf-8"))
    assert document["format"] == "lapsim.centerline.v1" and document["name"] == _SETUP_NAME
    configuration = document["setup"]
    assert configuration["profile_id"] == profile.profile_id and configuration["course_id"] == SYNTHETIC_DEMO_COURSE_ID
    assert configuration["cells"] == _SETUP_CELLS
    assert all(configuration["inputs"][k] == v for k, v in _SETUP_INPUTS.items())
    output = {
        "profile": asdict(profile), "inputs": _SETUP_INPUTS, "setup_id": setup.stem,
        "setup_sha256": sha256(setups[setup][0]).hexdigest(), "profile_sha256": sha256(garage[0]).hexdigest(),
    }
    if saving:
        assert preview and configuration["inputs"] == {key: item.get() for key, item in app.inputs.items()}
        output.update(first=_setup_lap(root, app, profile, runs), save_cancelled=True, save_preview=preview)
        requests = _driver_request_checks(root, app, runs, profile, setup, output["first"], preview)
        print("REQUEST_CHECKS=" + json.dumps(requests, separators=(",", ":")))
        cells = _cell_size_checks(root, app, runs, profile, setup, requests)
        print("CELL_CHECKS=" + json.dumps(cells, separators=(",", ":")))
    else:
        output.update(_setup_restore(root, app, runs, profile, setup))
        assert configuration["inputs"] == {key: item.get() for key, item in app.inputs.items()}
    assert _edit_snapshot(folder) == setups and _current_stamp(store) == garage
    print("SETUP_SESSION=" + json.dumps(output))


def _garage(root, mode):
    """Run each phase with a new interpreter and a real Tk root."""
    from dataclasses import replace
    import tkinter as tk

    from lapsim.ui.app import LapSimDesktop
    from lapsim.ui.course_catalog import COURSE_OPTIONS, SYNTHETIC_DEMO_COURSE_ID
    from lapsim.ui.garage import CAR_INPUT_KEYS, ProfileStore, default_profile_path
    from lapsim.ui.presets import VehicleSetup

    store = default_profile_path().resolve()
    assert store.is_relative_to(Path.cwd().resolve(strict=True))
    assert default_profile_path().is_absolute()
    original = None
    if mode in ("--garage-review-live", "--garage-review-reopen"):
        from lapsim.experiments import default_run_directory

        home = _review_home()
        runs = default_run_directory()
        assert store == default_profile_path() == home / "local/LapSim/car_profiles.json"
        assert runs == runs.resolve() == home / ("local" if os.name == "nt" else "xdg") / "LapSim/runs"
        if mode == "--garage-review-live":
            assert _current_stamp(store) is None and not _edit_snapshot(runs)
            seed = VehicleSetup()
            ProfileStore(store).save("Review +75 kg", replace(seed, mass_kg=seed.mass_kg + 75))
        else:
            assert _current_stamp(store) is not None
    if mode in ("--garage-delete-pair", "--garage-delete-reopen"):
        from lapsim.experiments import default_run_directory

        home = _delete_home()
        assert store == default_profile_path() == home / "local/LapSim/car_profiles.json"
        assert default_run_directory().resolve() == home / ("local" if os.name == "nt" else "xdg") / "LapSim/runs"
        if mode == "--garage-delete-pair":
            assert not store.exists() and not store.is_symlink()
            assert not _edit_snapshot(default_run_directory())
            seed_store = ProfileStore(store)
            base = VehicleSetup()
            for label, offset in (("Prius +75 kg", 75), ("Untouched Prius", 25),
                                  ("Discard case", 30), ("Clean case", 40),
                                  ("Vanishing A", 60), ("Temporary pair", 50)):
                seed_store.save(label, replace(base, mass_kg=base.mass_kg + offset))
        else:
            assert store.is_file() and store.stat().st_nlink == 1
    if mode in ("--damaged", "--garage-damaged"):
        store.parent.mkdir(parents=True, exist_ok=True)
        with store.open("xb") as stream:
            stream.write(b"[]")
        original = store.stat().st_mtime_ns

    def failed(*exc):
        traceback.print_exception(*exc)
        root.destroy()

    root.report_callback_exception = failed
    app = LapSimDesktop(root)
    root.update()
    assert root.winfo_viewable()
    profiles = app.profile_id_to_display
    factory = profiles["prius_2026_le"]
    assert app.profile_var.get() == factory
    warning = app.profile_warning_label
    mass = app.entry_by_key["mass_kg"]
    stock = VehicleSetup()
    loaded = replace(stock, mass_kg=stock.mass_kg + 75)
    name = "Prius +75 kg"

    if mode == "--garage-close-run":
        _joint_lap(root, app)
        return
    if mode in ("--setup-save", "--setup-restore"):
        _setup_session(root, app, mode == "--setup-save")
    elif mode == "--garage-review-live":
        _review_live(root, app)
    elif mode == "--garage-review-reopen":
        from dataclasses import asdict

        restored = app.profile_store.list_profiles()
        assert len(restored) == 3 and app.saved_profiles == {p.profile_id: p for p in restored}
        for profile in restored:
            _show_setting(app, {}, "profile", app.profile_menu)
            _switch_profile(root, app, profile.profile_id, None)
            assert {k: float(app.entry_by_key[k].get()) for k in CAR_INPUT_KEYS} == profile.inputs
        assert app._pending_profile_copy is None
        _review_setup(root, app, saving=False)
        print("PEER_OPEN=" + json.dumps(_peer_setup(root, app), separators=(",", ":")))
        print("REVIEW_OPEN=" + json.dumps([asdict(p) for p in restored]))
    elif mode.startswith("--garage-current-"):
        _current_saves(root, app, mode)
    elif mode == "--garage-delete-pair":
        # Delete one extra disposable setup before the original four-profile workflow.
        # Its two explicit replacements feed the existing numerical comparison.
        startup = _comparison_slots(app, "prius_2026_le", "repository_baseline")
        _stale_deletions(root, app)
        initial = app.profile_store.list_profiles()
        temporary = initial[-1]
        assert temporary.name == "Temporary pair"
        _show_setting(app, {}, "profile", app.profile_menu)
        _switch_profile(root, app, temporary.profile_id, None)
        for menu in (app.compare_a_menu, app.compare_b_menu):
            _select(menu, app.profile_id_to_display[temporary.profile_id])
        _comparison_slots(app, temporary.profile_id, temporary.profile_id)
        _delete_choice(root, app, temporary, None, "delete")
        _comparison_slots(app, None, None)
        assert app.profile_store.list_profiles() == initial[:-1]
        print("SLOTS_START=" + json.dumps({"startup": startup, "temporary_id": temporary.profile_id}))
        saved, survivor, discard, clean = app.profile_store.list_profiles()
        assert saved.setup() == loaded and saved.name == name
        assert [p.name for p in (survivor, discard, clean)] == ["Untouched Prius", "Discard case", "Clean case"]
        _switch_pair(root, app, stock, loaded, saved, deleting=True)
    elif mode == "--garage-delete-reopen":
        survivor, copied = app.profile_store.list_profiles()
        assert survivor.name == "Untouched Prius" and survivor.setup() == replace(stock, mass_kg=stock.mass_kg + 25)
        assert copied.name == "Replacement Prius" and copied.inputs == {k: float(v) for k, v in _garage_values().items()}
        assert set(app.saved_profiles) == {survivor.profile_id, copied.profile_id}
        for profile in (survivor, copied):
            _show_setting(app, {}, "profile", app.profile_menu)
            _switch_profile(root, app, profile.profile_id, None)
            assert {k: float(app.entry_by_key[k].get()) for k in CAR_INPUT_KEYS} == profile.inputs
        setups = _edit_snapshot(_dependency_folder())
        kept, = setups
        raw, _ = setups[kept]
        assert kept.name == sha256(raw).hexdigest() + ".json"
        setup = json.loads(raw)["setup"]
        assert setup["profile_id"] == survivor.profile_id and setup["cells"] == 785
        label = "Keep this setup"
        parts = (app.profile_id_to_display[survivor.profile_id], "785 cells", "max 0.25 m")
        _setup_dialog(root, app, "restore", dependency=(label, parts))
        assert app.profile_var.get() == app.profile_id_to_display[survivor.profile_id]
        assert {k: v.get() for k, v in app.inputs.items()} == setup["inputs"]
        assert app._car_text() == app._car_baseline
        _keep_dependency(root, app, survivor, {kept: label})
        assert _edit_snapshot(_dependency_folder()) == setups
        print("DEPENDENCIES_REOPEN=" + json.dumps({
            "profile_id": survivor.profile_id, "setup_id": kept.stem, "name": label, "cells": setup["cells"],
        }))
        print("DELETE_REOPEN=" + json.dumps({"reloaded_fields": len(CAR_INPUT_KEYS),
                                             "profile_sha256": sha256(store.read_bytes()).hexdigest()}))
    elif mode == "--garage-damaged":
        _switch_damaged(root, app)
    elif mode == "--garage-pair":
        saved, = app.saved_profiles.values()
        assert saved.setup() == loaded and saved.name == name and not warning.winfo_ismapped()
        _switch_pair(root, app, stock, loaded, saved)
    elif mode == "--garage-reload":
        _switch_reload(root, app)
    elif mode == "--damaged":
        assert not app.saved_profiles and warning.winfo_ismapped()
        assert "Saved profiles unavailable" in warning.cget("text")
        assert str(store) in warning.cget("text")
        _select(app.profile_menu, profiles["repository_baseline"])
        _select(app.profile_menu, factory)
        assert app.save_profile_button.cget("state") == app.delete_profile_button.cget("state") == "disabled"
        assert app.run_button.cget("state") == "normal" and float(mass.get()) == stock.mass_kg
    elif mode == "--save-profile":
        assert not store.exists() and not warning.winfo_ismapped()
        radius = app.entry_by_key["tire_radius_m"]
        original_radius = radius.get()
        _edit(radius, "0")
        try:
            app._read_run_inputs()
        except ValueError as exc:
            message = str(exc).lower()
            assert all(part in message for part in ("radius", "m", "positive")), message
        else:
            raise AssertionError("Accepted a zero tire radius")
        _edit(radius, original_radius)
        _edit(mass, str(loaded.mass_kg))
        _edit(app.entry_by_key["torque_request_percent"], "65")

        def name_profile():
            dialog, = (w for w in root.winfo_children()
                       if isinstance(w, tk.Toplevel) and w.title() == "Save car profile")
            if not dialog.winfo_viewable():
                root.after(20, name_profile)
                return
            entry, = (w for w in _descendants(dialog) if isinstance(w, tk.Entry))
            ok, = (w for w in _descendants(dialog) if isinstance(w, tk.Button) and w.cget("text") == "OK")
            _edit(entry, name)
            ok.invoke()

        root.after(100, name_profile)
        app.save_profile_button.invoke()
        saved, = app.saved_profiles.values()
        assert saved.name == name and saved.setup() == loaded
        assert set(saved.inputs) == set(CAR_INPUT_KEYS)
        assert app.profile_var.get() == f"Saved: {name}"
        print("PROFILE=" + sha256(store.read_bytes()).hexdigest())
    else:
        assert mode == "--compare-profile" and not warning.winfo_ismapped()
        saved, = app.saved_profiles.values()
        assert saved.setup() == loaded and saved.name == name
        _select(app.profile_menu, profiles[saved.profile_id])
        assert all(float(app.entry_by_key[k].get()) == getattr(loaded, k) for k in CAR_INPUT_KEYS)
        _select(app.course_menu, next(c.label for c in COURSE_OPTIONS if c.course_id == SYNTHETIC_DEMO_COURSE_ID))
        for key, value in (("solver_step_m", "1"), ("torque_request_percent", "80"),
                           ("road_grip_percent", "100"), ("mass_kg", "1550")):
            _edit(app.entry_by_key[key], value)
        _select(app.compare_a_menu, factory)
        _select(app.compare_b_menu, profiles[saved.profile_id])
        root.update()
        assert app.cell_count_text.get() == "Centerline grid: 392 cells"
        comparison = _compare_profiles(root, app, (stock, loaded), saved.profile_id, SYNTHETIC_DEMO_COURSE_ID)
        assert mass.get() == "1550"  # The unsaved draft did not replace either selected setup.
        print("COMPARISON=" + json.dumps(dict(comparison, profile=sha256(store.read_bytes()).hexdigest())))

    dirty = app._car_baseline is not None and app._car_text() != app._car_baseline
    assert dirty == (mode in ("--compare-profile", "--garage-reload")), mode
    # A saved Garage car or a completed lap does not save the run controls.
    # Declare the expected decisions by scenario, not from the app's verdict.
    unfinished = mode in ("--garage-current-first", "--garage-review-live")
    changed_setup = unfinished or mode in (
        "--garage-current-second", "--garage-delete-pair", "--garage-pair", "--save-profile", "--compare-profile",
    )
    setup_files = store.parent / "centerline_setups"
    retained_setups = _edit_snapshot(setup_files)
    if dirty:
        untouched = store.read_bytes(), store.stat().st_mtime_ns
        _switch_profile(root, app, None, "discard", setup_action="discard" if changed_setup else None)
        assert (store.read_bytes(), store.stat().st_mtime_ns) == untouched
    else:
        with _setup_close(root, app, "discard" if changed_setup else None, disabled=unfinished):
            root.tk.call(root.protocol("WM_DELETE_WINDOW"))
    assert app._closed and not app._owned_after_ids
    assert _edit_snapshot(setup_files) == retained_setups
    if mode == "--garage-damaged":
        assert store.read_bytes() == b"[]" and store.stat().st_mtime_ns == original
        print("SWITCH_DAMAGED=" + json.dumps({"damaged_preserved": True, "save_disabled": True}))
    if mode == "--damaged":
        assert store.read_bytes() == b"[]" and store.stat().st_mtime_ns == original
        # Only this exclusive synthetic fixture in the temporary home.
        store.unlink()


def _compare_profiles(root, app, setups, saved_id, course):
    from dataclasses import asdict, replace
    import tkinter as tk

    import numpy as np

    from lapsim.experiments import RunRecord, default_run_directory

    app.compare_button.invoke()
    job = app._lap_job
    assert job is not None and job.kind == "comparison" and app.run_in_progress

    def observe():
        if app.run_in_progress:
            root.after(20, observe)
        else:
            root.quit()

    root.after(20, observe)
    root.mainloop()
    assert not job.worker.is_alive() and app._lap_job is None and job.terminal[2] is None
    assert app.result_queue.empty()
    (label_a, run_a), (label_b, run_b) = app._displayed_run_records
    assert (label_a, label_b) == ("Car A", "Car B") and run_a != run_b
    root.update()
    window, = (w for w in root.winfo_children()
               if isinstance(w, tk.Toplevel) and w.title() == "LapSim car comparison")
    assert window.winfo_viewable()
    energy, = (w for w in _descendants(window)
               if isinstance(w, tk.Label) and w.cget("text") == "Net energy* (kWh)")
    row = energy.grid_info()["row"]
    shown = [energy.master.grid_slaves(row=row, column=i)[0].cget("text") for i in (1, 2, 3)]
    window.destroy()
    app.tab_buttons["Analysis"].invoke()
    root.update()
    assert app._active_tab == "Analysis" and app.canvas_widget.winfo_viewable()
    assert min(app.canvas_widget.winfo_width(), app.canvas_widget.winfo_height()) > 1
    _select(app.trace_menu, "Battery power")
    _select(app.trace_axis_menu, "Time")
    root.update()
    app.canvas.draw()
    assert app.speed_ax.get_ylabel() == "Battery power (kW)" and app.speed_ax.get_xlabel() == "Time (s)"
    records = []
    for (label, result), model, profile, run_id, line, style in zip(
        app._comparison_results, setups, ("prius_2026_le", saved_id), (run_a, run_b),
        app.speed_ax.lines, ("-", "--"), strict=True,
    ):
        assert result.completed and label == app.profile_id_to_display[profile]
        assert line.get_label() == label and line.get_linestyle() == style
        assert len(line.get_xdata()) == 392
        np.testing.assert_array_equal(line.get_xdata(), result.telemetry["vehicle.time_s"])
        np.testing.assert_array_equal(line.get_ydata(), np.asarray(result.telemetry["battery.power_w"]) * 0.001)
        path = default_run_directory() / f"{run_id}.json"
        data = RunRecord.load(path).to_dict()
        config, settings = data["configuration"], data["settings"]
        assert run_id == data["run_id"] and settings["profile_id"] == profile
        assert settings["profile_label"] == label and settings["track"]["id"] == course
        assert settings["solver"]["requested_maximum_cell_length_m"] == 1.0
        assert settings["driver"]["torque_request_fraction"] == 0.8
        assert settings["conditions"]["road_grip_multiplier"] == 1.0
        assert settings["endurance_config"]["starting_speed_mps"] == result.starting_speed_mps
        assert config["effective_vehicle_config"]["fields"]["mass_kg"] == model.mass_kg
        assert config["user_overrides"] == (
            asdict(replace(model, torque_request_fraction=0.8)) if profile == saved_id else None
        )
        raw = path.read_bytes()
        records.append(dict(path=str(path), run_id=run_id, file_sha256=sha256(raw).hexdigest(),
                            byte_count=len(raw), start_mps=result.starting_speed_mps, mass_kg=model.mass_kg,
                            kwh=result.pack_energy_kwh, lap_s=result.lap_times_s[0]))
    a, b = records
    assert a["start_mps"] == b["start_mps"] > 0 and b["mass_kg"] - a["mass_kg"] == 75
    # Fixed synthetic regression. The cars finish at different speeds.
    assert a["kwh"] > b["kwh"] and a["lap_s"] < b["lap_s"]
    np.testing.assert_allclose([a["kwh"], b["kwh"]], [0.04544196138, 0.04519692801], rtol=1e-5)
    assert shown[0] == app.output_values["energy"].cget("text") and shown[0] != shown[1]
    assert shown == [f"{a['kwh']:.5f}", f"{b['kwh']:.5f}", f"{b['kwh'] - a['kwh']:+.5f}"]

    app.tab_buttons["Driver view"].invoke()
    root.update()
    assert app._active_tab == "Driver view" and app.driver_canvas.winfo_viewable()
    prior = app.driver_playback
    chosen = app.profile_id_to_display[saved_id]
    _select(app.driver_replay_menu, f"B · {chosen}")
    assert app.driver_playback is not None and app.driver_playback is not prior
    assert app.driver_run_label.get() == f"Centerline · {chosen}"
    app.saved_runs_button.invoke()
    root.update()
    details, = (w for w in _descendants(app._evidence_window) if isinstance(w, tk.Text))
    text = details.get("1.0", "end")
    assert "Could not read" not in text and run_a in text and run_b in text
    view = _open_pair(root, app, (run_a, run_b))
    view.window.tk.call(view.window.protocol("WM_DELETE_WINDOW"))
    assert not view.window.winfo_exists() and app._lap_job is None
    assert app._displayed_run_records == (("Car A", run_a), ("Car B", run_b))
    assert app._evidence_window.winfo_viewable()
    return dict(cars=records, displayed_kwh=shown, plotted_points=[392, 392],
                canvas_px=[app.canvas_widget.winfo_width(), app.canvas_widget.winfo_height()],
                driver_label=app.driver_run_label.get())


def _open_pair(root, app, expected_ids):
    for button in (app.verify_lap_button, app.open_comparison_button):
        assert button.winfo_viewable() and button.cget("state") == "normal"
        assert button.winfo_width() > 1 and button.winfo_height() > 1
    app.open_comparison_button.invoke()
    root.update()
    view = app._comparison_view
    assert view is not None
    assert view.window.winfo_viewable() and view.verify_button.winfo_viewable()
    assert tuple(entry.get() for entry in view.entries) == expected_ids
    assert all(entry.winfo_viewable() for entry in view.entries)
    assert view.report.winfo_viewable() and not view.report.get("1.0", "end-1c")
    assert app._lap_job is None and not app.run_in_progress
    return view


def _reopen_comparison(root, run_a, run_b, baseline, journey_id, journey_sha):
    """A fresh desktop after the writer and both individual replay processes exited."""
    _phase("tk_create")
    import re

    from lapsim.experiments import default_run_directory
    from lapsim.ui.app import LapSimDesktop
    _phase("desktop_imports")

    directory = default_run_directory().resolve(strict=True)
    assert directory.is_relative_to(Path.cwd().resolve(strict=True))
    ids = (run_a, run_b, baseline)
    assert len(set(ids)) == 3 and all(re.fullmatch("[0-9a-f]{64}", item) for item in ids)
    paths = [directory / f"{item}.json" for item in ids]
    assert set(directory.iterdir()) == set(paths)
    assert all(not p.is_symlink() and p.is_file() for p in paths)
    # Damage an exclusive disposable copy, never either saved record.
    damaged = sha256(b"truncated comparison fixture").hexdigest()
    with (directory / f"{damaged}.json").open("xb") as stream:
        stream.write(paths[1].read_bytes()[:128])

    def snapshots():
        return {p.stem: (p.read_bytes(), p.stat().st_mtime_ns) for p in directory.iterdir()}

    before = snapshots()
    errors = []

    def failed(*exc):
        errors.append("".join(traceback.format_exception(*exc)))
        root.quit()

    root.report_callback_exception = failed
    _phase("inputs")
    app = LapSimDesktop(root)
    _phase("desktop_init")
    root.update()
    _phase("first_update")
    view = _open_pair(root, app, ("", ""))
    controls = (*view.entries, *view.browse_buttons, view.verify_button, view.copy_button)
    workers = []
    verify_ms = []

    def verify(second, expected_error=None):
        started = time.monotonic()
        _edit(view.entries[1], second)
        if expected_error:
            assert "Previous" in view.report_title.get()
        view.verify_button.invoke()
        job = app._lap_job
        assert job is not None and job.kind == "verify_comparison" and app.run_in_progress, errors
        assert job.worker is not None
        workers.append(job.worker)
        assert all(w.cget("state") == "disabled" for w in controls)
        view.window.tk.call(view.window.protocol("WM_DELETE_WINDOW"))
        root.tk.call(root.protocol("WM_DELETE_WINDOW"))
        assert not app._closed and app.status_text.get() == "Replay in progress. Close again when it finishes."
        assert view.window.winfo_exists() and app._lap_job is job

        def observe():
            if app.run_in_progress:
                root.after(20, observe)
            else:
                root.quit()

        root.after(20, observe)
        root.mainloop()
        assert not errors, errors
        assert app._lap_job is None and job.worker.ident is not None and not job.worker.is_alive()
        assert job.terminal is not None and app.result_queue.empty()
        if expected_error:
            assert isinstance(job.terminal[2], ValueError), job.terminal[2]
            assert expected_error in view.status.get(), view.status.get()
        else:
            assert job.terminal[2] is None, job.terminal[2]
        assert all(w.cget("state") == "normal" for w in controls)
        assert view.report.cget("state") == "disabled"
        assert app._last_result is None and app.driver_playback is None
        assert not app._displayed_run_records and app._displayed_save_receipt is None
        assert snapshots() == before
        verify_ms.append(round((time.monotonic() - started) * 1000, 3))
        return view.report.get("1.0", "end-1c")

    _edit(view.entries[0], run_a)
    _phase("pair_open")
    report = verify(run_b)
    _phase("verify_ab")
    assert report.startswith("Comparison verified\n"), view.status.get()
    assert report.count("Provenance: ") == 2 and report.count(" · limit ") == 17
    assert "Original pairing is not authenticated" in report and "No physical telemetry" in report
    assert "Previous" not in view.report_title.get()
    assert report.index(run_a) < report.index(run_b)
    records = {item: json.loads(before[item][0]) for item in (run_a, run_b)}
    a, b = (records[item]["result"] for item in (run_a, run_b))
    delta_s = b["lap_times_s"][0] - a["lap_times_s"][0]
    delta_kwh = b["pack_energy_kwh"] - a["pack_energy_kwh"]
    assert f"Shared start: {a['starting_speed_mps']:.6f} m/s" in report
    assert f"B − A: {delta_s:+.6f} s · {delta_kwh:+.6f} kWh" in report
    for letter, run_id, result in (("A", run_a, a), ("B", run_b, b)):
        raw = before[run_id][0]
        record = records[run_id]
        settings = record["settings"]
        assert record["run_id"] == run_id
        assert settings["driver"]["torque_request_fraction"] == 0.8
        assert settings["solver"]["requested_maximum_cell_length_m"] == 1.0
        assert settings["conditions"] == {
            "source": "assumed_uniform_surface_sensitivity", "road_grip_multiplier": 1.0,
        }
        channels = record["telemetry"]["channels"]
        assert channels["endurance.torque_request_fraction"]["values"] == [0.8] * 392
        assert channels["tire.road_grip_multiplier"]["values"] == [1.0] * 392
        label = settings["profile_label"]
        assert f"{letter} · {label}" in report and f"Run ID: {run_id}" in report
        assert f"File SHA-256: {sha256(raw).hexdigest()}" in report
        assert f"Time: {result['lap_times_s'][0]:.6f} s" in report
        assert f"Net energy: {result['pack_energy_kwh']:.6f} kWh" in report
        assert f"Finish: {result['ending_speed_mps']:.6f} m/s" in report
    assert report.count("392 samples · 17 metrics") == 2

    def shared_conditions(text):
        lines = text.splitlines()
        start = lines.index(f"Shared start: {a['starting_speed_mps']:.6f} m/s") + 1
        block = lines[start:start + 3]
        assert block == [
            "Driver request: 80%", "Requested maximum cell length: 1 m",
            "Assumed uniform road grip: 100%",
        ]
        for line in block:
            assert text.count(line.partition(":")[0] + ":") == 1
        return block

    shared = shared_conditions(report)
    _phase("report_checks")
    for refused, expected in ((baseline, "Incompatible laps"), (damaged, "missing or damaged")):
        assert verify(refused, expected) == report
        assert "Previous" in view.report_title.get()
        assert view.status.get().startswith("Verification failed"), view.status.get()
        _phase("refuse_incompatible" if refused == baseline else "refuse_damaged")
    _edit(view.entries[1], run_b[:12])
    view.verify_button.invoke()
    assert app._lap_job is None and "Run B" in view.status.get()
    assert "Previous" in view.report_title.get() and view.report.get("1.0", "end-1c") == report
    # A retry in the same window must refresh the report, including its signs.
    # The comparison must describe the files even when the live form disagrees.
    draft = {"torque_request_percent": "65", "solver_step_m": "5", "road_grip_percent": "85"}
    original = {key: app.entry_by_key[key].get() for key in draft}
    form = app._run_input_signature(), app._setup_baseline
    for key, value in draft.items():
        _edit(app.entry_by_key[key], value)
    _edit(view.entries[0], run_b)
    _phase("reverse_setup")
    reversed_report = verify(run_a)
    _phase("verify_ba")
    assert "Previous" not in view.report_title.get()
    assert reversed_report.index(run_b) < reversed_report.index(run_a)
    assert f"B − A: {-delta_s:+.6f} s · {-delta_kwh:+.6f} kWh" in reversed_report
    assert shared_conditions(reversed_report) == shared
    for letter, item in (("A", run_b), ("B", run_a)):
        assert f"{letter} · {records[item]['settings']['profile_label']}" in reversed_report
        assert f"File SHA-256: {sha256(before[item][0]).hexdigest()}" in reversed_report
    observed = {key: app.entry_by_key[key].get() for key in draft}
    assert observed == draft
    for key, value in original.items():
        _edit(app.entry_by_key[key], value)
    assert (app._run_input_signature(), app._setup_baseline) == form
    view.window.tk.call(view.window.protocol("WM_DELETE_WINDOW"))
    assert not view.window.winfo_exists()
    assert _open_pair(root, app, ("", "")) is not view
    history_started = time.monotonic()
    _lab_history(root, app, errors, journey_id, journey_sha)
    history_ms = round((time.monotonic() - history_started) * 1000, 3)
    _phase("history_close")
    root.tk.call(root.protocol("WM_DELETE_WINDOW"))
    assert app._closed and not app._owned_after_ids and not errors, errors
    assert len(set(workers)) == 4 and all(not worker.is_alive() for worker in workers)
    assert snapshots() == before
    print("PAIRED=" + json.dumps(dict(
        run_ids=[run_a, run_b], report_sha256=sha256(report.encode("utf-8")).hexdigest(),
        replayed_samples=[392, 392], metrics=[17, 17], incompatible_refused=True,
        damaged_refused=True, previous_preserved=True, files_unchanged=True,
        workers_drained=len(workers), reopened=True, reversed_retry=True,
        verify_ms=verify_ms, history_ms=history_ms,
        shared_conditions={"lines": shared, "reverse_draft": observed, "draft_restored": True},
    )))


def _choose_moved_lap(root, app, case, sidecar, lap):
    import tkinter as tk

    replies, failures = [], []

    def answer():
        dialog = app.moved_lap_dialog
        try:
            if dialog is None or not dialog.winfo_viewable() or dialog.grab_current() is not dialog:
                root.after(15, answer)
                return
            entries = app.moved_receipt_entry, app.moved_lap_entry
            buttons = app.moved_verify_button, app.moved_cancel_button
            if not all(w.winfo_viewable() for w in (*entries, *buttons)):
                root.after(15, answer)
                return
            assert dialog.title() == "Verify moved lap"
            if case == "cancel":
                app.moved_verify_button.invoke()
                assert dialog.winfo_exists() and app._lap_job is None
            for entry, path in zip(entries, (sidecar, lap), strict=True):
                _fitted(entry, case, natural=False)
                assert entry.get() == ""
                _edit(entry, str(path))
            for action, label in zip(buttons, ("Verify", "Cancel"), strict=True):
                _fitted(action, label)
                assert action.cget("text") == label and action.cget("state") == "normal"
            replies.append(dialog)
            (app.moved_cancel_button if case == "cancel" else app.moved_verify_button).invoke()
        except (AssertionError, AttributeError, ValueError, tk.TclError) as exc:
            failures.append(exc)
            if dialog is not None and dialog.winfo_exists():
                dialog.tk.call(dialog.protocol("WM_DELETE_WINDOW"))

    def dismiss_stalled():
        failures.append("Moved-lap dialog did not finish")
        dialog = app.moved_lap_dialog
        if dialog is not None and dialog.winfo_exists():
            dialog.tk.call(dialog.protocol("WM_DELETE_WINDOW"))

    root.after(15, answer)
    guard = root.after(5000, dismiss_stalled)
    app.verify_moved_lap_button.invoke()
    root.after_cancel(guard)
    assert not failures, (case, failures)
    dialog, = replies
    assert not dialog.winfo_exists() and root.grab_current() is None


@contextmanager
def _observe_receipt_replay(app, selected, substitute, calls, reports):
    """Swap one disposable sidecar on the second recorded control. Leave the solver untouched."""
    from contextlib import ExitStack

    from lapsim.desktop import _retained_lap_report
    from lapsim.experiments.lap_replay import _RecordedCellControls

    control = _RecordedCellControls.controls_at.__code__
    report = _retained_lap_report.__code__

    def owned():
        job = app._lap_job
        return job is not None and job.kind == "verify_receipt" and job.worker is threading.current_thread()

    def step(code, offset):
        if code is control and owned():
            calls.append(threading.current_thread())
            if len(calls) == 2 and substitute is not None:
                substitute.replace(selected)

    def finish(code, offset, result):
        if code is report and owned():
            reports.append(result)

    monitor = getattr(sys, "monitoring", None)
    if monitor is not None:
        tool = monitor.PROFILER_ID
        try:
            monitor.use_tool_id(tool, "LapSim receipt observation")
        except ValueError:
            pass
        else:
            with ExitStack() as cleanup:
                cleanup.callback(monitor.free_tool_id, tool)
                for code, event, handler in (
                    (control, monitor.events.PY_START, step),
                    (report, monitor.events.PY_RETURN, finish),
                ):
                    monitor.register_callback(tool, event, handler)
                    cleanup.callback(monitor.register_callback, tool, event, None)
                    monitor.set_local_events(tool, code, event)
                    cleanup.callback(monitor.set_local_events, tool, code, 0)
                yield
            return

    # Python 3.11 or an occupied monitoring slot.
    def profile(frame, event, result):
        if event == "call" and frame.f_code is control:
            step(control, 0)
        elif event == "return" and frame.f_code is report:
            finish(report, 0, result)

    previous = threading.getprofile()
    threading.setprofile(profile)
    try:
        yield
    finally:
        threading.setprofile(previous)


def _verify_local_receipt_change(root, app, errors, receipt, control):
    """Exercise the installed worker after file selection, without driving a native picker."""
    from lapsim.desktop import _publish_lap_report
    from lapsim.ui.app import _receipt_fields

    def plot():
        return tuple(tuple(line.get_xydata().tobytes() for line in ax.lines)
                     for ax in (app.course_ax, app.speed_ax))

    fields = _receipt_fields(receipt)
    changed = ("1" if receipt.file_sha256[0] == "0" else "0") + receipt.file_sha256[1:]
    selected = control / "selected.json"
    substitute = control / "substitute.json"
    original = control / "intact.json"
    for sidecar in (selected, original):
        _publish_lap_report(sidecar, fields)
    _publish_lap_report(substitute, {**fields, "file_sha256": changed})
    files = _edit_snapshot(control)
    raw, altered = files[original][0], files[substitute][0]
    assert raw == files[selected][0] and len(raw) == len(altered) and raw != altered
    records = _edit_snapshot(receipt.path.parent)
    assert list(records) == [receipt.path]
    result, playback = app._last_result, app.driver_playback
    inputs, charts = app._run_input_signature(), plot()
    assert all(charts) and len(app.speed_ax.lines[0].get_xydata()) == 392
    controls = (app.run_button, app.saved_runs_button, app.verify_lap_button, app.verify_moved_lap_button)
    statuses, workers, maxima = {}, [], {}
    verify_ms = {}
    for case, sidecar, replacement in (("swap", selected, substitute), ("retry", original, None)):
        assert app._lap_job is None and not app.run_in_progress and app.result_queue.empty()
        assert all(w.cget("state") == "normal" for w in controls)
        calls, reports = [], []
        started = time.monotonic()
        until = started + 20
        with _observe_receipt_replay(app, sidecar, replacement, calls, reports):
            app._set_busy(True)
            app._start_lap_worker("verify_receipt", target=app._calculate_receipt_check, args=(sidecar,))
            job = app._lap_job
            assert job is not None and job.kind == "verify_receipt" and app.run_in_progress
            assert all(w.cget("state") == "disabled" for w in controls)
            while app.run_in_progress and not errors and time.monotonic() < until:
                root.update()
                time.sleep(0.01)
        assert not errors and app._lap_job is None and not app.run_in_progress and app.result_queue.empty()
        assert job.worker.ident is not None and not job.worker.is_alive() and calls == [job.worker] * 392
        verify_ms[case] = round((time.monotonic() - started) * 1000, 3)
        workers.append(job.worker)
        report, = reports
        assert report["status"] == "passed" and report["record_unchanged"] is True
        assert report["run_id"] == receipt.run_id and report["file_sha256"] == receipt.file_sha256
        assert report["record_bytes"] == receipt.byte_count
        replay = report["replay"]
        assert replay["recorded_sample_count"] == replay["replayed_sample_count"] == 392
        maxima[case] = {m["name"]: m["maximum_absolute_error"] for m in replay["metrics"]}
        assert len(maxima[case]) == 17 and all(m["passed"] for m in replay["metrics"])
        status = statuses[case] = app.status_text.get()
        assert job.terminal == ("verify_receipt", status, None) and app.status_label.cget("text") == status
        if case == "swap":
            assert status == "Replay failed · receipt missing or changed. Choose the original receipt again."
        else:
            assert status.startswith("Replay passed · 392 samples · 17 metrics · ")
        assert all(w.cget("state") == "normal" for w in controls)
        assert app._last_result is result and app.driver_playback is playback
        assert app._displayed_save_receipt is receipt and app._displayed_run_records == (("Lap result", receipt.run_id),)
        assert app._run_input_signature() == inputs and plot() == charts
        assert _edit_snapshot(receipt.path.parent) == records
        assert _edit_snapshot(control) == {original: files[original], selected: files[substitute]}
    assert workers[0] is not workers[1] and maxima["swap"] == maxima["retry"]
    print("LOCAL_RECEIPT=" + json.dumps({
        "run_id": receipt.run_id, "file_sha256": receipt.file_sha256, "byte_count": receipt.byte_count,
        "receipt_bytes": len(raw), "before_sha256": sha256(raw).hexdigest(),
        "after_sha256": sha256(altered).hexdigest(), "replaced_on_control": 2,
        "statuses": statuses, "workers_exited": len(workers), "max_errors": maxima["retry"],
        "verify_ms": verify_ms,
        "samples_per_replay": 392, "lap_unchanged": True, "plots_and_inputs_preserved": True,
    }, separators=(",", ":")))


def _verify_moved_lap(root, app, errors, receipt, control):
    """Drive the installed path-entry dialog while the original save is absent."""
    from lapsim.desktop import _publish_lap_report, _retained_destination
    from lapsim.ui.app import _receipt_fields

    # Same encoder and exclusive publisher as Save receipt. No native picker.
    fields = _receipt_fields(receipt)
    original = _retained_destination(control / "original receipt.json")
    _publish_lap_report(original, fields)
    reference = receipt.path.rename(control / receipt.path.name)
    published = json.loads(original.read_bytes())
    assert published == fields and published["path"] == str(receipt.path)
    # Preserve a well-formed receipt with the wrong identity, and a separate
    # same-size lap differing only in JSON whitespace. Neither may replay.
    stale = control / "stale.json"
    other = ("1" if receipt.run_id[0] == "0" else "0") + receipt.run_id[1:]
    _publish_lap_report(stale, {**fields, "run_id": other, "path": str(receipt.path.with_name(other + ".json"))})
    changed = control / "changed.json"
    data = reference.read_bytes()
    assert len(data) == receipt.byte_count and sha256(data).hexdigest() == receipt.file_sha256
    assert data.endswith(b"\n")
    with changed.open("xb") as stream:
        assert stream.write(data[:-1] + b" ") == len(data)
    before = _edit_snapshot(control)
    result, playback = app._last_result, app.driver_playback
    button = app.verify_moved_lap_button
    controls = (button, app.verify_lap_button, app.run_button, app.saved_runs_button)
    assert button.cget("text") == "Verify moved lap…"
    outcomes, workers = {}, []
    for case, sidecar, lap in (("cancel", original, reference), ("stale", stale, reference),
                               ("changed", original, changed), ("valid", original, reference)):
        old_status = app.status_text.get()
        assert not list(receipt.path.parent.iterdir())
        assert all(w.cget("state") == "normal" for w in controls)
        _choose_moved_lap(root, app, case, sidecar, lap)
        if case == "cancel":
            assert app.status_text.get() == old_status
        else:
            job = app._lap_job
            assert app.run_in_progress and job is not None and job.kind == "verify_receipt"
            assert all(w.cget("state") == "disabled" for w in controls)
            workers.append(job.worker)
            until = time.monotonic() + 20
            while app.run_in_progress and not errors and time.monotonic() < until:
                root.update()
                time.sleep(0.01)
            assert job.worker.ident is not None and not job.worker.is_alive()
            status = app.status_text.get()
            assert job.terminal == ("verify_receipt", status, None)
            assert app.status_label.cget("text") == status
            if case == "valid":
                assert status.startswith("Replay passed · 392 samples · 17 metrics · ")
                assert status.endswith(" · " + receipt.run_id[:12])
            else:
                assert status == "Replay failed · original lap missing or changed. Check the receipt and saved lap."
            outcomes[case] = status
        assert not errors and app._lap_job is None and not app.run_in_progress and app.result_queue.empty()
        assert all(w.cget("state") == "normal" for w in controls)
        assert app._last_result is result and app.driver_playback is playback
        assert app._displayed_save_receipt is receipt and app._displayed_run_records == (("Lap result", receipt.run_id),)
        assert not list(receipt.path.parent.iterdir()) and _edit_snapshot(control) == before
    assert len(set(workers)) == 3
    print("MOVED_LAP=" + json.dumps({
        "run_id": receipt.run_id, "file_sha256": receipt.file_sha256, "byte_count": receipt.byte_count,
        "receipt_sha256": sha256(original.read_bytes()).hexdigest(), "cancel_preserved": True,
        "original_directory_nbsp": "t\u00a0p" in published["path"],
        "original_absent": True, "inputs_unchanged": True, "workers_exited": len(workers), "statuses": outcomes,
    }))
    return reference


def _exercise(root, *, stop_first=False) -> None:
    _phase("tk_create")
    from lapsim.experiments import RunRecord, default_run_directory
    from lapsim.ui.app import LapSimDesktop
    from lapsim.ui.course_catalog import COURSE_OPTIONS, DEFAULT_COURSE_ID, SYNTHETIC_DEMO_COURSE_ID
    _phase("desktop_imports")

    errors = []

    def failed(*exc):
        errors.append("".join(traceback.format_exception(*exc)))
        root.quit()

    root.report_callback_exception = failed
    runs = default_run_directory().resolve()
    assert runs.is_relative_to(Path.cwd().resolve(strict=True)) and not list(runs.glob("*.json"))
    _phase("inputs")
    app = LapSimDesktop(root)
    _phase("desktop_init")
    root.update_idletasks()
    _phase("first_idle")
    profiles = app.profile_id_to_display
    courses = {course.course_id: course.label for course in COURSE_OPTIONS}
    entries = app.entry_by_key
    mass = entries["mass_kg"]
    step = entries["solver_step_m"]
    original_mass = mass.get()
    assert app.course_spec.course_id == DEFAULT_COURSE_ID
    assert app.profile_var.get() == profiles["prius_2026_le"]
    evidence: dict = {
        "system": str(root.tk.call("tk", "windowingsystem")),
        "scaling": float(root.tk.call("tk", "scaling")),
        "screen": [root.winfo_screenwidth(), root.winfo_screenheight()],
        "minimum": list(root.minsize()),
        "frame_source": "GetWindowRect" if sys.platform == "win32" else "Tk client",
        "states": {}, "settings": {},
    }
    if not stop_first:
        root.update()
        assert not errors, errors
        _layout_state(app, evidence, "opening")
        _phase("opening_layout")

    def reveal(key, widget):
        if not stop_first:
            _show_setting(app, evidence["settings"], key, widget)

    reveal("mass", mass)
    _edit(mass, "1510")
    reveal("request", entries["torque_request_percent"])
    _edit(entries["torque_request_percent"], "80")
    reveal("grip", entries["road_grip_percent"])
    _edit(entries["road_grip_percent"], "100")
    _edit(step, "200")
    reveal("profile", app.profile_menu)
    _switch_profile(root, app, "repository_baseline", "discard")
    root.update_idletasks()
    assert app.profile_var.get() == profiles["repository_baseline"]
    assert all(entry.cget("state") == "disabled" for entry in app.car_entries.values())
    baseline_mass = float(mass.get())
    assert baseline_mass != 1510 and app._read_run_inputs() == (None, 200.0, 0.8)

    # The same draft fits the fused course but exceeds the shorter loop.
    # Check Run's real validation boundary without opening a native error dialog.
    reveal("mode", app.driving_mode_menu)
    reveal("course", app.course_menu)
    _select(app.course_menu, courses[SYNTHETIC_DEMO_COURSE_ID])
    root.update_idletasks()
    assert app.course_spec.course_id == SYNTHETIC_DEMO_COURSE_ID
    assert app.cell_count_text.get() == "Enter a valid size within the 5,000-cell limit"
    try:
        app._read_run_inputs()
    except ValueError as exc:
        assert "within the course length" in str(exc)
    else:
        raise AssertionError("The new course accepted an oversized cell")
    assert step.get() == "200" and entries["torque_request_percent"].get() == "80"
    assert not app.run_in_progress and app._lap_job is None and app.result_queue.empty()
    assert not list(runs.glob("*.json")) and not errors, errors

    _edit(step, "5")
    root.update_idletasks()
    assert app.cell_count_text.get() == "Centerline grid: 392 cells"
    if stop_first:
        root.update()
        _stop_active_lap(root, app, runs, errors)
        return

    _phase("settings")
    app.run_button.invoke()
    job = app._lap_job
    assert app.run_in_progress and job is not None and job.kind == "single", errors
    worker = job.worker
    assert isinstance(worker, threading.Thread) and worker is not threading.current_thread()
    controls = (app.run_button, app.profile_menu, app.course_menu, step)
    assert all(control.cget("state") == "disabled" for control in controls)

    def observe():
        if app.run_in_progress:
            root.after(20, observe)
        else:
            root.quit()

    # Let the real desktop poller consume its own queue and retire its worker.
    root.after(20, observe)
    root.mainloop()
    assert not errors, errors
    assert worker.ident is not None and not worker.is_alive()
    assert job.terminal is not None and job.terminal[2] is None
    assert app._lap_job is None and not app.run_in_progress and app.result_queue.empty()
    assert all(control.cget("state") == "normal" for control in controls)
    assert mass.cget("state") == "disabled" and app._last_result.completed
    assert app.driver_playback is not None
    _phase("run_ui")
    receipt = app._displayed_save_receipt
    assert receipt is not None and app._displayed_run_records == (("Lap result", receipt.run_id),)
    path = runs / f"{receipt.run_id}.json"
    assert receipt.path == path and list(runs.iterdir()) == [path]
    saved = path.read_bytes()
    assert len(saved) == receipt.byte_count and sha256(saved).hexdigest() == receipt.file_sha256
    record = RunRecord.load(path).to_dict()
    settings = record["settings"]
    config = record["configuration"]
    track = settings["track"]
    assert record["run_id"] == receipt.run_id and record["result"]["completed_laps"] == 1
    assert config["selected_profile_id"] == settings["profile_id"] == "repository_baseline"
    assert config["base_profile_manifest"]["profile_id"] == "repository_baseline"
    assert config["user_overrides"] is None
    # The read-only control rounds for display. The saved model must not.
    model_mass = config["base_profile_manifest"]["model_config"]["fields"]["mass_kg"]
    assert config["effective_vehicle_config"]["fields"]["mass_kg"] == model_mass
    assert baseline_mass == round(model_mass, 3)
    assert track["id"] == track["source_course"]["selected_course_id"] == SYNTHETIC_DEMO_COURSE_ID
    assert track["cell_count"] == record["telemetry"]["sample_count"] == 392
    assert settings["solver"]["requested_maximum_cell_length_m"] == 5.0
    assert settings["driver"]["torque_request_fraction"] == 0.8
    assert settings["conditions"]["road_grip_multiplier"] == 1.0
    assert "path_planning" not in settings

    # Keep the ordinary Run's exact bytes outside the disposable runs folder.
    # A matching ID alone cannot prove that Resume created a new save.
    control = Path.cwd() / "ordinary-lap"
    control.mkdir()
    _phase("saved_checks")
    _verify_local_receipt_change(root, app, errors, receipt, control)
    _phase("local_receipts")
    reference = _verify_moved_lap(root, app, errors, receipt, control)
    assert reference.read_bytes() == saved and not path.exists()
    _phase("moved_receipts")
    receipt, locator, steps = _step_laps(root, app, runs, errors, receipt, record, evidence)
    assert receipt is not None
    assert path.read_bytes() == saved == reference.read_bytes()
    assert sha256(saved).hexdigest() == receipt.file_sha256 and not path.samefile(reference)
    _phase("resume_ui")

    # A changed profile retires the open evidence and playback, never the file.
    app.saved_runs_button.invoke()
    root.update_idletasks()
    details = app._evidence_window
    assert details is not None and details.winfo_exists()
    _select(app.profile_menu, profiles["prius_2026_le"])
    root.update_idletasks()
    assert mass.get() == original_mass and mass.cget("state") == "normal"
    assert app._evidence_window is None and not details.winfo_exists()
    assert app._last_result is None and app.driver_playback is None
    assert not app._displayed_run_records and app._displayed_save_receipt is None
    assert app.saved_runs_button.cget("state") == "disabled"
    _select(app.course_menu, courses[DEFAULT_COURSE_ID])
    root.update_idletasks()
    assert app.course_spec.course_id == DEFAULT_COURSE_ID and step.get() == "5"
    _phase("switch_back")
    _lab_pair(root, app, errors)
    assert not errors, errors
    assert app._closed and not app._owned_after_ids
    assert list(runs.iterdir()) == [path] and path.read_bytes() == saved
    assert reference.read_bytes() == saved
    print("LAP_STEPS=" + json.dumps(dict(steps, closed=True)))
    print("LAP_LOCATOR=" + json.dumps(locator))
    print("LAP_LAYOUT=" + json.dumps(dict(evidence, run_id=receipt.run_id)))
    print("RECEIPT=" + json.dumps({
        "path": str(receipt.path), "run_id": receipt.run_id,
        "file_sha256": receipt.file_sha256, "byte_count": receipt.byte_count,
    }))
    print(f"PASS desktop switch: repository_baseline, 392 samples, run {receipt.run_id}, closed")


def _windows_supervisor():
    # Only the dedicated script process joins this unnamed Job. The venv
    # redirector and the real interpreter both inherit it. No global PID scan.
    import ctypes as ct
    from ctypes import wintypes as wt

    created = time.monotonic()
    kernel = ct.WinDLL("kernel32", use_last_error=True)
    last_error = ct.get_last_error
    create = kernel.CreateJobObjectW
    create.restype = wt.HANDLE
    job = create(None, None)
    if not job:
        raise ct.WinError(last_error())
    owner = wt.HANDLE(job)
    class BasicLimits(ct.Structure):
        _fields_ = [
            ("cpu_times", ct.c_longlong * 2), ("flags", wt.DWORD),
            ("working_set", ct.c_size_t * 2), ("processes", wt.DWORD),
            ("affinity", ct.c_size_t), ("priority", wt.DWORD), ("scheduling", wt.DWORD),
        ]

    class ExtendedLimits(ct.Structure):
        _fields_ = [
            ("basic", BasicLimits), ("io", ct.c_ulonglong * 6),
            ("memory", ct.c_size_t * 4),
        ]

    # Even a timed-out redirector must not leave its interpreter running.
    limits = ExtendedLimits()
    limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not kernel.SetInformationJobObject(owner, 9, ct.byref(limits), ct.sizeof(limits)):
        raise ct.WinError(last_error())
    if not kernel.AssignProcessToJobObject(owner, wt.HANDLE(-1)):
        raise ct.WinError(last_error())

    class Members(ct.Structure):
        _fields_ = [("assigned", wt.DWORD), ("listed", wt.DWORD), ("ids", ct.c_size_t * 32)]

    kernel.OpenProcess.argtypes = (wt.DWORD, wt.BOOL, wt.DWORD)
    kernel.OpenProcess.restype = wt.HANDLE
    kernel.IsProcessInJob.argtypes = (wt.HANDLE, wt.HANDLE, ct.POINTER(wt.BOOL))
    kernel.WaitForSingleObject.argtypes = (wt.HANDLE, wt.DWORD)
    kernel.WaitForSingleObject.restype = wt.DWORD
    kernel.GetExitCodeProcess.argtypes = (wt.HANDLE, ct.POINTER(wt.DWORD))
    kernel.CloseHandle.argtypes = (wt.HANDLE,)
    supervisor = os.getpid()
    sequence = 0

    def snapshot(started) -> tuple[dict[str, object], tuple[int, ...]]:
        # Never classify handles from a partial list or publish system PIDs.
        info = Members()
        queried = kernel.QueryInformationJobObject(owner, 3, ct.byref(info), ct.sizeof(info), None)
        error = None if queried else last_error()
        facts: dict[str, object] = dict(elapsed_ms=round(1000 * (time.monotonic() - started), 3),
                     assigned=None, listed=None, supervisor=None)
        if not queried:
            return dict(facts, error="query", winerror=error), ()
        facts.update(assigned=info.assigned, listed=info.listed)
        if info.assigned != info.listed or info.listed > len(info.ids):
            return dict(facts, error="incomplete"), ()
        members = tuple(info.ids[:info.listed])
        if len(set(members)) != len(members) or any(not 0 < p <= 0xffffffff for p in members):
            return dict(facts, error="invalid"), ()
        facts["supervisor"] = supervisor in members
        if not facts["supervisor"]:
            return dict(facts, error="missing-supervisor"), ()
        return facts, members

    def observe(pid):
        # A Job-listed PID can retire or be reused. Recheck membership on
        # the open handle before inspecting signal state. Never wait for exit.
        result: dict[str, object] = {"state": "indeterminate"}
        handle = kernel.OpenProcess(0x00101000, False, pid)  # synchronize + limited query
        if not handle:
            return dict(result, error="open", winerror=last_error())
        try:
            owned = wt.BOOL()
            if not kernel.IsProcessInJob(handle, owner, ct.byref(owned)):
                result.update(error="membership", winerror=last_error())
            elif not owned.value:
                result.update(error="unconfirmed")
            else:
                wait = kernel.WaitForSingleObject(handle, 0)
                if wait == 258:  # WAIT_TIMEOUT at this instant
                    result.update(state="live")
                elif wait == 0:  # WAIT_OBJECT_0, not a guess from STILL_ACTIVE
                    status = wt.DWORD()
                    if kernel.GetExitCodeProcess(handle, ct.byref(status)):
                        result.update(state="signaled", exit=status.value)
                    else:
                        result.update(error="exit", winerror=last_error())
                else:
                    result.update(error="wait", winerror=last_error())
        finally:
            if not kernel.CloseHandle(handle):
                result.update(error="close", winerror=last_error())
        return result

    def after_launch(child, started):
        facts, members = snapshot(started)
        if child.pid in members:
            facts.update(observe(child.pid))
        else:
            facts["state"] = "indeterminate"
            if "error" not in facts and child.poll() is None:
                facts["error"] = "missing-live-child"
        # Latch errors until communicate has drained the child under its timeout.
        return facts

    def check(*, timed_out=False, role="startup", started=created, deadline=None,
              child_exit=None, live=None, returned_id=None):
        nonlocal sequence
        if timed_out:
            # Terminate only this private Job, including its short-lived
            # supervisor. Killing a venv redirector alone can leave inherited
            # pipes open and block Python's communicate reader threads.
            print("Desktop test timed out. Stopping the Windows Job.", file=sys.stderr, flush=True)
            if not kernel.TerminateJobObject(owner, 124):
                raise ct.WinError(last_error())
            raise RuntimeError("Windows Job termination returned unexpectedly")
        facts, members = snapshot(started)
        # Decide from this first snapshot only. Further observations diagnose
        # a failure but cannot clear it, even if the list changes immediately.
        sole = facts["assigned"] == facts["listed"] == 1 and members == (supervisor,)
        observed = live is None or (
            "error" not in live and (live["state"] != "signaled" or live["exit"] == child_exit)
        )
        passed = sole and observed and (child_exit is None if role == "startup" else child_exit == 0)
        receipt: dict[str, object] = dict(facts, sequence=sequence, role=role, child_exit=child_exit, passed=passed)
        if live is not None:
            receipt["live"] = live
        if not sole and members:
            extras = [pid for pid in members if pid != supervisor]
            # Compare numbers from the first snapshot only. Reuse is possible;
            # equality cannot establish process identity or continued life.
            receipt["extra"] = [
                dict(slot=i, same_returned_id=None if returned_id is None else pid == returned_id,
                     **observe(pid))
                for i, pid in enumerate(extras)
            ]
            if deadline is not None and time.monotonic() + 0.05 < deadline:
                time.sleep(0.05)
                later, remaining = snapshot(started)
                if "error" not in later:
                    # Identifier overlap only, not proof of continuous identity.
                    later["still_listed_slots"] = [i for i, pid in enumerate(extras) if pid in remaining]
                receipt["later"] = later
        print("WINDOWS_JOB=" + json.dumps(receipt, separators=(",", ":")), flush=True)
        sequence += 1
        assert sole, "Windows Job membership failed at the immediate check"
        assert observed, "Windows Job launch observation failed"

    # Windows releases the handle when this short-lived supervisor exits.
    check()
    return check, after_launch


def _hold_creation(lab, phase):
    from lapsim.ui.dynamics_lab import _ComparisonJob

    target = {
        "A": _ComparisonJob._checkpoint, "B": _ComparisonJob._checkpoint,
        "commit": _ComparisonJob._begin_commit, "published": _ComparisonJob._published,
    }[phase].__code__
    return _hold_checkpoint(lab, target, (phase, 21, 60) if phase in ("A", "B") else None)


@contextmanager
def _hold_checkpoint(lab, target, checkpoint):
    """Pause only the matching real worker before its method takes the decision lock."""
    reached, release = threading.Event(), threading.Event()

    def synchronize(frame, *, profiling=False):
        if frame.f_code is not target or reached.is_set():
            return
        values = frame.f_locals
        owner = values["self"]
        if owner is not lab._comparison or owner.worker is not threading.current_thread():
            return
        if checkpoint is not None and (values["side"], values["completed"], values["total"]) != checkpoint:
            return
        if profiling:
            sys.setprofile(None)
        reached.set()
        if not release.wait(12):
            raise TimeoutError("Comparison observation was never released")

    monitor = getattr(sys, "monitoring", None)
    if monitor is not None and hasattr(sys, "_getframe"):
        tool, event = monitor.PROFILER_ID, monitor.events.PY_START

        def entering(code, offset):
            if code is target:
                synchronize(sys._getframe(1))

        try:
            monitor.use_tool_id(tool, "LapSim comparison checkpoint")
        except ValueError:
            pass  # Leave the occupied slot alone.
        else:
            try:
                monitor.register_callback(tool, event, entering)
                monitor.set_local_events(tool, target, event)
                yield reached
            finally:
                release.set()
                monitor.set_local_events(tool, target, 0)
                monitor.register_callback(tool, event, None)
                monitor.free_tool_id(tool)
            return

    def profile(frame, event, arg):
        if event == "call" and frame.f_code is target:
            synchronize(frame, profiling=True)

    previous = threading.getprofile()
    threading.setprofile(profile)
    try:
        yield reached
    finally:
        release.set()
        threading.setprofile(previous)


def _creation_identity(raw):
    data = json.loads(raw)
    run_id = data.pop("run_id")
    assert _draft_hash(data) == run_id
    inputs, runs = data["inputs"], data["runs"]
    mass = inputs["vehicle_config"]["mass_kg"]
    count = {300: 20, 310: 60}[mass]
    assert inputs["output_step_s"] == 0.01 and set(runs) == {"A", "B"}
    for side, run in runs.items():
        assert len(inputs["controls"][side]) == len(run["evaluations"]) == count
        assert len(run["states"]) == count + 1
        assert run["times_s"] == [i * 0.01 for i in range(count + 1)]
    return {
        "run_id": run_id, "sha256": sha256(raw).hexdigest(), "bytes": len(raw),
        "inputs_sha256": _draft_hash(inputs), "runs_sha256": _draft_hash(runs),
        "mass_kg": mass, "steps": count, "states_per_car": count + 1,
    }


def _reopen_creation():
    """Reintegrate both saved pairs after the creator and all five workers have exited."""
    from lapsim.experiments.dynamics_record import (
        DynamicsComparisonRecord,
        default_dynamics_run_directory,
    )

    directory = default_dynamics_run_directory().resolve(strict=True)
    assert directory.is_relative_to(Path.cwd().resolve())
    paths = set(directory.iterdir())
    assert len(paths) == 2 and all(p.is_file() and not p.is_symlink() and p.suffix == ".json" for p in paths)
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in paths}
    records = {}
    for path, (raw, _) in before.items():
        record = DynamicsComparisonRecord.load(path)
        identity = _creation_identity(raw)
        assert path.stem == record.run_id == identity["run_id"]
        assert _draft_hash(record.to_dict()) == _draft_hash(json.loads(raw))
        records[{300: "prior", 310: "saved"}[identity["mass_kg"]]] = identity
    assert set(records) == {"prior", "saved"}
    assert before == {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in directory.iterdir()}
    stamps = {p.stem: stamp for p, (_, stamp) in before.items()}
    print("CREATE_REOPEN=" + json.dumps({**records, "stamps": stamps, "files_unchanged": True}))


def _creation_controls(root, lab, directory):
    """Use the actual scrolled entries and match the worker's displayed result to saved content."""
    import tkinter as tk
    from dataclasses import asdict

    from lapsim.experiments.dynamics_record import _run_payload

    def edit(variable, value, fraction):
        field, = (w for w in _descendants(lab.settings_canvas)
                  if isinstance(w, tk.Entry) and str(w.cget("textvariable")) == str(variable))
        bar = lab.settings_scrollbar
        bar.tk.call(bar.cget("command"), "moveto", fraction)
        root.update_idletasks()
        _fitted(field, "comparison input")
        _edit(field, value)

    def saved(job):
        settings, runs, rid, error = job.result
        assert error is None and settings is lab.settings is job.settings and runs is lab.runs
        assert rid[:12] in lab.status.get() and lab.status_label.cget("text") == lab.status.get()
        path = directory / (rid + ".json")
        raw = path.read_bytes()
        data = json.loads(raw)
        identity = _creation_identity(raw)
        assert identity["run_id"] == rid and identity["steps"] == settings.step_count
        inputs = data["inputs"]
        assert _draft_hash(inputs["vehicle_config"]) == _draft_hash(asdict(settings.config))
        assert _draft_hash(inputs["environment"]) == _draft_hash(asdict(settings.environment))
        assert inputs["equal_total_required"] is settings.equal_total_required
        assert inputs["output_step_s"] == settings.output_step_s
        for side, run in zip("AB", runs, strict=True):
            commands = [asdict(settings.controls(side))] * settings.step_count
            assert _draft_hash(inputs["controls"][side]) == _draft_hash(commands)
            assert _draft_hash(inputs["initial_state"]) == _draft_hash(asdict(run.states[0]))
            assert _draft_hash(data["runs"][side]) == _draft_hash(_run_payload(settings.config, run))
        return identity

    return edit, saved


def _create_comparison(root):
    """Exercise real mid-run, pre-commit and post-publication Cancel actions on one edited draft."""
    import tkinter as tk
    from concurrent.futures import CancelledError
    from dataclasses import replace

    from lapsim.experiments.dynamics_record import default_dynamics_run_directory
    from lapsim.ui.app import LapSimDesktop

    errors = []

    def failed(*exc):
        errors.append("".join(traceback.format_exception(*exc)))

    root.report_callback_exception = failed
    directory = default_dynamics_run_directory().resolve()
    assert directory.is_relative_to(Path.cwd().resolve()) and not list(directory.glob("*"))
    app = LapSimDesktop(root)
    root.update()
    button, = (w for w in app._walk_widgets(root)
               if isinstance(w, tk.Button) and w.cget("text") == "Four-wheel lab")
    _fitted(button, "Four-wheel lab")
    button.invoke()
    root.update()
    lab, = app._dynamics_labs
    assert lab.runs is None and lab.source_run_id is None and not lab.patch_enabled.get()
    edit, saved = _creation_controls(root, lab, directory)
    edit(lab.maneuver_vars["duration_s"], "0.2", 0)
    first = _draft_job(root, lab, lab.run_button, errors)
    prior = saved(first)
    path, = directory.iterdir()
    before = path.read_bytes(), path.stat().st_mtime_ns
    assert prior["mass_kg"] == 300 and first.committing and first.published
    lab.time_scale.set(3)
    _select(lab.scenario_menu, "B")
    edit(lab.maneuver_vars["duration_s"], "0.6", 0)
    edit(lab.config_vars["mass_kg"], "310", 1)
    root.update()
    draft = lab._read_settings()
    assert draft == replace(first.settings, config=replace(first.settings.config, mass_kg=310.0), duration_s=0.6)
    assert draft.step_count == 60 and draft.output_step_s == 0.01
    metrics = {k: v.get() for k, v in lab.metric_values.items()}
    assert metrics["time"] == "0.030" and metrics["forward"] == f"{first.result[1][1].states[3].u_mps:.3f}"

    def plots():
        return [line.get_xydata().tobytes() for axis in lab.figure.axes for line in axis.lines]

    previous = plots()
    assert previous

    def retained():
        assert lab.settings is first.settings and lab.runs is first.result[1]
        assert lab._read_settings() == draft and "Inputs changed" in lab.view_note.get()
        assert lab.inspected_scenario.get() == "B" and lab.time_index.get() == lab.time_scale.get() == 3
        assert lab.canvas.get_tk_widget().winfo_viewable() and plots() == previous
        assert metrics == {k: v.get() for k, v in lab.metric_values.items()}
        assert (path.read_bytes(), path.stat().st_mtime_ns) == before

    attempts, workers = [], [first.worker]
    staged = None
    published_stamp = None
    for phase in ("A", "B", "commit", "published"):
        retained()
        assert set(directory.iterdir()) == {path} and lab._comparison is None
        assert lab.run_button.cget("state") == "normal" and lab.run_button.winfo_viewable()
        late = phase == "published"
        requested = not late
        interior = phase in ("A", "B")
        with _hold_creation(lab, phase) as reached:
            lab.run_button.invoke()
            job = lab._comparison
            assert job is not None and job.worker is not None and job.settings == draft
            workers.append(job.worker)
            root.update_idletasks()
            assert reached.wait(15), (phase, job.progress, errors)
            if interior:
                expected = f"Comparing {phase} · 20/60 steps"
                until = time.monotonic() + 3
                while lab.status.get() != expected and time.monotonic() < until and not errors:
                    root.update()
                    time.sleep(0.01)
                assert lab.status_label.cget("text") == lab.status.get() == expected
            # At the two filesystem boundaries do not pump the poller before
            # invoking Cancel. The worker's commit decision must settle the race.
            progress = job.progress
            assert progress == ((phase, 20, 60) if interior else ("check B", 60, 60))
            assert job.worker.is_alive() and job.result is None and not errors, errors
            assert job.committing is late and not job.published and not job.cancel_requested
            assert lab.run_button.cget("state") == "disabled"
            button = lab.cancel_button
            assert button.cget("text") == "Cancel" and button.cget("state") == "normal"
            client = _lab_window(lab.window, phase)["client"]
            cancel_button = _fitted(button, (phase, "Cancel"))
            status_rect = _fitted(lab.status_label, (phase, "status"))
            others = set(directory.iterdir()) - {path}
            observed_path = None
            if interior:
                assert not others
            else:
                stage, = (p for p in others if p.is_dir())
                assert stage.name.startswith(".lapsim-comparison-") and not stage.is_symlink()
                if late:
                    assert staged is not None and not list(stage.iterdir())
                    destination = directory / (_creation_identity(staged)["run_id"] + ".json")
                    assert others == {stage, destination} and destination.read_bytes() == staged
                    observed_path = destination
                else:
                    assert others == {stage}
                    staged_file, = stage.iterdir()
                    assert staged_file.name == "record.json" and not staged_file.is_symlink()
                    staged = staged_file.read_bytes()
                    assert _creation_identity(staged)["mass_kg"] == 310
                    observed_path = staged_file
            stamp = observed_path.stat().st_mtime_ns if observed_path is not None else None
            button.invoke()
            assert button.cget("state") == "disabled" and job.cancel_requested is requested
            assert lab.status.get() == ("Saving comparison…" if late else "Cancelling comparison…")
            assert lab.status_label.cget("text") == lab.status.get()
            assert lab._comparison is job and job.worker.is_alive() and job.result is None
            retained()
            if observed_path is not None:
                assert (observed_path.read_bytes(), observed_path.stat().st_mtime_ns) == (staged, stamp)
                if late:
                    published_stamp = stamp
        until = time.monotonic() + 15
        while lab._comparison is job and not errors and time.monotonic() < until:
            root.update()
            time.sleep(0.01)
        root.update()
        assert not errors and lab._comparison is None and not job.worker.is_alive(), errors
        assert lab.run_button.cget("state") == "normal" and lab.run_button.winfo_viewable()
        assert not button.winfo_ismapped() and lab._read_settings() == draft
        assert job.cancel_requested is job.cancelled is requested
        assert job.committing is job.published is late and job.start_error is None
        assert job.progress == ((phase, 21, 60) if interior else progress)
        if not late:
            assert job.result[:3] == (None, None, None) and isinstance(job.result[3], CancelledError)
            assert lab.status.get().startswith("Comparison cancelled · nothing saved")
            assert prior["run_id"][:12] in lab.status.get()
            assert set(directory.iterdir()) == {path}
            retained()
        attempts.append({
            "phase": phase, "progress": progress, "stopped": job.progress,
            "cancel_requested": job.cancel_requested, "cancelled": job.cancelled,
            "committing": job.committing, "published": job.published, "worker_exited": True,
            "files": len(list(directory.iterdir())), "client": client,
            "cancel_button": cancel_button, "status_rect": status_rect,
        })
    assert len(set(workers)) == 5 and all(not worker.is_alive() for worker in workers)
    assert staged is not None and not lab.view_note.get() and lab.time_index.get() == 0
    final = saved(job)
    assert final == _creation_identity(staged) and final["run_id"] != prior["run_id"]
    assert lab.runs is not first.result[1] and plots() != previous
    lab.window.tk.call(lab.window.protocol("WM_DELETE_WINDOW"))
    assert lab._closed and not lab.window.winfo_exists()
    root.tk.call(root.protocol("WM_DELETE_WINDOW"))
    assert app._closed and not app._owned_after_ids and not errors, errors
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    published = directory / (final["run_id"] + ".json")
    assert set(directory.iterdir()) == {path, published}
    assert (published.read_bytes(), published.stat().st_mtime_ns) == (staged, published_stamp)
    print("CREATE_SAVED=" + json.dumps({
        "prior": prior, "saved": final, "attempts": attempts,
        "stamps": {path.stem: before[1], published.stem: published_stamp},
        "stage": {k: final[k] for k in ("run_id", "sha256", "bytes")},
        "cursor": {"scenario": "B", "index": 3}, "workers_drained": len(workers),
        "draft_preserved": True, "prior_unchanged": True, "no_orphans": True,
        "late_refused": True, "closed": True,
    }, separators=(",", ":")))


def _choose_lab_close(root, lab, action, *, desktop=False, before_reply=None):
    """Answer the lab's real modal prompt from its own nested Tk event loop."""
    import tkinter as tk

    replies, failures = [], []
    target = root if desktop else lab.window
    deadline = time.monotonic() + 5

    def cancel_stalled():
        dialog = getattr(lab, "close_dialog", None)
        if dialog is not None and dialog.winfo_exists():
            if not failures:
                failures.append("Edit-protection prompt did not close")
            dialog.tk.call(dialog.protocol("WM_DELETE_WINDOW"))

    def answer():
        dialog = getattr(lab, "close_dialog", None)
        try:
            # wait_visibility also pumps Tk. Wait until the lab owns the
            # modal grab so a timer cannot dismiss it during construction.
            if dialog is None or not dialog.winfo_viewable() or dialog.grab_current() is not dialog:
                if time.monotonic() >= deadline:
                    raise TimeoutError("No mapped edit-protection prompt")
                root.after(15, answer)
                return
            for choice, label in (("save", "Save draft"), ("discard", "Discard"), ("cancel", "Cancel")):
                button = lab.close_buttons[choice]
                assert button.winfo_toplevel() is dialog and button.cget("text") == label
                assert button.cget("state") == "normal"
                # On X11 the dialog can own the grab before its packed
                # children are mapped. Recheck the whole row on each tick.
                size = button.winfo_width(), button.winfo_height()
                needed = button.winfo_reqwidth(), button.winfo_reqheight()
                if (not button.winfo_viewable() or min(size) <= 1
                        or size[0] < needed[0] or size[1] < needed[1]):
                    if time.monotonic() >= deadline:
                        raise TimeoutError(("Edit control did not map or fit", choice,
                                            button.winfo_viewable(), size, needed))
                    root.after(15, answer)
                    return
                _fitted(button, ("edit protection", choice))
            if before_reply is not None:
                before_reply()
            lab.close_buttons[action].invoke()
            replies.append(action)
        except (AssertionError, AttributeError, KeyError, OSError, ValueError, tk.TclError) as error:
            failures.append(error)
            # A failed observation must also release a blocking wait_window.
            cancel_stalled()

    root.after(15, answer)
    guard = root.after(5500, cancel_stalled)
    target.tk.call(target.protocol("WM_DELETE_WINDOW"))
    if not desktop or action == "cancel":
        root.after_cancel(guard)
    assert replies == [action] and not failures, (action, replies, failures)


def _edit_snapshot(folder):
    files = set(folder.glob("*"))
    assert all(p.is_file() and not p.is_symlink() for p in files)
    return {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in files}


def _draft_identity(path, fields):
    from lapsim.ui.lab_draft import load_draft

    raw = path.read_bytes()
    loaded, source_id = load_draft(path, fields)
    assert source_id is None and loaded == fields and len(fields) == 35
    assert all(type(value) in (str, bool) for value in fields.values())
    return {
        "sha256": sha256(raw).hexdigest(), "bytes": len(raw),
        "fields_sha256": _draft_hash(loaded), "fields": len(fields),
        "mass_kg": float(loaded["config.mass_kg"]),
    }


def _protect_stopped(root, app, open_lab, records, drafts, errors):
    from concurrent.futures import CancelledError

    from lapsim.ui.lab_draft import list_drafts

    assert not _edit_snapshot(records) and not _edit_snapshot(drafts)
    # Register the clean sibling first. A root close must not retire it
    # before the later, dirty sibling has answered the prompt.
    sibling, lab = open_lab(), open_lab()
    clean = sibling._draft_fields()
    edit, saved = _creation_controls(root, lab, records)
    edit(lab.maneuver_vars["duration_s"], "0.2", 0)
    first = _draft_job(root, lab, lab.run_button, errors)
    prior = saved(first)
    before = _edit_snapshot(records)
    original, = before
    assert prior["mass_kg"] == 300 and original.stem == prior["run_id"]
    lab.time_scale.set(3)
    _select(lab.scenario_menu, "B")
    edit(lab.maneuver_vars["duration_s"], "0.60", 0)
    edit(lab.config_vars["mass_kg"], "310.00", 1)
    root.update()
    fields = lab._draft_fields()
    assert fields["config.mass_kg"] == "310.00" and fields["maneuver.duration_s"] == "0.60"
    assert "Inputs changed" in lab.view_note.get() and lab._read_settings().step_count == 60
    metrics = {k: v.get() for k, v in lab.metric_values.items()}
    assert metrics["time"] == "0.030"
    lines = [line.get_xydata().tobytes() for axis in lab.figure.axes for line in axis.lines]
    assert lines
    with _hold_creation(lab, "B") as reached:
        lab.run_button.invoke()
        job = lab._comparison
        assert job is not None and job.worker is not None and job.worker is not first.worker
        assert reached.wait(15), (job.progress, errors)
        expected = "Comparing B · 20/60 steps"
        until = time.monotonic() + 3
        while lab.status.get() != expected and not errors and time.monotonic() < until:
            root.update()
            time.sleep(0.01)
        assert lab.status_label.cget("text") == expected and job.progress == ("B", 20, 60)
        _fitted(lab.cancel_button, "Cancel before protecting edits")
        assert lab.save_draft_button.cget("state") == "disabled"
        assert lab.cancel_button.cget("state") == "normal" and job.worker.is_alive()
        lab.cancel_button.invoke()
        assert job.cancel_requested and lab.status.get() == "Cancelling comparison…"
    until = time.monotonic() + 15
    while lab._comparison is job and not errors and time.monotonic() < until:
        root.update()
        time.sleep(0.01)
    root.update()
    assert not errors and lab._comparison is None and not job.worker.is_alive(), errors
    assert job.cancelled and isinstance(job.result[3], CancelledError)
    assert job.progress == ("B", 21, 60) and not job.committing and not job.published
    status = lab.status.get()
    assert status.startswith("Comparison cancelled · nothing saved") and prior["run_id"][:12] in status

    def preserved():
        assert not errors and not app._closed and app._root_close is None, errors
        assert app._dynamics_labs == (sibling, lab) and sibling._draft_fields() == clean
        for child in (sibling, lab):
            assert child.window.winfo_viewable() and not child._closed and not child._close_requested
            assert child._comparison is None and child.run_button.cget("state") == "normal"
        assert lab._draft_fields() == fields and lab.status_label.cget("text") == lab.status.get() == status
        assert lab.settings is first.settings and lab.runs is first.result[1]
        assert lab.inspected_scenario.get() == "B" and lab.time_index.get() == lab.time_scale.get() == 3
        assert metrics == {k: v.get() for k, v in lab.metric_values.items()}
        assert lab.canvas.get_tk_widget().winfo_viewable() and "Inputs changed" in lab.view_note.get()
        assert lines == [line.get_xydata().tobytes() for axis in lab.figure.axes for line in axis.lines]
        assert _edit_snapshot(records) == before and not _edit_snapshot(drafts)

    preserved()
    for desktop in (False, True):
        _choose_lab_close(root, lab, "cancel", desktop=desktop)
        root.update()
        preserved()
    _choose_lab_close(root, lab, "save", desktop=True)
    assert app._closed and sibling._closed and lab._closed and not errors, errors
    assert not app._owned_after_ids and not app._dynamics_labs and _edit_snapshot(records) == before
    path, = list_drafts()
    snapshot = _edit_snapshot(drafts)
    assert set(snapshot) == {path}
    print("EDITS_STOPPED=" + json.dumps({
        "prior": prior, "first_draft": _draft_identity(path, fields),
        "stamps": [before[original][1], snapshot[path][1]],
        "stopped": {"side": "B", "observed": 20, "acknowledged": job.progress[1],
                    "total": 60, "worker_exited": True, "cursor": 3},
        "individual_cancel": True, "root_cancel": True, "sibling_preserved": True, "root_saved": True,
    }))


def _draft_ready(root, *controls):
    """A mapped dialog can still have unmapped children on X11."""
    until = time.monotonic() + 3
    while True:
        root.update()
        pending = [str(w) for w in controls if not w.winfo_viewable()
                   or min(w.winfo_width(), w.winfo_height()) <= 1
                   or (w.winfo_class() == "Button" and (
                       w.winfo_width() < w.winfo_reqwidth() or w.winfo_height() < w.winfo_reqheight()))]
        if not pending:
            break
        if time.monotonic() >= until:
            raise TimeoutError(("Draft controls did not map or fit", pending))
        time.sleep(0.01)
    for widget in controls:
        _fitted(widget, str(widget), natural=widget.winfo_class() == "Button")


def _browse_edits(root, owner, count):
    from lapsim.ui.lab_draft import list_drafts

    _draft_ready(root, owner.drafts_button)
    assert owner.drafts_button.cget("text") == "Drafts…" and owner.drafts_button.cget("state") == "normal"
    _fitted(owner.drafts_button, "Drafts")
    owner.drafts_button.invoke()
    _draft_ready(root, owner.draft_list, owner.draft_preview, owner.cancel_draft_button, owner.resume_button)
    dialog = owner.draft_dialog
    assert dialog.winfo_viewable() and owner.draft_list.size() == count and not owner.draft_list.curselection()
    assert owner.draft_list.get(0, "end") == tuple(path.stem for path in list_drafts())
    _fitted(owner.draft_list, "Saved draft list", natural=False)
    assert owner.resume_button.cget("state") == "disabled"
    assert owner.cancel_draft_button.cget("text") == "Cancel" and owner.cancel_draft_button.cget("state") == "normal"
    assert owner.draft_preview.cget("state") == "disabled"
    return dialog


def _inspect_preview(root, owner, fields):
    """Read the published Tk text, including raw unfinished entries and inactive patch controls."""
    from lapsim.ui.lab_draft import preview_rows

    owner.draft_list.event_generate("<<ListboxSelect>>")
    _draft_ready(root, owner.draft_preview, owner.resume_button)
    assert owner.draft_preview.cget("state") == "disabled" and "35 fields" in owner.draft_status.get()
    assert owner.resume_button.cget("state") == "normal"
    rows = owner.draft_preview.get("1.0", "end-1c").splitlines()
    assert len(rows) == len(fields) == 35
    assert rows == [f"{label}\t{value}" for label, value in preview_rows(fields)]
    by_label = dict(row.split("\t", 1) for row in rows)
    assert len(by_label) == 35
    assert sorted(by_label.values()) == sorted(
        ("On" if value else "Off") if isinstance(value, bool) else json.dumps(value)
        for value in fields.values()
    )
    for label, key in (("Mass (kg)", "config.mass_kg"), ("Duration (s)", "maneuver.duration_s"),
                       ("A FL torque (N·m)", "torque.A.0"), ("B RR torque (N·m)", "torque.B.3"),
                       ("Patch X min (m)", "environment.x_min_m")):
        assert by_label[label] == json.dumps(fields[key])
    assert by_label["Require equal total torque"] == ("On" if fields["equal_total"] else "Off")
    assert by_label["Enable low-grip rectangle"] == ("On" if fields["patch_enabled"] else "Off")
    return _draft_hash(rows)


def _resume_edits(root, app, owner, fields, count):
    dialog = _browse_edits(root, owner, count)
    owner.draft_list.selection_set(0)
    assert owner.draft_list.curselection() == (0,)
    _inspect_preview(root, owner, fields)
    return _resume_selected(root, app, owner, fields, dialog)


def _resume_selected(root, app, owner, fields, dialog):
    assert owner.resume_button.cget("text") == "Resume in new lab"
    assert owner.resume_button.cget("state") == "normal"
    _fitted(owner.resume_button, "Resume in new lab")
    owner.resume_button.invoke()
    _draft_ready(root, app._dynamics_labs[-1].save_draft_button)
    assert not dialog.winfo_exists()
    sibling = app._dynamics_labs[-1]
    assert sibling is not owner and sibling.window.winfo_viewable() and owner.window.winfo_viewable()
    assert sibling._draft_fields() == fields and sibling.source_run_id is None
    assert sibling._comparison is sibling.settings is sibling.runs is None
    return sibling


def _protect_reopened(root, app, open_lab, records, drafts, errors):
    from lapsim.ui.lab_draft import list_drafts, load_draft

    before, archive = _edit_snapshot(records), _edit_snapshot(drafts)
    original, = before
    first, = list_drafts()
    assert set(archive) == {first}
    owner = open_lab()
    template = owner._draft_fields()
    fields, source = load_draft(first, template)
    assert source is None and fields["config.mass_kg"] == "310.00" and fields["maneuver.duration_s"] == "0.60"
    identity = _draft_identity(first, fields)
    lab = _resume_edits(root, app, owner, fields, 1)
    assert _edit_snapshot(records) == before and _edit_snapshot(drafts) == archive
    assert owner._draft_fields() == template and lab._read_settings().step_count == 60
    edit, saved = _creation_controls(root, lab, records)
    job = _draft_job(root, lab, lab.run_button, errors)
    result = saved(job)
    assert result["mass_kg"] == 310 and job.committing and job.published and not job.cancelled
    assert not lab.view_note.get() and lab._draft_fields() == fields
    retained = _edit_snapshot(records)
    assert retained[original] == before[original] and set(retained) == {
        original, records / (result["run_id"] + ".json"),
    }
    edit(lab.config_vars["mass_kg"], "315.00", 1)
    changed = lab._draft_fields()
    assert changed == {**fields, "config.mass_kg": "315.00"} and "Inputs changed" in lab.view_note.get()
    _choose_lab_close(root, lab, "save")
    root.update()
    assert lab._closed and not lab.window.winfo_exists() and not errors, errors
    second, old = list_drafts()
    both = _edit_snapshot(drafts)
    assert old == first and first != second and set(both) == {first, second}
    assert both[first] == archive[first] and _edit_snapshot(records) == retained
    next_identity = _draft_identity(second, changed)
    assert identity["sha256"] != next_identity["sha256"]
    latest = _resume_edits(root, app, owner, changed, 2)
    edit_latest, _ = _creation_controls(root, latest, records)
    edit_latest(latest.config_vars["mass_kg"], "325", 1)
    assert latest._draft_fields() == {**changed, "config.mass_kg": "325"}
    _choose_lab_close(root, latest, "discard", desktop=True)
    assert app._closed and owner._closed and latest._closed and not errors, errors
    assert not app._owned_after_ids and not app._dynamics_labs
    assert _edit_snapshot(records) == retained and _edit_snapshot(drafts) == both
    _reopen_creation()
    assert _edit_snapshot(records) == retained and _edit_snapshot(drafts) == both
    print("EDITS_REOPENED=" + json.dumps({
        "saved": result, "drafts": [identity, next_identity],
        "stamps": [before[original][1], archive[first][1]],
        "prior_unchanged": True, "drafts_unchanged": True, "individual_saved": True,
        "root_discard": True, "closed": True,
    }))


def _close_clean_labs(root, app, errors):
    """Fail a dirty-prompt regression without waiting out the process budget."""
    labs = app._dynamics_labs
    assert labs and all(lab._draft_fields() == lab._draft_baseline for lab in labs)

    def prompt_guard():
        for lab in labs:
            dialog = lab.close_dialog
            if dialog is not None and dialog.winfo_exists():
                errors.append("Clean draft prompted on exit")
                dialog.tk.call(dialog.protocol("WM_DELETE_WINDOW"))

    root.after(5000, prompt_guard)
    root.tk.call(root.protocol("WM_DELETE_WINDOW"))
    assert app._closed and all(lab._closed for lab in labs) and not errors, errors
    assert not app._owned_after_ids and not app._dynamics_labs


def _preview_save(root, app, open_lab, records, drafts, errors):
    """Save inputs without running them or replacing the comparison being inspected."""
    from lapsim.ui.lab_draft import list_drafts

    assert not _edit_snapshot(records) and not _edit_snapshot(drafts)
    lab = open_lab()
    edit, saved = _creation_controls(root, lab, records)
    edit(lab.maneuver_vars["duration_s"], "0.2", 0)
    first = _draft_job(root, lab, lab.run_button, errors)
    prior = saved(first)
    before = _edit_snapshot(records)
    original, = before
    assert prior["mass_kg"] == 300 and original.stem == prior["run_id"]
    lab.time_scale.set(3)
    _select(lab.scenario_menu, "B")
    root.update()
    initial = lab._draft_fields()
    metrics = {k: v.get() for k, v in lab.metric_values.items()}
    assert metrics["time"] == "0.030" and not lab.draft_notice.get()
    lines = [line.get_xydata().tobytes() for axis in lab.figure.axes for line in axis.lines]
    assert lines and lab._draft_baseline == initial

    def retained(fields):
        assert not errors and not lab._closed and app._dynamics_labs == (lab,), errors
        assert lab._draft_fields() == fields and "Inputs changed" in lab.view_note.get()
        assert lab._comparison is None and lab.run_button.cget("state") == "normal"
        assert lab.settings is first.settings and lab.runs is first.result[1]
        assert lab.inspected_scenario.get() == "B" and lab.time_index.get() == lab.time_scale.get() == 3
        assert lab.canvas.get_tk_widget().winfo_viewable()
        assert lines == [line.get_xydata().tobytes() for axis in lab.figure.axes for line in axis.lines]
        assert metrics == {k: v.get() for k, v in lab.metric_values.items()}
        assert _edit_snapshot(records) == before

    archive, identities, stamps = {}, [], [before[original][1]]
    edited = {**initial, "config.mass_kg": "320.50"}
    for variable, text, fraction, fields in (
        (lab.config_vars["mass_kg"], "320.50", 1, edited),
        (lab.maneuver_vars["duration_s"], "1e-", 0, {**edited, "maneuver.duration_s": "1e-"}),
    ):
        edit(variable, text, fraction)
        button = lab.save_draft_button
        _draft_ready(root, button)
        assert button.cget("text") == "Save draft" and button.cget("state") == "normal"
        assert lab._draft_baseline != fields and not lab.draft_notice.get()
        retained(fields)
        button.invoke()
        assert lab._comparison is None and lab._draft_baseline == fields
        _draft_ready(root, button, lab.draft_notice_label)
        retained(fields)
        after = _edit_snapshot(drafts)
        new, = set(after) - set(archive)
        assert all(after[path] == snapshot for path, snapshot in archive.items())
        assert list_drafts()[0] == new
        clock = new.stem.split("_")[1][:6]
        assert lab.draft_notice_label.cget("text") == lab.draft_notice.get() == (
            f"Saved {clock[:2]}:{clock[2:4]}:{clock[4:]} UTC"
        )
        _fitted(lab.draft_notice_label, "Saved draft time")
        identities.append(_draft_identity(new, fields))
        stamps.append(after[new][1])
        archive = after
    assert len(archive) == 2 and identities[0]["fields_sha256"] != identities[1]["fields_sha256"]
    _close_clean_labs(root, app, errors)
    assert _edit_snapshot(records) == before and _edit_snapshot(drafts) == archive
    print("PREVIEW_SAVED=" + json.dumps({
        "prior": prior, "drafts": identities, "stamps": stamps,
        "cursor": {"scenario": "B", "index": 3}, "no_extra_comparison": True, "clean_close": True,
    }))


def _preview_reopen(root, app, open_lab, records, drafts, errors):
    """Preview two genuine edits and refuse a separately altered test snapshot."""
    from lapsim.ui.lab_draft import _draft_bytes, list_drafts, load_draft, save_draft

    before, archive = _edit_snapshot(records), _edit_snapshot(drafts)
    original, = before
    unfinished, complete = list_drafts()
    assert set(archive) == {complete, unfinished}
    owner = open_lab()
    template = owner._draft_fields()
    edited = {**template, "config.mass_kg": "320.50", "maneuver.duration_s": "0.2"}
    partial = {**edited, "maneuver.duration_s": "1e-"}
    identities = [_draft_identity(complete, edited), _draft_identity(unfinished, partial)]

    def unchanged():
        assert not errors and app._dynamics_labs == (owner,) and owner.window.winfo_viewable(), errors
        assert owner._draft_fields() == template and owner._comparison is owner.settings is owner.runs is None
        assert _edit_snapshot(records) == before
        assert all((p.read_bytes(), p.stat().st_mtime_ns) == data for p, data in archive.items())

    def select(path):
        index = list_drafts().index(path)
        owner.draft_list.selection_clear(0, "end")
        owner.draft_list.selection_set(index)
        assert owner.draft_list.curselection() == (index,) and owner.draft_list.get(index) == path.stem

    dialog = _browse_edits(root, owner, 2)
    previews = []
    for path, fields in ((complete, edited), (unfinished, partial)):
        select(path)
        previews.append(_inspect_preview(root, owner, fields))
        unchanged()
    assert previews[0] != previews[1]
    owner.cancel_draft_button.invoke()
    root.update()
    assert not dialog.winfo_exists() and _edit_snapshot(drafts) == archive
    unchanged()

    # Only this disposable third file is mutated. A valid replacement with
    # the same name and byte count must not authorize unseen settings.
    spare = save_draft(edited, None)
    assert spare not in archive
    dialog = _browse_edits(root, owner, 3)
    select(spare)
    assert _inspect_preview(root, owner, edited) == previews[0]
    other = {**edited, "config.mass_kg": "321.50"}
    replacement = _draft_bytes(spare.name, other, None)
    assert len(replacement) == spare.stat().st_size
    spare.write_bytes(replacement)
    assert load_draft(spare, template) == (other, None)
    owner.resume_button.invoke()
    root.update()

    def refused(message):
        unchanged()
        assert dialog.winfo_viewable() and owner.draft_status.get().startswith(message)
        assert owner.resume_button.cget("state") == owner.draft_preview.cget("state") == "disabled"
        assert owner.draft_preview.get("1.0", "end-1c") == ""

    refused("Cannot resume.")
    select(complete)
    assert _inspect_preview(root, owner, edited) == previews[0]
    spare.write_bytes(b"{")
    select(spare)
    owner.draft_list.event_generate("<<ListboxSelect>>")
    root.update()
    refused("Cannot preview.")
    select(unfinished)
    assert _inspect_preview(root, owner, partial) == previews[1]
    sibling = _resume_selected(root, app, owner, partial, dialog)
    assert app._dynamics_labs == (owner, sibling) and owner._draft_fields() == template
    restored = _draft_hash(sibling._draft_fields())
    assert restored == identities[1]["fields_sha256"] and sibling.maneuver_vars["duration_s"].get() == "1e-"
    _close_clean_labs(root, app, errors)
    remaining = _edit_snapshot(drafts)
    assert remaining.pop(spare)[0] == b"{" and remaining == archive and _edit_snapshot(records) == before
    print("PREVIEW_REOPENED=" + json.dumps({
        "prior": _creation_identity(before[original][0]), "drafts": identities,
        "stamps": [before[original][1], archive[complete][1], archive[unfinished][1]],
        "preview_rows": len(partial), "preview_sha256": previews, "restored_fields_sha256": restored,
        "cancelled": True, "changed_refused": True, "damaged_refused": True, "source_unchanged": True,
    }))


def _joint_identity(store, drafts, fields):
    """Bind all three reviewed artifacts across fresh desktop interpreters."""
    from dataclasses import asdict

    from lapsim.ui.course_catalog import SYNTHETIC_DEMO_COURSE_ID

    seed, profile = store.list_profiles()
    assert seed.name == "Existing Prius" and profile.name == "Exit precision copy"
    assert profile.profile_id != seed.profile_id and profile.inputs == {
        key: float(text) for key, text in _garage_values().items()
    }
    assert not list(store.path.parent.glob(".car_profiles_*.tmp"))
    snapshot = _edit_snapshot(drafts)
    path, = snapshot
    setups = _edit_snapshot(store.path.parent / "centerline_setups")
    source, = setups
    raw, stamp = setups[source]
    assert source.name == sha256(raw).hexdigest() + ".json"
    document = json.loads(raw)
    assert document["format"] == "lapsim.centerline.v1" and document["name"] == _JOINT_SETUP
    setup = document["setup"]
    assert setup["profile_id"] == "prius_2026_le" and setup["saved_car_sha256"] is None
    assert setup["course_id"] == SYNTHETIC_DEMO_COURSE_ID and setup["cells"] == 392
    run_fields = {"solver_step_m": "1", "torque_request_percent": "80", "road_grip_percent": "100"}
    assert setup["inputs"] == {**_garage_values(), **run_fields}
    return {
        "seed": asdict(seed), "profile": asdict(profile),
        "profile_sha256": sha256(store.path.read_bytes()).hexdigest(),
        "draft": _draft_identity(path, fields),
        "stamps": [store.path.stat().st_mtime_ns, snapshot[path][1]],
        "setup_exit": {
            "setup_id": source.stem, "source_id": setup["profile_id"], "cells": setup["cells"],
            "run_fields": run_fields, "stamp": stamp, "car_fields": len(profile.inputs), "draft_fields": len(fields),
        },
    }


def _joint_save(root, app, open_lab, records, drafts, errors):
    from lapsim.experiments import default_run_directory
    from lapsim.ui.course_catalog import COURSE_OPTIONS, SYNTHETIC_DEMO_COURSE_ID
    from lapsim.ui.garage import CAR_INPUT_KEYS

    runs = default_run_directory().resolve()
    assert runs.is_relative_to(Path.cwd().resolve()) and not _edit_snapshot(runs)
    store = app.profile_store
    seed, = store.list_profiles()
    original = store.path.read_bytes(), store.path.stat().st_mtime_ns
    values = _garage_values()
    assert set(values) == set(CAR_INPUT_KEYS)
    _show_setting(app, {}, "course", app.course_menu)
    _select(app.course_menu, next(c.label for c in COURSE_OPTIONS if c.course_id == SYNTHETIC_DEMO_COURSE_ID))
    _edit(app.entry_by_key["solver_step_m"], "1")
    for key, text in {**values, "torque_request_percent": "80", "road_grip_percent": "100"}.items():
        entry = app.entry_by_key[key]
        _show_setting(app, {}, key, entry)
        _edit(entry, text)
    lab = open_lab()
    initial = lab._draft_fields()
    edit, _ = _creation_controls(root, lab, records)
    edit(lab.config_vars["mass_kg"], "310.00", 1)
    edit(lab.maneuver_vars["duration_s"], "1e-", 0)
    root.update()
    fields = {**initial, "config.mass_kg": "310.00", "maneuver.duration_s": "1e-"}
    assert len(fields) == 35 and lab._draft_fields() == fields and lab.source_run_id is None
    assert app.cell_count_text.get() == "Centerline grid: 392 cells"
    stop = _stop_active_lap(root, app, runs, errors, review_edits=True)
    assert stop is not None and stop["cells"] == [1, 2, 2] and stop["worker_exited"]

    def unchanged():
        assert not errors and not app._closed and app._lap_job is None and not app.run_in_progress, errors
        assert app._dynamics_labs == (lab,) and lab.window.winfo_viewable() and not lab._closed
        assert lab._comparison is lab.settings is lab.runs is None
        assert lab._draft_fields() == fields and lab._draft_baseline == initial
        assert {key: app.entry_by_key[key].get() for key in CAR_INPUT_KEYS} == values
        assert app.profile_var.get() == app.profile_id_to_display["prius_2026_le"]
        assert (store.path.read_bytes(), store.path.stat().st_mtime_ns) == original
        assert app.saved_profiles == {seed.profile_id: seed}
        assert not list(store.path.parent.glob(".car_profiles_*.tmp"))
        assert not _edit_snapshot(drafts) and not _edit_snapshot(records) and not _edit_snapshot(runs)
        assert not _edit_snapshot(store.path.parent / "centerline_setups")
        assert app.course_spec.course_id == SYNTHETIC_DEMO_COURSE_ID
        assert tuple(app.inputs[k].get() for k in _SETUP_INPUTS) == ("1", "80", "100")

    def review(action, lab_action=None, *, name=None, refusal=None, setup_action=None):
        unchanged()
        _switch_profile(root, app, None, action, name=name, refusal=refusal, lab=lab,
                        lab_action=lab_action, unchanged=unchanged, setup_action=setup_action)
        if "cancel" in (action, setup_action, lab_action):
            unchanged()
            assert not lab._root_review and not lab._close_requested and lab.close_dialog is None
            assert lab.run_button.cget("state") == app.run_button.cget("state") == "normal"

    review("cancel")
    radius = app.entry_by_key["tire_radius_m"]
    _show_setting(app, {}, "radius", radius)
    for raw in ("3e-", _garage_values()["tire_radius_m"]):
        _edit(radius, raw)
        values["tire_radius_m"] = raw
        root.update()
        if raw == "3e-":
            review("cancel", name="Invalid radius", refusal="radius")
    review("cancel", name=seed.name, refusal="already")
    review("save", name="Exit precision copy", setup_action="cancel")
    review("save", "cancel", name="Exit precision copy", setup_action="save")
    review("discard", "cancel", setup_action="discard")
    review("save", "save", name="Exit precision copy", setup_action="save")
    assert not errors and lab._closed and not _edit_snapshot(records) and not _edit_snapshot(runs), errors
    assert store.list_profiles()[0] == seed
    print("SETUP_DECISIONS=" + json.dumps({
        "veto_before_lab": True, "veto_after_setup_save": True, "veto_after_setup_discard": True,
        "no_early_writes": True, "saved_together": True,
    }))
    print("JOINT_SAVED=" + json.dumps({
        **_joint_identity(store, drafts, fields), "stop": stop, "pending_close_blocked": True,
        "garage_cancelled": True, "invalid_refused": True, "duplicate_refused": True,
        "save_then_lab_cancel": True, "discard_then_lab_cancel": True, "no_early_writes": True,
    }))


def _joint_reopen(root, app, open_lab, records, drafts, errors):
    from lapsim.experiments import default_run_directory
    from lapsim.ui.course_catalog import SYNTHETIC_DEMO_COURSE_ID

    runs = default_run_directory().resolve()
    assert runs.is_relative_to(Path.cwd().resolve()) and not _edit_snapshot(runs) and not _edit_snapshot(records)
    store = app.profile_store
    original = store.path.read_bytes(), store.path.stat().st_mtime_ns
    archive = _edit_snapshot(drafts)
    setups = _edit_snapshot(store.path.parent / "centerline_setups")
    _, profile = store.list_profiles()
    _show_setting(app, {}, "profile", app.profile_menu)
    _switch_profile(root, app, profile.profile_id, None)
    restored = {key: float(app.entry_by_key[key].get()) for key in profile.inputs}
    assert restored == profile.inputs and len(restored) == 7
    # The independent Garage copy was verified above. Restore the original
    # source and the raw overrides, not the newly saved copy's rounded text.
    _setup_dialog(root, app, "restore", joint=True)
    assert app.profile_var.get() == app.profile_id_to_display["prius_2026_le"]
    assert app.course_spec.course_id == SYNTHETIC_DEMO_COURSE_ID
    assert app._car_text() != app._car_baseline and app.cell_count_text.get() == "Centerline grid: 392 cells"
    raw = {**_garage_values(), "solver_step_m": "1", "torque_request_percent": "80", "road_grip_percent": "100"}
    assert {key: var.get() for key, var in app.inputs.items()} == raw
    owner = open_lab()
    fields = {**owner._draft_fields(), "config.mass_kg": "310.00", "maneuver.duration_s": "1e-"}
    lab = _resume_edits(root, app, owner, fields, 1)
    identity = _joint_identity(store, drafts, fields)
    digest = _draft_hash(lab._draft_fields())
    assert digest == identity["draft"]["fields_sha256"] and lab._draft_baseline == fields
    edit, _ = _creation_controls(root, lab, records)
    edit(lab.config_vars["mass_kg"], "311.000", 1)
    mass = app.entry_by_key["mass_kg"]
    _show_setting(app, {}, "mass", mass)
    _edit(mass, "1600.000")
    _edit(app.entry_by_key["solver_step_m"], "1e-")
    root.update()

    def unchanged():
        assert mass.get() == "1600.000" and lab._draft_fields() == {**fields, "config.mass_kg": "311.000"}
        assert not owner._closed and not lab._closed and not errors, errors
        assert (store.path.read_bytes(), store.path.stat().st_mtime_ns) == original
        assert _edit_snapshot(drafts) == archive
        assert app.entry_by_key["solver_step_m"].get() == "1e-"
        assert _edit_snapshot(store.path.parent / "centerline_setups") == setups

    _switch_profile(root, app, None, "discard", lab=lab, lab_action="discard", unchanged=unchanged,
                    setup_action="discard", setup_disabled=True)
    assert not errors and owner._closed and lab._closed, errors
    assert (store.path.read_bytes(), store.path.stat().st_mtime_ns) == original
    assert _edit_snapshot(drafts) == archive and not _edit_snapshot(records) and not _edit_snapshot(runs)
    assert _edit_snapshot(store.path.parent / "centerline_setups") == setups
    print("SETUP_REOPEN=" + json.dumps({
        "restored": True, "restored_raw_fields": len(raw), "unsaved_overrides": True,
        "discarded": True, "bytes_and_stamp_retained": True,
    }))
    print("JOINT_REOPENED=" + json.dumps({
        **identity, "restored_fields_sha256": digest, "restored_inputs": restored,
        "discard_both": True, "unchanged": True, "closed": True,
    }))


def _finish_and_export(root, app, runs, destination):
    """Script only the native replies. Keep the real WM protocol, save, export and Garage controls."""
    from unittest.mock import patch

    from lapsim.experiments import RunRecord
    from lapsim.ui import app as ui

    _check_garage_environment(destination.parent)
    assert destination.parent.name.startswith("lapsim-close-") and _current_stamp(destination) is None
    decisions, jobs, saves, published = [], [], [], []
    original_save = RunRecord.save_with_receipt

    def count_save(*args, **kwargs):
        receipt = original_save(*args, **kwargs)
        saves.append((threading.current_thread(), receipt))
        return receipt

    def close(job):
        jobs.append(job)
        assert job.worker.is_alive() and job.terminal is None
        root.tk.call(root.protocol("WM_DELETE_WINDOW"))
        assert job.closing and not job.prompting and not job.stop_requested
        assert app.stop_lap_button.cget("state") == "disabled"

    def finish(title, message, *, default, parent):
        job, = jobs
        assert title == "Close LapSim?" and "Finish this run and save" in message
        assert default == "no" and parent is root and app._lap_job is job and job.prompting
        decisions.append("finish_yes")
        return True

    def retired_receipt():
        job, = jobs
        (worker, receipt), = saves
        assert worker is job.worker
        assert not job.worker.is_alive() and app._lap_job is None and app._handling_result and app._receipt_dialog
        assert job.terminal[0] == "single" and job.terminal[2] is None and job.terminal[1][6] is receipt
        assert receipt.path == runs / f"{receipt.run_id}.json"
        return receipt

    def consent(title, message, *, default, parent):
        retired_receipt()
        assert title == "Save original lap receipt?" and default == "cancel" and parent is root
        assert "absolute path" in message and "Keep both files private" in message
        assert "stays saved even if you cancel a later review" in message
        decisions.append("receipt_yes")
        return True

    def cancel_garage(limit):
        dialog = app.profile_switch_dialog
        if dialog is not None and dialog.winfo_viewable() and dialog.grab_current() is dialog:
            button = app.profile_switch_buttons["cancel"]
            if (button.winfo_viewable() and button.winfo_width() >= button.winfo_reqwidth()
                    and button.winfo_height() >= button.winfo_reqheight()):
                _fitted(button, "Keep Garage edits after receipt export")
                assert button.cget("text") == "Cancel" and button.cget("state") == "normal"
                stamp = _current_stamp(destination)
                assert stamp is not None and not app._receipt_dialog
                published.append(stamp)
                decisions.append("garage_cancel")
                button.invoke()
                return
        assert time.monotonic() < limit, "Garage prompt did not map after receipt export"
        root.after(15, cancel_garage, limit)

    def choose(*, parent, title, initialfile, defaultextension, filetypes):
        receipt = retired_receipt()
        assert title == "Save original lap receipt to a new file" and parent is root
        assert initialfile == f"{receipt.run_id[:12]}.receipt.json" and defaultextension == ".json"
        assert filetypes == (("Lap receipt", "*.json"),) and _current_stamp(destination) is None
        decisions.append("filename")
        root.after(15, cancel_garage, time.monotonic() + 5)
        return str(destination)

    with (
        patch.object(RunRecord, "save_with_receipt", count_save),
        patch.object(ui.messagebox, "askyesno", finish),
        patch.object(ui.messagebox, "askyesnocancel", consent),
        patch.object(ui.filedialog, "asksaveasfilename", choose),
    ):
        lap, record, receipt = _run_restored_lap(root, app, runs, on_start=close)
    assert decisions == ["finish_yes", "receipt_yes", "filename", "garage_cancel"]
    assert app.profile_switch_dialog is None and app._root_close is None and not app._closed
    (_, original), = saves
    stamp, = published
    assert original is receipt and _current_stamp(destination) == stamp
    return lap, record, receipt, stamp, decisions


def _joint_lap(root, app):
    """Reopen the exact stopped setup in a third app and run its unedited controls."""
    from dataclasses import asdict

    from lapsim.experiments import default_run_directory
    from lapsim.ui.course_catalog import SYNTHETIC_DEMO_COURSE_ID
    from lapsim.ui.presets import VehicleSetup

    home = Path.cwd().resolve(strict=True)
    store = app.profile_store.path
    runs = default_run_directory()
    assert store == store.resolve(strict=True) == home / "local/LapSim/car_profiles.json"
    assert runs == runs.resolve() == home / ("local" if os.name == "nt" else "xdg") / "LapSim/runs"
    assert not _edit_snapshot(runs)
    folder = store.parent / "centerline_setups"
    assert folder.resolve(strict=True) == folder
    path, = _edit_snapshot(folder)
    raw = path.read_bytes()
    assert path.name == sha256(raw).hexdigest() + ".json"
    snapshot = json.loads(raw)
    setup = snapshot["setup"]
    assert snapshot["name"] == _JOINT_SETUP and setup["profile_id"] == "prius_2026_le"
    assert setup["course_id"] == SYNTHETIC_DEMO_COURSE_ID
    expected = {**_garage_values(), "solver_step_m": "1", "torque_request_percent": "80", "road_grip_percent": "100"}
    assert setup["inputs"] == expected
    _setup_dialog(root, app, "restore", joint=True)
    assert app.course_spec.course_id == SYNTHETIC_DEMO_COURSE_ID and app.course_var.get() == app.course_spec.label
    assert app.profile_var.get() == app.profile_id_to_display["prius_2026_le"]
    assert app.driving_mode_var.get() == "Centerline (default)" and app._car_text() != app._car_baseline
    assert {key: var.get() for key, var in app.inputs.items()} == expected
    car = VehicleSetup(**{k: float(v) for k, v in _garage_values().items()}, torque_request_fraction=0.8)
    assert app._read_run_inputs() == (car, 1.0, 0.8) and app._read_road_grip_multiplier() == 1.0
    assert app.cell_count_text.get() == "Centerline grid: 392 cells"
    assert not _edit_snapshot(runs)
    destination = home / "finished.receipt.json"
    lap, record, receipt, exported, decisions = _finish_and_export(root, app, runs, destination)
    settings, trace = record["settings"], record["telemetry"]
    assert record["run_id"] == receipt.run_id and settings["profile_id"] == setup["profile_id"]
    assert record["configuration"]["selected_profile_id"] == setup["profile_id"]
    assert record["configuration"]["user_overrides"] == asdict(car)
    assert settings["track"]["id"] == setup["course_id"] and "path_planning" not in settings
    assert settings["solver"]["requested_maximum_cell_length_m"] == 1.0
    assert settings["driver"]["torque_request_fraction"] == 0.8
    assert settings["conditions"]["road_grip_multiplier"] == 1.0
    assert trace["sample_count"] == settings["track"]["cell_count"] == setup["cells"] == 392
    assert len(trace["sample_time_s"]) == len(trace["sample_distance_m"]) == 392
    assert all(len(ch["values"]) == 392 for ch in trace["channels"].values())
    # Independent #228 Linux reference. Peak is the maximum recorded cell
    # end, excluding the higher initial speed. Use the same cross-OS bounds.
    for field, reference, tolerance in (
        ("lap_s", 17.266391110930257, 0.01), ("kwh", 0.045701903861392106, 1e-5),
        ("final_soc", 0.9986439956132699, 1e-5), ("start_mps", 14.317589918580296, 0.01),
        ("end_mps", 10.521753890140113, 0.01), ("peak_mps", 14.276128133141583, 0.01),
        ("distance_m", 195.3982236861558, 1e-8),
    ):
        assert abs(lap[field] - reference) <= tolerance, (field, lap[field], reference)
    before = _edit_snapshot(runs)
    assert set(before) == {receipt.path} and {key: var.get() for key, var in app.inputs.items()} == expected
    baseline = app._car_baseline
    recovery = _verify_recovery(home, receipt, lap["telemetry_sha256"], _moved_verifier(root, app, receipt))
    assert _edit_snapshot(runs) == before and {key: var.get() for key, var in app.inputs.items()} == expected
    assert app._car_text() != app._car_baseline == baseline
    # Restore cleared the Centerline edits. Only Garage overrides need a decision.
    _switch_profile(root, app, None, "discard")
    assert app._closed and not app._owned_after_ids and _edit_snapshot(runs) == before
    assert _current_stamp(destination) == exported
    print("_FINISHED_SAVE=" + json.dumps({
        "decisions": [*decisions, "garage_discard"], "receipt_sha256": sha256(exported[0]).hexdigest(),
        "receipt_bytes": len(exported[0]), "mtime_ns": exported[1], "lap_saves": 1,
        "worker_exited_before_export": True, "original_receipt": True, "closed": True,
    }, separators=(",", ":")))
    print("REPLAY_RECOVERY=" + json.dumps(recovery, separators=(",", ":")))
    print("JOINT_LAP=" + json.dumps({
        **lap, "setup_id": path.stem, "source_id": setup["profile_id"], "garage_discarded": True,
    }))


def _protect_edits(root, *, reopen, preview=False, garage_close=False):
    import tkinter as tk

    from lapsim.experiments.dynamics_record import default_dynamics_run_directory
    from lapsim.ui.app import LapSimDesktop
    from lapsim.ui.lab_draft import default_draft_directory

    errors = []

    def failed(*exc):
        errors.append("".join(traceback.format_exception(*exc)))
        if garage_close:
            root.quit()

    root.report_callback_exception = failed
    records = default_dynamics_run_directory().resolve()
    drafts = default_draft_directory().resolve()
    assert records != drafts and all(path.is_relative_to(Path.cwd().resolve()) for path in (records, drafts))
    if garage_close:
        from lapsim.ui.garage import ProfileStore, default_profile_path
        from lapsim.ui.presets import VehicleSetup

        path = default_profile_path().resolve()
        assert path.is_relative_to(Path.cwd().resolve())
        if not reopen:
            assert not path.exists()
            ProfileStore(path).save("Existing Prius", VehicleSetup())
    app = LapSimDesktop(root)
    root.update()

    def open_lab():
        button, = (w for w in app._walk_widgets(root)
                   if isinstance(w, tk.Button) and w.cget("text") == "Four-wheel lab")
        _fitted(button, "Four-wheel lab")
        button.invoke()
        root.update()
        lab = app._dynamics_labs[-1]
        assert lab.window.winfo_viewable() and lab.runs is None and not errors, errors
        return lab

    if garage_close:
        exercise = _joint_reopen if reopen else _joint_save
    elif preview:
        exercise = _preview_reopen if reopen else _preview_save
    else:
        exercise = _protect_reopened if reopen else _protect_stopped
    exercise(root, app, open_lab, records, drafts, errors)


def _garage_receipt(directory, run, script, payload, verify_lap):
    """One fresh-process Garage route, including two independent CLI replays."""
    damaged = payload(run(script, "--garage-damaged"), "SWITCH_DAMAGED=")
    seed, = (line.removeprefix("PROFILE=") for line in run(script, "--save-profile").splitlines()
             if line.startswith("PROFILE="))
    pair = payload(run(script, "--garage-pair"), "SWITCH_PAIR=")
    assert pair["original_sha256"] == seed and len(bytes.fromhex(seed)) == 32
    store = directory / "local/LapSim/car_profiles.json"
    original = store.read_bytes(), store.stat().st_mtime_ns
    assert sha256(original[0]).hexdigest() == pair["profile_sha256"] != seed
    assert json.loads(original[0])["profiles"] == [pair["source"], pair["copy"]]
    stamps = pair.pop("stamps")
    cars = pair["cars"]
    assert len(cars) == len(stamps) == 2 and {car["run_id"] for car in cars} == set(stamps)
    paths = [Path(car["path"]) for car in cars]
    assert all(p.resolve(strict=True) == p and p.is_relative_to(directory) for p in paths)
    before = _edit_snapshot(paths[0].parent)
    assert set(before) == set(paths) and {p.stem: stamp for p, (_, stamp) in before.items()} == stamps

    # Load an exact copy so the mid-prompt external change cannot alter the
    # profiles or records used by either numerical replay.
    duplicate = directory / "garage-reload/LapSim/car_profiles.json"
    duplicate.parent.mkdir(parents=True)
    with duplicate.open("xb") as stream:
        assert stream.write(original[0]) == len(original[0])
    assert duplicate.read_bytes() == original[0] and not duplicate.samefile(store)
    fresh = payload(run(script, "--garage-reload"), "SWITCH_RELOAD=")
    for field in ("source", "copy", "profile_sha256"):
        assert fresh[field] == pair[field]
    for i, car in enumerate(cars):
        report, _ = verify_lap(car, directory / f"switch-{i}.json")
        car["replayed"] = report["replay"]["replayed_sample_count"]
        car["metrics"] = len(report["replay"]["metrics"])
        del car["path"]
    assert _edit_snapshot(paths[0].parent) == before
    assert (store.read_bytes(), store.stat().st_mtime_ns) == original
    assert (directory / "garage-damaged/LapSim/car_profiles.json").read_bytes() == b"[]"
    print("GARAGE_SWITCH=" + json.dumps({
        **damaged, **pair, **fresh, "records_unchanged": True, "store_preserved": True,
    }, separators=(",", ":")))


def _delete_receipt(directory, run, script, payload, verify_lap):
    """The deleted setup's saved lap must still replay in its own process."""
    assert directory.name.startswith("lapsim-delete-") and not list(directory.iterdir())
    first = run(script, "--garage-delete-pair")
    pair = payload(first, "DELETE_PAIR=")
    dependencies = payload(first, "DEPENDENCIES_SAVED=")
    unavailable = payload(first, "UNAVAILABLE_REVIEW=")
    assert unavailable["source_id"] == pair["source"]["profile_id"]
    assert [unavailable["renamed_setup_id"], unavailable["valid_setup_id"]] == [
        row["setup_id"] for row in dependencies["blocked"]
    ]
    folder = directory / "local/LapSim/centerline_setups"
    setups = _edit_snapshot(folder)
    kept, = setups
    raw, stamp = setups[kept]
    assert stamp == dependencies.pop("stamp")
    assert dependencies["source_id"] == pair["source"]["profile_id"]
    assert dependencies["count"] == len({row["setup_id"] for row in dependencies["blocked"]}) == 2
    assert dependencies["retained"]["profile_id"] == pair["survivor"]["profile_id"]
    assert dependencies["retained"]["setup_id"] == kept.stem == sha256(raw).hexdigest()
    store = directory / "local/LapSim/car_profiles.json"
    assert store.resolve(strict=True) == store
    after = store.read_bytes(), store.stat().st_mtime_ns
    assert sha256(after[0]).hexdigest() == pair["profile_sha256"] != pair["original_sha256"]
    assert after[1] == pair.pop("store_stamp")
    assert json.loads(after[0])["profiles"] == [pair["survivor"], pair["copy"]]
    ids = {pair[k]["profile_id"] for k in ("source", "copy", "survivor")}
    assert len(ids | {pair["discarded_id"], pair["clean_id"]}) == 5
    assert pair["discard_profile"]["profile_id"] == pair["discarded_id"]
    assert pair["clean_profile"]["profile_id"] == pair["clean_id"]
    runs = directory / ("local" if os.name == "nt" else "xdg") / "LapSim/runs"
    assert runs.resolve(strict=True) == runs
    before = _edit_snapshot(runs)
    cars = pair["cars"]
    assert {Path(car["path"]) for car in cars} == set(before) and len(cars) == len(before) == 2
    assert {p.stem: stamp for p, (_, stamp) in before.items()} == pair.pop("stamps")
    second = run(script, "--garage-delete-reopen")
    reopened = payload(second, "DELETE_REOPEN=")
    assert payload(second, "DEPENDENCIES_REOPEN=") == dependencies["retained"]
    assert _edit_snapshot(folder) == setups
    assert reopened["reloaded_fields"] == 7 and reopened["profile_sha256"] == pair["profile_sha256"]
    for i, car in enumerate(cars):
        assert Path(car["path"]).stem == car["run_id"]
        report, _ = verify_lap(car, directory / f"delete-{i}.json")
        car["replayed"] = report["replay"]["replayed_sample_count"]
        car["metrics"] = len(report["replay"]["metrics"])
        del car["path"]
    assert _edit_snapshot(runs) == before and (store.read_bytes(), store.stat().st_mtime_ns) == after
    assert _edit_snapshot(folder) == setups
    print("SETUP_UNAVAILABLE=" + json.dumps({
        **unavailable, "restored_setup_id": kept.stem,
        "replays": [{"run_id": car["run_id"], "samples": car["replayed"], "metrics": car["metrics"]}
                    for car in cars],
    }, separators=(",", ":")))
    print("SETUP_DEPENDENCIES=" + json.dumps({
        **dependencies, "restored": True, "setup_unchanged": True, "store_preserved": True,
        "records_unchanged": True,
        "replays": [{"run_id": car["run_id"], "samples": car["replayed"], "metrics": car["metrics"]}
                    for car in cars],
    }, separators=(",", ":")))
    slots = {**payload(first, "SLOTS_START="), **payload(first, "SLOTS_SAVED=")}
    assert slots["temporary_id"] not in ids | {pair["discarded_id"], pair["clean_id"]}
    print("DELETE_SELECTIONS=" + json.dumps({
        **slots, "run_ids": [car["run_id"] for car in cars], "blocked_dispatches": 3,
        "plots_preserved_on_cancel": pair["plots_preserved"], "records_unchanged": True,
    }, separators=(",", ":")))
    stale = payload(first, "STALE_SLOTS=")
    plot = payload(first, "STALE_PLOT=")
    assert stale["B"]["reselected"] == [pair["survivor"]["profile_id"], slots["temporary_id"]]
    assert plot["slots"] == slots["reselected"]
    print("STALE_COMPARE=" + json.dumps({
        **stale, "changed": plot, "run_ids": [car["run_id"] for car in cars],
        "plots_preserved": True, "records_unchanged": True,
    }, separators=(",", ":")))
    print("GARAGE_DELETE=" + json.dumps({
        **pair, **reopened, "records_unchanged": True, "store_preserved": True,
    }, separators=(",", ":")))


def _circle_files(directory, runs, proof):
    """Retain stamps independently of both interpreters and the ordinary 392-cell CLI."""
    setup = directory / "local/LapSim/centerline_setups" / (proof["setup_id"] + ".json")
    course = runs.parent / "courses" / (proof["bundle_sha256"] + ".json")
    assert not (directory / "original-circle.json").exists()
    files = {
        setup: setup.stem, course: proof["copy_sha256"],
        directory / "trusted-circle.json": proof["original_sha256"],
        directory / "prior-copy.json": proof["copy_sha256"],
        directory / "competing.json": proof["changed_sha256"],
        directory / "first-circle-lap.json": proof["original"]["file_sha256"],
    }
    stamps = {}
    for path, digest in files.items():
        pin = _current_stamp(path)
        assert pin and sha256(pin[0]).hexdigest() == digest
        stamps[path] = pin
    assert _edit_snapshot(setup.parent) == {setup: stamps[setup]}
    assert _edit_snapshot(course.parent) == {course: stamps[course]}
    return stamps, json.loads(stamps[setup][0])["setup"]


def _current_receipt(directory, run, script, payload, verify_lap):
    assert directory.name.startswith("lapsim-current-") and not list(directory.iterdir())
    path = directory / "local/LapSim/car_profiles.json"
    runs = directory / ("local" if os.name == "nt" else "xdg") / "LapSim/runs"

    circle = {}

    def launch(role):
        output = run(script, "--garage-current-" + role)
        event = payload(output, "CURRENT=")
        if role in ("second", "reopen"):
            circle.update(payload(output, "CIRCLE_WRITE=" if role == "second" else "CIRCLE_REOPEN="))
        state = _current_stamp(path)
        assert state is not None and state[1] == event["stamp"] and sha256(state[0]).hexdigest() == event["digest"]
        assert json.loads(state[0])["profiles"] == event["profiles"]
        return event

    start = launch("first")
    first, = start["profiles"]
    assert runs.resolve() == runs and not _edit_snapshot(runs)
    saved = launch("second")
    original, second, external = saved["profiles"]
    assert original == first and len({p["profile_id"] for p in saved["profiles"]}) == 3
    assert len({start["digest"], saved["second_sha256"], saved["digest"]}) == 3
    lap = saved["lap"]
    assert runs.resolve(strict=True) == runs and Path(lap["path"]) == runs / (lap["run_id"] + ".json")
    records, store = _edit_snapshot(runs), _current_stamp(path)
    assert set(records) == {Path(lap["path"])}
    stamps, setup = _circle_files(directory, runs, circle)
    assert circle["profile_id"] == second["profile_id"] == setup["profile_id"]
    reopened = launch("reopen")
    assert reopened["reloaded_fields"] == 7 and reopened["profiles"] == saved["profiles"]
    restored = circle["restored"]
    new_path = runs / (restored["run_id"] + ".json")
    after = _edit_snapshot(runs)
    pin = after.pop(new_path)
    assert after == records and sha256(pin[0]).hexdigest() == restored["file_sha256"]
    for field in ("cells", "channels", "telemetry_sha256", "lap_s", "kwh", "start_mps", "end_mps",
                  "final_soc", "peak_mps", "distance_m"):
        assert restored[field] == circle["original"][field], field
    parked = directory / "restored-circle-lap.json"
    assert not parked.exists()
    new_path.rename(parked)
    assert _current_stamp(path) == store and _edit_snapshot(runs) == records
    report, _ = verify_lap(lap, directory / "current-replay.json")
    lap["replayed"], lap["metrics"] = report["replay"]["replayed_sample_count"], len(report["replay"]["metrics"])
    del lap["path"]
    assert _current_stamp(path) == store and _edit_snapshot(runs) == records
    assert _current_stamp(parked) == pin and _circle_files(directory, runs, circle) == (stamps, setup)
    print("PORTABLE_SETUP=" + json.dumps({
        **circle, "inputs": setup["inputs"], "course_sha256": setup["course_sha256"],
        "saved_car_sha256": setup["saved_car_sha256"], "telemetry_identical": True, "files_unchanged": True,
    }, separators=(",", ":")))
    print("GARAGE_CURRENT=" + json.dumps({
        "first": first, "second": second, "external": external, "first_sha256": start["digest"],
        "second_sha256": saved["second_sha256"], "profile_sha256": reopened["digest"],
        "unfinished": start["unfinished"], "messages": {"radius": start["radius"], **saved["messages"]},
        "reloaded_fields": reopened["reloaded_fields"], "lap": lap, "cancelled": True,
        "prior_preserved": True, "unchanged": True, "saved_separately": True, "reopened": True,
    }, separators=(",", ":")))


def _setup_observations(output, payload, raw):
    # Only the two known disposable #240 Before readback files can be logged.
    digest = sha256(raw).hexdigest()
    if digest not in (
        "25312db1f65954a2410785d77d025ae839b5f0d99663ecabc97454508e5f06d6",
        "8f186b4f3005dfc2fd26bc5c531f2dcd620595e6fa6f0b156d9f0c0654eb7a8e",
    ):
        raise AssertionError("Unrecognized synthetic setup " + digest)
    for prefix in ("SETUP_GRID_DEMO=", "SETUP_GRID_PRACTICE="):
        print(prefix + json.dumps(payload(output, prefix), separators=(",", ":")))
    print("SETUP_V1=" + json.dumps({"setup_id": digest, "utf8": raw.decode("utf-8")}, separators=(",", ":")))


def _review_receipt(directory, run, script, payload, verify_lap):
    """Reload from a clean launch, then replay the lap without its former Garage source."""
    assert directory.name.startswith("lapsim-review-") and not list(directory.iterdir())
    output = run(script, "--garage-review-live")
    data = payload(output, "REVIEW_LIVE=")
    recovery = payload(output, "RECOVERY_LIVE=")
    path = directory / "local/LapSim/car_profiles.json"
    store = _current_stamp(path)
    assert store is not None and store[1] == data.pop("stamp")
    assert sha256(store[0]).hexdigest() == data["profile_sha256"]
    profiles = [data[key] for key in ("external", "later", "recovered")]
    assert json.loads(store[0])["profiles"] == profiles
    assert len({p["profile_id"] for p in [data["source"], *profiles]}) == 4
    runs = directory / ("local" if os.name == "nt" else "xdg") / "LapSim/runs"
    lap = data["lap"]
    assert runs.resolve(strict=True) == runs and Path(lap["path"]) == runs / (lap["run_id"] + ".json")
    before = _edit_snapshot(runs)
    assert set(before) == {Path(lap["path"])}
    folder = path.parent / "centerline_setups"
    setups = _edit_snapshot(folder)
    (setup, (raw, stamp)), = setups.items()
    assert setup.name == sha256(raw).hexdigest() + ".json"
    assert setup.stem == recovery["setup_id"] and stamp == recovery.pop("setup_stamp")
    document = json.loads(raw)
    assert data["recovered"]["profile_id"] == recovery["profile_id"]
    output_open = run(script, "--garage-review-reopen")
    assert payload(output_open, "REVIEW_OPEN=") == profiles
    peer = payload(output_open, "PEER_OPEN=")
    assert peer["saved_id"] == setup.stem and peer["prior_run_id"] == lap["run_id"]
    assert peer["prior_sha256"] == lap["file_sha256"]
    peer_id = peer["received"]["setup_id"]
    assert peer_id != setup.stem and peer["received"]["utf8"].encode() == _PEER_SETUPS[peer_id]
    # Only park files added for this observation. The original setup, lap
    # and Garage remain in place with their original byte and stamp checks.
    stamps = peer.pop("stamps")
    assert len(stamps) == 4
    assert all(len(value) == 64 and all(char in "0123456789abcdef" for char in value)
               for value in (peer_id, peer["mixed_id"], peer["lap"]["run_id"]))
    for i, (source, digest) in enumerate((
        (folder / f"{peer_id}.json", peer_id),
        (folder / (peer["mixed_id"] + ".json"), peer["mixed_id"]),
        (runs / (peer["lap"]["run_id"] + ".json"), peer["lap"]["file_sha256"]),
        (directory / "peer-control.json", peer["control"]["file_sha256"]),
    )):
        assert source not in setups and source not in before
        snapshot = _current_stamp(source)
        assert snapshot and snapshot[1] == stamps[i] and sha256(snapshot[0]).hexdigest() == digest
        target = directory / f"inspected-{i}.json"
        assert not target.exists() and not target.is_symlink()
        source.rename(target)
        assert _current_stamp(target) == snapshot
    peer["prior_unchanged"] = True
    peer["clean_exit"] = True
    assert _edit_snapshot(folder) == setups
    assert _current_stamp(path) == store and _edit_snapshot(runs) == before
    report, _ = verify_lap(lap, directory / "review-replay.json")
    lap["replayed"], lap["metrics"] = report["replay"]["replayed_sample_count"], len(report["replay"]["metrics"])
    del lap["path"]
    assert _current_stamp(path) == store and _edit_snapshot(runs) == before
    assert _edit_snapshot(folder) == setups
    _setup_observations(output, payload, raw)
    print("SETUP_PEER=" + json.dumps(peer, separators=(",", ":")))
    proof = payload(output_open, "PROVENANCE=")
    assert proof["control_run_id"] == peer["lap"]["run_id"]
    assert proof["telemetry_sha256"] == peer["lap"]["telemetry_sha256"]
    assert set(proof["cases"]) == {"known", "unknown", "mixed"}
    assert all(case["max_errors"] == peer["replay"]["max_errors"] for case in proof["cases"].values())
    print("PROVENANCE=" + json.dumps({**proof, "clean_exit": True}, separators=(",", ":")))
    print("GARAGE_RECOVERY=" + json.dumps({
        **recovery, "setup_unchanged": True, "setup_previewed": True, "setup_name": document["name"],
        "setup_cells": document["setup"]["cells"], "setup_profile": document["setup"]["profile_id"],
        "run_id": lap["run_id"], "file_sha256": lap["file_sha256"], "fresh_reopen": True,
    }, separators=(",", ":")))
    print("GARAGE_RELOAD=" + json.dumps({
        **data, "reloaded_fields": 7, "unchanged": True, "reopened": True,
    }, separators=(",", ":")))


def _setup_receipt(directory, run, script, payload, verify_lap):
    """Prove a second save even if deterministic record identities coincide."""
    assert directory.name.startswith("lapsim-setup-") and not list(directory.iterdir())
    output = run(script, "--setup-save")
    first = payload(output, "SETUP_SESSION=")
    requests = payload(output, "REQUEST_CHECKS=")
    cells = payload(output, "CELL_CHECKS=")
    garage = directory / "local/LapSim/car_profiles.json"
    setups = garage.parent / "centerline_setups"
    runs = directory / ("local" if os.name == "nt" else "xdg") / "LapSim/runs"
    assert all(p.resolve(strict=True) == p for p in (garage, setups, runs))
    profiles, documents = _current_stamp(garage), _edit_snapshot(setups)
    assert profiles and json.loads(profiles[0])["profiles"] == [first["profile"]]
    assert sha256(profiles[0]).hexdigest() == first["profile_sha256"]
    setup, = documents
    assert setup.stem == first["setup_id"] == sha256(documents[setup][0]).hexdigest()
    saved = _edit_snapshot(runs)
    path, = saved
    reference = first["first"]
    assert path.stem == reference["run_id"] and sha256(saved[path][0]).hexdigest() == reference["file_sha256"]
    original = directory / "first-lap.json"
    assert not original.exists()
    path.rename(original)
    assert not _edit_snapshot(runs)
    output = run(script, "--setup-restore")
    second = payload(output, "SETUP_SESSION=")
    rejected = payload(output, "SETUP_VETO=")
    assert rejected["control_id"] == second["control_id"] and rejected["setup_id"] == first["setup_id"]
    for key in ("profile", "inputs", "setup_id", "setup_sha256", "profile_sha256"):
        assert first[key] == second[key]
    restored = second["restored"]
    for key in ("cells", "channels", "lap_s", "kwh", "final_soc", "start_mps", "end_mps", "distance_m",
                "peak_mps", "telemetry_sha256"):
        assert restored[key] == reference[key], key
    records = _edit_snapshot(runs)
    target = runs / (restored["run_id"] + ".json")
    assert set(records) == {target, runs / (second["control_id"] + ".json")} and len(records) == 2
    assert not original.samefile(target)
    report, _ = verify_lap({**restored, "path": str(target)}, directory / "setup-replay.json")
    assert _edit_snapshot(runs) == records and (original.read_bytes(), original.stat().st_mtime_ns) == saved[path]
    assert _edit_snapshot(setups) == documents and _current_stamp(garage) == profiles
    assert requests["setup_id"] == setup.stem and requests["previews"]["75"] == first["save_preview"]
    assert requests["first_run_id"] == reference["run_id"] and requests["first_sha256"] == reference["file_sha256"]
    assert requests["telemetry_sha256"] == restored["telemetry_sha256"]
    assert requests["comparison"] == ["prius_2026_le", first["profile"]["profile_id"]]
    print("DRIVER_REQUEST=" + json.dumps({
        **requests, "restored_run_id": restored["run_id"], "replayed": report["replay"]["replayed_sample_count"],
        "metrics": len(report["replay"]["metrics"]),
    }, separators=(",", ":")))
    for key in ("setup_id", "first_run_id", "first_sha256", "comparison"):
        assert cells[key] == requests[key]
    assert cells["previews"]["0.25"] == first["save_preview"]
    print("CELL_SIZE=" + json.dumps({
        **cells, "restored_run_id": restored["run_id"], "telemetry_sha256": restored["telemetry_sha256"],
        "replayed": report["replay"]["replayed_sample_count"], "metrics": len(report["replay"]["metrics"]),
    }, separators=(",", ":")))
    print("SETUP_CLOSE_REVIEW=" + json.dumps({
        **rejected, "fresh_restore_replayed": report["replay"]["replayed_sample_count"],
        "metrics": len(report["replay"]["metrics"]),
    }, separators=(",", ":")))
    print("CENTERLINE_SETUP=" + json.dumps({
        **first, **second, "replayed": report["replay"]["replayed_sample_count"],
        "metrics": len(report["replay"]["metrics"]), "telemetry_identical": True, "files_unchanged": True,
    }, separators=(",", ":")))


def _run(directory: Path, *, create_comparison: bool = False, protect_edits: bool = False,
         garage_switch: bool = False, garage_close: bool = False, garage_delete: bool = False,
         garage_current: bool = False, garage_review: bool = False, centerline_setup: bool = False) -> None:
    # Windows may supply an 8.3 alias for the temp parent. Give both the
    # storage settings and the child cwd the same physical path.
    directory = directory.resolve(strict=True)
    env = dict(
        os.environ, HOME=str(directory), USERPROFILE=str(directory),
        XDG_DATA_HOME=str(directory / "xdg"), LOCALAPPDATA=str(directory / "local"),
        MPLCONFIGDIR=str(directory / "mpl"),
    )
    flags = ["-I"] if sys.flags.isolated else []
    if not sys.flags.isolated:
        import lapsim
        env["PYTHONPATH"] = str(Path(lapsim.__file__).resolve().parents[1])
    print("Desktop interpreter", sys.version.split()[0], flush=True)
    verify_job, after_launch = (
        _windows_supervisor() if os.name == "nt" and __name__ == "__main__" else (None, None)
    )
    assert not (create_comparison and protect_edits)
    assert not (garage_switch and (create_comparison or protect_edits))
    assert not (garage_close and (create_comparison or protect_edits or garage_switch))
    assert not (garage_delete and (create_comparison or protect_edits or garage_switch or garage_close))
    short = create_comparison or protect_edits or garage_switch or garage_close or garage_delete
    assert not (garage_current and short)
    assert not (garage_review and (short or garage_current))
    assert not (centerline_setup and (short or garage_current or garage_review))
    deadline = time.monotonic() + (60 if short or garage_current or garage_review or centerline_setup else 160)
    preview_phase = False

    def run(*args):
        role = "replay-retained-lap" if args[0] == "-m" else args[1].removeprefix("--")
        if protect_edits:
            if preview_phase:
                assert role in {"preview-save", "preview-reopen"}
            else:
                assert role in {"edits-child", "edits-reopen"}
        elif create_comparison:
            assert role in {"create-child", "create-reopen"}
        elif garage_switch:
            assert role in {"garage-damaged", "save-profile", "garage-pair", "garage-reload", "replay-retained-lap"}
        elif garage_close:
            assert role in {"garage-close-save", "garage-close-reopen", "garage-close-run", "replay-retained-lap"}
        elif garage_delete:
            assert role in {"garage-delete-pair", "garage-delete-reopen", "replay-retained-lap"}
        elif garage_current:
            assert role in {"garage-current-first", "garage-current-second", "garage-current-reopen",
                            "replay-retained-lap"}
        elif garage_review:
            assert role in {"garage-review-live", "garage-review-reopen", "replay-retained-lap"}
        elif centerline_setup:
            assert role in {"setup-save", "setup-restore", "replay-retained-lap"}
        else:
            assert role in {"stop", "child", "read-pairs", "damaged", "save-profile",
                            "compare-profile", "replay-retained-lap", "paired", "draft-reopen"}
        started = time.monotonic()
        if verify_job:
            # The Windows timeout terminates the supervisor with its child.
            # Retain the launch boundary even if no exit observation follows.
            print("WINDOWS_STAGE=" + json.dumps(dict(
                role=role, remaining_ms=round(1000 * (deadline - started), 3),
            )), flush=True)
        live = None
        child_env = env
        if garage_switch and role in {"garage-damaged", "garage-reload"}:
            child_env = {**env, "LOCALAPPDATA": str(directory / role), "XDG_DATA_HOME": str(directory / role)}
        with subprocess.Popen(
            [sys.executable, *flags, "-B", "-X", "utf8", *args],
            cwd=directory, env=child_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            encoding="utf-8", start_new_session=os.name == "posix",
        ) as child:
            try:
                if after_launch and role == "damaged":
                    try:
                        live = after_launch(child, started)
                    except Exception:
                        # An observer fault must not skip the bounded pipe drain.
                        live = {"state": "indeterminate", "error": "launch-observer"}
                out, err = child.communicate(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                if verify_job:
                    verify_job(timed_out=True)
                elif os.name == "posix":
                    try:
                        os.killpg(child.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                else:
                    child.kill()
                raise
        if verify_job:
            verify_job(role=role, started=started, deadline=deadline, child_exit=child.returncode,
                       live=live, returned_id=child.pid)
        if child.returncode == 1 and "--replay-retained-lap" in args:
            failure = json.loads(Path(args[-1]).read_bytes())
            print("Replay refusal", failure.get("failure"), failure.get("error_type"), flush=True)
        assert child.returncode == 0, (child.returncode, out, err)
        if os.name == "posix":
            try:
                os.killpg(child.pid, 0)
            except ProcessLookupError:
                pass
            else:
                raise AssertionError("Desktop process group still active")
        if role in _PHASE_ORDER:
            _publish_phases(role, out, started)
        return out

    def payload(output, prefix):
        row, = [line for line in output.splitlines() if line.startswith(prefix)]
        return json.loads(row.removeprefix(prefix))

    script = str(Path(__file__).resolve())
    if protect_edits:
        stopped = payload(run(script, "--edits-child"), "EDITS_STOPPED=")
        output = run(script, "--edits-reopen")
        resumed = payload(output, "EDITS_REOPENED=")
        replay = payload(output, "CREATE_REOPEN=")
        assert stopped.pop("stamps") == resumed.pop("stamps")
        assert stopped.pop("first_draft") == resumed["drafts"][0]
        assert stopped["prior"] == replay["prior"] and resumed["saved"] == replay["saved"]
        assert replay["files_unchanged"]
        print("LAB_EDITS=" + json.dumps({**stopped, **resumed, "replayed": True}, separators=(",", ":")))
        # Repeating the identical 300 kg comparison writes its same content
        # ID. Keep the original two-draft evidence in a separate store.
        preview_phase = True
        env = {**env, "XDG_DATA_HOME": str(directory / "preview-xdg"),
               "LOCALAPPDATA": str(directory / "preview-local")}
        explicit = payload(run(script, "--preview-save"), "PREVIEW_SAVED=")
        checked = payload(run(script, "--preview-reopen"), "PREVIEW_REOPENED=")
        assert explicit.pop("stamps") == checked.pop("stamps")
        assert explicit["prior"] == checked["prior"] == stopped["prior"]
        assert explicit["drafts"] == checked["drafts"]
        print("DRAFT_PREVIEW=" + json.dumps({**explicit, **checked}, separators=(",", ":")))
        return
    if create_comparison:
        creation = payload(run(script, "--create-child"), "CREATE_SAVED=")
        reopened = payload(run(script, "--create-reopen"), "CREATE_REOPEN=")
        assert creation.pop("stamps") == reopened.pop("stamps")
        assert reopened["files_unchanged"] and all(creation[k] == reopened[k] for k in ("prior", "saved"))
        print("LAB_CREATE=" + json.dumps({**creation, "reopen": reopened}, separators=(",", ":")))
        return

    def verify_lap(receipt, report_path):
        path = Path(receipt["path"])
        assert path.resolve().is_relative_to(directory)
        before = path.read_bytes(), path.stat().st_mtime_ns
        entry = path.lstat()
        with path.open("rb") as stream:
            handle = os.fstat(stream.fileno())
        fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns", "st_birthtime_ns")
        differences = [
            field for field in fields if getattr(entry, field, None) != getattr(handle, field, None)
        ]
        print("Path/handle differences", differences, flush=True)
        run("-m", "lapsim.desktop", "--replay-retained-lap", str(path),
            receipt["run_id"], receipt["file_sha256"], str(report_path))
        report = json.loads(report_path.read_bytes())
        assert report["status"] == "passed" and report["record_unchanged"] is True
        assert report["file_sha256"] == receipt["file_sha256"] == sha256(before[0]).hexdigest()
        assert report["run_id"] == receipt["run_id"]
        assert report["record_bytes"] == receipt["byte_count"] == len(before[0])
        replay = report["replay"]
        assert replay["model_agreement"] is True and replay["replay_completed"] is True
        if centerline_setup:
            assert replay["recorded_sample_count"] == replay["replayed_sample_count"] == _SETUP_CELLS
        else:
            assert replay["recorded_sample_count"] == replay["replayed_sample_count"] == 392
        assert not replay["mismatch_reasons"] and len(replay["metrics"]) == 17
        for metric in replay["metrics"]:
            assert metric["passed"] is True
            assert 0 <= metric["maximum_absolute_error"] <= metric["tolerance"]
        assert (path.read_bytes(), path.stat().st_mtime_ns) == before
        return report, differences

    if garage_close:
        first = run(script, "--garage-close-save")
        second = run(script, "--garage-close-reopen")
        joint = payload(first, "JOINT_SAVED=")
        reopened = payload(second, "JOINT_REOPENED=")
        setup = joint.pop("setup_exit")
        assert setup == reopened.pop("setup_exit")
        stamp = setup.pop("stamp")
        assert joint.pop("stamps") == reopened.pop("stamps")
        for key in ("profile_sha256", "draft", "seed", "profile"):
            assert joint[key] == reopened[key]
        assert joint["profile"]["inputs"] == reopened["restored_inputs"]
        assert joint["draft"]["fields_sha256"] == reopened["restored_fields_sha256"]
        print("SETUP_CLOSE=" + json.dumps({
            **setup, **payload(first, "SETUP_DECISIONS="), **payload(second, "SETUP_REOPEN="),
        }, separators=(",", ":")))
        print("GARAGE_CLOSE=" + json.dumps({**joint, **reopened}, separators=(",", ":")))

        local = directory / "local/LapSim"
        data = directory / ("local" if os.name == "nt" else "xdg") / "LapSim"
        runs = data / "runs"

        def inputs_on_disk():
            return (_current_stamp(local / "car_profiles.json"), _edit_snapshot(local / "centerline_setups"),
                    _edit_snapshot(data / "dynamics_drafts"), _edit_snapshot(data / "dynamics_runs"))

        originals = inputs_on_disk()
        profiles, setups, drafts, records = originals
        saved, = setups.values()
        draft, = drafts.values()
        assert saved[1] == stamp and sha256(saved[0]).hexdigest() == setup["setup_id"]
        assert profiles and sha256(profiles[0]).hexdigest() == joint["profile_sha256"]
        assert sha256(draft[0]).hexdigest() == joint["draft"]["sha256"]
        assert not records and not _edit_snapshot(runs)
        output = run(script, "--garage-close-run")
        lap = payload(output, "JOINT_LAP=")
        assert lap["setup_id"] == setup["setup_id"] and lap["source_id"] == setup["source_id"]
        before = _edit_snapshot(runs)
        path, = before
        assert path.name == lap["run_id"] + ".json" and path.resolve(strict=True) == path
        assert inputs_on_disk() == originals
        finished = payload(output, "_FINISHED_SAVE=")
        sidecar = directory / "finished.receipt.json"
        exported = _current_stamp(sidecar)
        assert exported is not None and exported[1] == finished.pop("mtime_ns")
        assert len(exported[0]) == finished["receipt_bytes"]
        assert sha256(exported[0]).hexdigest() == finished["receipt_sha256"]
        # Bind every byte to the sole known run before using the exported
        # pin for fresh-process replay. No path discovery from the receipt.
        identity = {key: lap[key] for key in ("run_id", "file_sha256", "byte_count")}
        expected = {"path": str(path), **identity}
        assert exported[0] == (json.dumps(expected, allow_nan=False, indent=2) + "\n").encode("utf-8")
        pin = json.loads(exported[0])
        assert pin == expected
        report, _ = verify_lap(pin, directory / "post-stop-replay.json")
        assert inputs_on_disk() == originals and _edit_snapshot(runs) == before
        replay = report["replay"]
        maximum = {m["name"]: m["maximum_absolute_error"] for m in replay["metrics"]}
        assert len(maximum) == 17
        _report_recovery(payload(output, "REPLAY_RECOVERY="), lap, replay["metrics"])
        assert _current_stamp(sidecar) == exported
        print("FINISH_RECEIPT=" + json.dumps({
            **finished, **identity, "unchanged": True,
            "replayed": replay["replayed_sample_count"], "metrics": len(maximum),
        }, separators=(",", ":")))
        print("SETUP_CLOSE_LAP=" + json.dumps({
            **lap, "replayed": replay["replayed_sample_count"], "metrics": len(maximum),
            "max_errors": maximum, "source_runtime_match": report["source_runtime_match"], "files_unchanged": True,
        }, separators=(",", ":")))
        return
    if garage_switch:
        _garage_receipt(directory, run, script, payload, verify_lap)
        return
    if garage_delete:
        _delete_receipt(directory, run, script, payload, verify_lap)
        return
    if garage_current:
        _current_receipt(directory, run, script, payload, verify_lap)
        return
    if garage_review:
        _review_receipt(directory, run, script, payload, verify_lap)
        return
    if centerline_setup:
        _setup_receipt(directory, run, script, payload, verify_lap)
        return
    stopped = payload(run(script, "--stop"), "STOP=")
    output = run(script, "--child")
    assert "PASS desktop switch:" in output
    saved = payload(output, "LAB_SAVES=")
    verified = payload(run(script, "--read-pairs"), "PAIR_REPLAY=")
    assert saved == verified and set(verified) == {"300", "310", "320"}
    print("FULL_COMPARE=" + json.dumps({
        "replayed": verified, "states_per_car": 21, "navigation_states_per_car": 801, "trajectories": 6,
        "changed_inputs_marked": True, "chrono_provider": False,
        "closed_with_pending_result": True, "reader_exit": 0,
    }))
    receipt = payload(output, "RECEIPT=")
    report, differences = verify_lap(receipt, directory / "replay.json")
    path = Path(receipt["path"])
    assert list(path.parent.iterdir()) == [path]
    steps = payload(output, "LAP_STEPS=")
    reference = directory / "ordinary-lap" / path.name
    assert not path.samefile(reference) and path.read_bytes() == reference.read_bytes()
    assert steps["run_id"] == report["run_id"]
    assert steps["ordinary_sha256"] == steps["file_sha256"] == report["file_sha256"]
    # The normal and stepped runs are byte-identical. Cross-check the actual
    # moved-lap status against the independent CLI replay of those same bytes.
    moved = payload(output, "MOVED_LAP=")
    if __name__ == "__main__":
        assert moved["original_directory_nbsp"] is True
    assert all(moved[key] == receipt[key] for key in ("run_id", "file_sha256", "byte_count"))
    replay = report["replay"]
    warnings = replay["provenance_warnings"]
    assert report["source_runtime_match"] is (not warnings)
    # This lap is recorded and replayed from the same checkout. A local
    # developer tree may be dirty or have no Git identity at all.
    provenance = "source and runtime match"
    if warnings:
        flagged = {
            "The saved worktree has uncommitted changes.": "saved worktree",
            "The current worktree has uncommitted changes.": "current worktree",
        }
        missing = {
            "Source commit is unavailable for the saved run or current checkout.": "commit",
            "The saved worktree state is unavailable.": "saved worktree",
            "The current worktree state is unavailable.": "current worktree",
        }
        assert set(warnings) <= flagged.keys() | missing.keys()
        provenance = " · ".join(
            group + " — " + ", ".join(field for message, field in names.items() if message in warnings)
            for group, names in (("Uncommitted", flagged), ("Unknown", missing))
            if names.keys() & set(warnings)
        )
    assert moved["statuses"]["valid"] == (
        f"Replay passed · 392 samples · 17 metrics · {provenance} · {receipt['run_id'][:12]}"
    )
    maxima = {m["name"]: m["maximum_absolute_error"] for m in replay["metrics"]}
    assert len(maxima) == 17
    local = payload(output, "LOCAL_RECEIPT=")
    assert all(local[key] == receipt[key] for key in ("run_id", "file_sha256", "byte_count"))
    assert local["before_sha256"] == moved["receipt_sha256"] != local["after_sha256"]
    assert local["statuses"]["retry"] == moved["statuses"]["valid"]
    assert local["max_errors"] == maxima and local["samples_per_replay"] == replay["replayed_sample_count"]
    print("LOCAL_RECEIPT=" + json.dumps({
        **local, "cli_matched": True, "source_runtime_match": report["source_runtime_match"],
    }, separators=(",", ":")))
    print("MOVED_LAP=" + json.dumps({
        **moved, "cli_replayed": replay["replayed_sample_count"], "cli_max_errors": maxima,
        "source_runtime_match": report["source_runtime_match"], "provenance_warnings": warnings,
    }, separators=(",", ":")))
    locator = payload(output, "LAP_LOCATOR=")
    assert locator["run_id"] == report["run_id"] and locator["file_sha256"] == report["file_sha256"]
    evidence = payload(output, "LAP_LAYOUT=")
    assert evidence["run_id"] == report["run_id"]
    print("LAP_LAYOUT=" + json.dumps(evidence, separators=(",", ":")))
    print("LAP_LOCATOR=" + json.dumps(locator, separators=(",", ":")))
    print("LAP_STEPS=" + json.dumps(dict(
        steps, replay_samples=report["replay"]["replayed_sample_count"],
        passing_metrics=len(report["replay"]["metrics"]),
    ), separators=(",", ":")))
    print("STOP_RESTART=" + json.dumps(dict(
        stopped, path_handle_differences=differences, replay_samples=392, passing_metrics=17, file_sha256=receipt["file_sha256"],
        record_bytes=report["record_bytes"], source_runtime_match=report["source_runtime_match"],
        child_exits=[0, 0, 0],
        drained="job" if verify_job else "process groups" if os.name == "posix" else None,
    )))
    # Extra real launches only in the isolated installed kit on a disposable
    # hosted Windows runner. Leave a minute of the same budget for later runs.
    outside = Path.cwd().resolve()
    kit = outside / "recipient/LapSim"
    repeat_damaged = (
        verify_job is not None and sys.platform == "win32" and sys.flags.isolated
        and os.environ.get("GITHUB_ACTIONS") == "true"
        and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
        and os.environ.get("RUNNER_OS") == "Windows"
        and os.environ.get("GITHUB_JOB") == "installed"
        and os.environ.get("GITHUB_RUN_ID", "").isdigit()
        and os.environ.get("GITHUB_REPOSITORY", "").casefold() == "lucaskazaki/lapsim"
        and outside.name.startswith("lapsim package λ ") and directory.parent == outside
        and Path(sys.prefix).resolve() == kit / ".venv"
        and Path(script) == kit / "tests/test_desktop_switch_flow.py"
    )
    if repeat_damaged:
        store = directory / "local/LapSim"
        assert path.parent == store / "runs"
        lab = store / "dynamics_runs"
        prior = {path: receipt["file_sha256"]}
        for run_id, digest in saved.values():
            prior[lab / (run_id + ".json")] = digest
        assert len(prior) == 4

        def unchanged():
            # Each child exclusively creates, checks and removes its own
            # damaged profile. No acceptance data may change between launches.
            assert not os.path.lexists(store / "car_profiles.json")
            assert set(path.parent.iterdir()) == {path} and set(lab.iterdir()) == set(prior) - {path}
            stamps = []
            for name, digest in prior.items():
                assert name.resolve(strict=True) == name and name.is_file()
                assert sha256(name.read_bytes()).hexdigest() == digest
                stamps.append(name.stat().st_mtime_ns)
            return stamps

        baseline = unchanged()
        count = 0
        while count < 3 and (count == 0 or deadline - time.monotonic() >= 60):
            run(script, "--damaged")
            assert unchanged() == baseline
            count += 1
        print("WINDOWS_DAMAGED=" + json.dumps(dict(
            runs=count, inputs_unchanged=True, budget_limited=count < 3,
        )), flush=True)
    else:
        run(script, "--damaged")
    profile, = [s.split("=")[1] for s in run(script, "--save-profile").splitlines() if s.startswith("PROFILE=")]
    comparison = payload(run(script, "--compare-profile"), "COMPARISON=")
    assert comparison.pop("profile") == profile and len(bytes.fromhex(profile)) == 32
    for index, car in enumerate(comparison["cars"]):
        replay, _ = verify_lap(car, directory / f"comparison-{index}.json")
        car["replayed"] = replay["replay"]["replayed_sample_count"]
        car["metrics"] = len(replay["replay"]["metrics"])
        del car["path"]
    print("GARAGE=" + json.dumps(dict(comparison, damaged_preserved=True, profile_sha256=profile)))
    ids = [car["run_id"] for car in comparison["cars"]]
    reopened = run(script, "--paired", *ids, receipt["run_id"], *saved["310"])
    history = payload(reopened, "LAB_HISTORY=")
    for mass, item in zip(("320", "300"), history["records"], strict=True):
        assert [item["run_id"], item["sha256"]] == saved[mass]
    navigation = history["navigation"]
    assert [navigation["run_id"], navigation["sha256"]] == saved["310"]
    print("LAB_HISTORY=" + json.dumps(history))
    cancel = payload(reopened, "LAB_CANCEL=")
    assert [cancel["run_id"], cancel["sha256"]] == saved["310"] and cancel["prior_id"] == saved["300"][0]
    assert cancel["normal_workers"] == history["drained"] == 11
    assert cancel["cancelled_workers"] == 2 and cancel["distinct_workers"] == 13
    for side, attempt in zip(("A", "B"), cancel["attempts"], strict=True):
        assert attempt["side"] == side and attempt["acknowledged"] and attempt["worker_exited"]
        assert 0 < attempt["observed"] <= attempt["before_click"] <= attempt["stopped"] < attempt["total"] == 800
        assert attempt["synchronized"] and attempt["observed"] == attempt["before_click"] == 200
        assert attempt["stopped"] == attempt["checkpoint_entry"] == 201
    print("LAB_CANCEL=" + json.dumps(cancel, separators=(",", ":")))
    lab_layout = payload(output, "LAB_LAYOUT_PAIR=")
    history_layout = payload(reopened, "LAB_LAYOUT_HISTORY=")
    assert lab_layout["run_id"] == history_layout["run_id"] == saved["320"][0]
    assert history_layout["second"]["run_id"] == saved["300"][0]
    assert history_layout["navigation"]["run_id"] == navigation["run_id"]
    print("LAB_LAYOUT=" + json.dumps({"comparison": lab_layout, "history": history_layout},
                                     separators=(",", ":")))
    paired = payload(reopened, "PAIRED=")
    assert paired["run_ids"] == ids and paired["workers_drained"] == 4
    print("PAIRED=" + json.dumps(paired))
    draft = payload(reopened, "DRAFT_SAVES=")
    assert [draft["source_id"], draft["source_sha256"]] == saved["320"]
    match, edit = draft["records"]
    assert match["inputs_sha256"] == draft["source_inputs_sha256"] != edit["inputs_sha256"]
    assert match["runs_sha256"] == draft["source_runs_sha256"] != edit["runs_sha256"]
    reopened_drafts = run(script, "--draft-reopen", *saved["320"], match["run_id"], match["sha256"],
                          edit["run_id"], edit["sha256"])
    draft["reopen"] = payload(reopened_drafts, "DRAFT_REOPEN=")
    for given, result in zip(draft["records"], draft["reopen"]["verified"], strict=True):
        assert given["run_id"] == result["run_id"] and given["sha256"] == result["sha256"]
        assert result["source_id"] == draft["source_id"]
    print("LAB_DRAFT=" + json.dumps(draft, separators=(",", ":")))
    print(next(line for line in output.splitlines() if line.startswith("PASS desktop switch:")))


def test_desktop_switch_validate_retry_save_close(tmp_path: Path) -> None:
    if sys.platform.startswith("linux") and not os.environ.get("DISPLAY"):
        import pytest
        pytest.skip("A Tk display is required (use xvfb-run on Linux)")
    if os.name == "nt":
        # Only the dedicated supervisor may join its own disposable Job.
        import lapsim
        env = dict(os.environ, PYTHONPATH=str(Path(lapsim.__file__).resolve().parents[1]))
        subprocess.run([sys.executable, "-B", str(Path(__file__).resolve())],
                       cwd=tmp_path, env=env, check=True, timeout=175)
    else:
        _run(tmp_path)


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("This regression requires assertions enabled")
    _phase("origin")
    if sys.argv[1:] in (["--child"], ["--stop"]):
        import tkinter as tk
        _phase("tk_import")
        desktop = tk.Tk()
        try:
            _exercise(desktop, stop_first=sys.argv[1] == "--stop")
        except BaseException:
            try:
                desktop.destroy()
            except tk.TclError:
                pass
            raise
    elif sys.argv[1:] in (["--damaged"], ["--save-profile"], ["--compare-profile"],
                          ["--garage-damaged"], ["--garage-pair"], ["--garage-reload"]):
        import tkinter as tk
        _garage(tk.Tk(), sys.argv[1])
    elif sys.argv[1:] == ["--garage-switch"]:
        with TemporaryDirectory(dir=Path.cwd()) as temp:
            _run(Path(temp), garage_switch=True)
    elif sys.argv[1:] == ["--garage-close"]:
        with TemporaryDirectory(prefix="lapsim-close-", dir=Path.cwd()) as temp:
            _run(Path(temp), garage_close=True)
    elif sys.argv[1:] == ["--garage-close-run"]:
        _check_garage_environment(Path.cwd().resolve(strict=True))
        import tkinter as tk
        _garage(tk.Tk(), sys.argv[1])
    elif sys.argv[1:] in (["--garage-delete-pair"], ["--garage-delete-reopen"]):
        _delete_home()
        import tkinter as tk
        _garage(tk.Tk(), sys.argv[1])
    elif sys.argv[1:] == ["--garage-delete"]:
        with TemporaryDirectory(prefix="lapsim-delete-", dir=Path.cwd()) as temp:
            _run(Path(temp), garage_delete=True)
    elif sys.argv[1:] in (["--garage-current-first"], ["--garage-current-second"], ["--garage-current-reopen"]):
        _current_home()
        import tkinter as tk
        _garage(tk.Tk(), sys.argv[1])
    elif sys.argv[1:] == ["--garage-current"]:
        with TemporaryDirectory(prefix="lapsim-current-", dir=Path.cwd()) as temp:
            _run(Path(temp), garage_current=True)
    elif sys.argv[1:] in (["--garage-review-live"], ["--garage-review-reopen"]):
        _review_home()
        import tkinter as tk
        _garage(tk.Tk(), sys.argv[1])
        if sys.argv[1] == "--garage-review-live":
            _setup_grid_observations()
    elif sys.argv[1:] == ["--garage-review"]:
        with TemporaryDirectory(prefix="lapsim-review-", dir=Path.cwd()) as temp:
            _run(Path(temp), garage_review=True)
    elif sys.argv[1:] in (["--setup-save"], ["--setup-restore"]):
        _setup_home()
        import tkinter as tk
        _garage(tk.Tk(), sys.argv[1])
    elif sys.argv[1:] == ["--centerline-setup"]:
        with TemporaryDirectory(prefix="lapsim-setup-", dir=Path.cwd()) as temp:
            _run(Path(temp), centerline_setup=True)
    elif sys.argv[1:] == ["--read-pairs"]:
        _read_pairs()
    elif len(sys.argv) == 7 and sys.argv[1] == "--paired":
        import tkinter as tk
        _phase("tk_import")
        _reopen_comparison(tk.Tk(), *sys.argv[2:])
    elif len(sys.argv) == 8 and sys.argv[1] == "--draft-reopen":
        import tkinter as tk
        _phase("tk_import")
        _draft_reopen(tk.Tk(), *sys.argv[2:])
    elif sys.argv[1:] == ["--create-child"]:
        import tkinter as tk
        desktop = tk.Tk()
        try:
            _create_comparison(desktop)
        except BaseException:
            try:
                desktop.destroy()
            except tk.TclError:
                pass
            raise
    elif sys.argv[1:] == ["--create-reopen"]:
        _reopen_creation()
    elif sys.argv[1:] == ["--create-comparison"]:
        with TemporaryDirectory(dir=Path.cwd()) as temp:
            _run(Path(temp), create_comparison=True)
    elif sys.argv[1:] in (["--edits-child"], ["--edits-reopen"], ["--preview-save"], ["--preview-reopen"],
                          ["--garage-close-save"], ["--garage-close-reopen"]):
        import tkinter as tk
        desktop = tk.Tk()
        try:
            _protect_edits(desktop, reopen=sys.argv[1].endswith("-reopen"), preview=sys.argv[1].startswith("--preview-"),
                           garage_close=sys.argv[1].startswith("--garage-close-"))
        except BaseException:
            try:
                desktop.destroy()
            except tk.TclError:
                pass
            raise
    elif sys.argv[1:] == ["--protect-edits"]:
        with TemporaryDirectory(dir=Path.cwd()) as temp:
            _run(Path(temp), protect_edits=True)
    elif len(sys.argv) == 1:
        # Exercise a real nonbreaking space in the published run directory.
        with TemporaryDirectory(prefix="t\u00a0p", dir=Path.cwd()) as temp:
            _run(Path(temp))
    else:
        raise SystemExit("Run this file without arguments")

    if _TIMED_CHILD:
        _phase("cleanup")
        if sys.argv[1] == "--child":
            print("_LONG_CLOCKS=" + json.dumps(_LONG_CLOCKS, separators=(",", ":")))
        print("_DESKTOP_CLOCKS=" + json.dumps(_CLOCKS, separators=(",", ":")), flush=True)
