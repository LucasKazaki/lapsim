"""Native desktop acceptance for the synthetic four-wheel comparison."""

from contextlib import suppress
from math import degrees
import os
import sys
import time
import tkinter as tk
from tkinter import messagebox

import pytest

from lapsim.experiments.dynamics_record import DynamicsComparisonRecord


def _descendants(parent):
    for child in parent.winfo_children():
        yield child
        yield from _descendants(child)


def _widget(parent, kind, option, value):
    matches = [
        child for child in _descendants(parent)
        if isinstance(child, kind) and str(child.cget(option)) == value
    ]
    assert len(matches) == 1, (kind.__name__, option, value, matches)
    return matches[0]


def _window_close(window):
    command = window.protocol("WM_DELETE_WINDOW")
    assert command
    window.tk.call(command)


def test_desktop_four_wheel_compare_saves_and_displays_pair(tmp_path, monkeypatch):
    if sys.platform.startswith("linux") and not os.environ.get("DISPLAY"):
        pytest.skip("A Tk display is required (use xvfb-run on Linux)")
    from lapsim.ui.app import LapSimDesktop

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    # Report unexpected error dialogs without blocking the native test.
    errors = []
    monkeypatch.setattr(
        messagebox, "showerror", lambda title, detail, **_: errors.append((title, detail))
    )

    root = tk.Tk()

    def record_callback_error(kind, error, _traceback):
        errors.append((kind.__name__, str(error)))

    root.report_callback_exception = record_callback_error
    try:
        desktop = LapSimDesktop(root)
        root.update()
        _widget(root, tk.Button, "text", "Four-wheel lab").invoke()
        root.update()
        assert not errors, errors
        (lab,) = desktop._dynamics_labs
        assert lab.window.winfo_viewable()
        assert lab.runs is None

        duration = _widget(
            lab.window, tk.Entry, "textvariable", str(lab.maneuver_vars["duration_s"])
        )
        duration.delete(0, tk.END)
        duration.insert(0, "0.2")
        lab.run_button.invoke()
        assert not errors, errors
        job = lab._comparison
        assert job is not None and job.worker is not None
        assert lab.run_button.cget("state") == tk.DISABLED

        deadline = time.monotonic() + 15
        while lab._comparison is not None and time.monotonic() < deadline:
            root.update()
            assert not errors, errors
            time.sleep(0.01)
        assert lab._comparison is None, lab.status.get()
        assert not job.worker.is_alive()
        assert lab.settings is job.settings and lab.runs is not None
        assert lab.run_button.cget("state") == tk.NORMAL

        a, b = lab.runs
        assert a.times_s == b.times_s == tuple(i * 0.01 for i in range(21))
        assert a.states[0] == b.states[0]
        assert 0 < a.states[-1].x_m and 0 < b.states[-1].x_m
        assert a.states[-1].yaw_rate_rad_s < b.states[-1].yaw_rate_rad_s

        (saved,) = (tmp_path / "LapSim" / "dynamics_runs").glob("*.json")
        record = DynamicsComparisonRecord.load(saved)
        assert saved.stem == record.run_id
        assert lab.status.get().endswith(f"saved {record.run_id[:12]}")
        data = record.to_dict()
        assert data["simulation_mode"] == "time_domain_four_wheel"
        assert data["validity"]["both_runs_within_declared_road_domain"]
        inputs = data["inputs"]
        assert inputs["equal_total_required"] and inputs["output_step_s"] == 0.01

        assert lab.canvas is not None and lab.canvas.get_tk_widget().winfo_viewable()
        paths = {line.get_label(): line for line in lab.ax_path.lines}
        yaws = {line.get_label(): line for line in lab.ax_yaw.lines}
        for name, run, torques in (
            ("A", a, [0.0, 0.0, 120.0, 120.0]),
            ("B", b, [0.0, 0.0, 110.0, 130.0]),
        ):
            trace = data["runs"][name]
            assert [row["drive_torques_nm"] for row in inputs["controls"][name]] == [
                torques
            ] * 20
            assert trace["times_s"] == list(run.times_s)
            assert list(paths[name].get_xdata()) == [row["x_m"] for row in trace["states"]]
            assert list(paths[name].get_ydata()) == [row["y_m"] for row in trace["states"]]
            assert list(yaws[name].get_xdata()) == trace["times_s"]
            assert list(yaws[name].get_ydata()) == [
                degrees(row["yaw_rate_rad_s"]) for row in trace["states"]
            ]

        menu = lab.scenario_menu.nametowidget(str(lab.scenario_menu.cget("menu")))
        menu.invoke("B")
        lab.time_scale.set(20)
        root.update()
        assert lab.inspected_scenario.get() == "B"
        assert lab.metric_values["time"].get() == "0.200"
        assert lab.metric_values["yaw"].get() == f"{degrees(b.states[-1].yaw_rate_rad_s):.2f}"
        assert lab.ax_car.get_title(loc="left").startswith("Car B at 0.20 s")
        assert not errors, errors

        saved_bytes = saved.read_bytes()
        # Rejected edits retain the previous rendered pair and its original ID.
        rr = _widget(lab.window, tk.Entry, "textvariable", str(lab.torque_vars["B"][3]))
        rr.delete(0, tk.END)
        rr.insert(0, "131")
        lab.run_button.invoke()
        assert errors == [("Check dynamics inputs", "A and B must have equal total wheel torque")]
        errors.clear()
        assert lab._comparison is None and lab.settings is job.settings
        assert lab.status.get().endswith(f"saved {record.run_id[:12]}")
        assert lab.time_index.get() == 20 and lab.inspected_scenario.get() == "B"
        assert "Inputs changed" in lab.view_note.get()
        assert list(saved.parent.iterdir()) == [saved]
        rr.delete(0, tk.END)
        rr.insert(0, "130")
        assert not lab.view_note.get()
        _window_close(lab.window)
        assert lab._closed and lab._poll_id is None
        assert not lab.window.winfo_exists() and root.winfo_exists()
        _window_close(root)
        assert desktop._closed and not desktop._owned_after_ids
        assert saved.read_bytes() == saved_bytes
        assert not errors, errors
    finally:
        with suppress(tk.TclError):
            root.destroy()
