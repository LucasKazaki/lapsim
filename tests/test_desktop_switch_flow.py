"""Switch real desktop inputs, correct an invalid grid and save one baseline lap."""

from __future__ import annotations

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


def _stop_active_lap(root, app, runs, errors):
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

    def synchronize(frame, event, arg):
        if event == "call" and frame.f_code is checkpoint:
            owner = frame.f_locals["self"]
            if owner.accepted is not None and owner.worker is threading.current_thread():
                observed.append(owner.accepted)
                if len(observed) == 2:
                    sys.setprofile(None)
                    ready.set()
                    if not clicked.wait(20):
                        errors.append("Stop was never dispatched during the live lap")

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
            clicked.set()
        root.after(10, observe)

    previous = threading.getprofile()
    threading.setprofile(synchronize)
    try:
        app.run_button.invoke()
        job = app._lap_job
        assert job and job.kind == "single" and app.run_in_progress
        worker = job.worker
        assert stop.cget("state") == "normal"
        root.after(10, observe)
        root.mainloop()
    finally:
        clicked.set()
        threading.setprofile(previous)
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
    root.tk.call(root.protocol("WM_DELETE_WINDOW"))
    assert app._closed and not app._owned_after_ids and not errors
    print("STOP=" + json.dumps({
        "synchronized_stop": True, "clock_s": [s.elapsed_time_s for s in (*observed, boundary)],
        "cells": [s.cell_index + 1 for s in (*observed, boundary)],
        "total_cells": boundary.cell_count,
        "distance_m": boundary.total_distance_m, "worker_exited": True,
        "post_ack_advance": 0, "files": 0,
    }))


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
    change(lab.config_vars["mass_kg"], "320.0")
    assert not lab.view_note.get()
    change(lab.environment_vars["wind_world_x_mps"], "-")
    assert lab.view_note.get() and lab.settings is job.settings
    assert lab.metric_values["airspeed"].get() == "17.000"
    lab.window.tk.call(lab.window.protocol("WM_DELETE_WINDOW"))
    assert lab._closed and not lab._view_traces and not lab.window.winfo_exists()

    # Start a new default pair. Close the desktop while it still owns the
    # comparison, without assuming that its OS thread is still computing.
    button.invoke()
    root.update()
    fresh, = (child for child in app._dynamics_labs if not child._closed)
    assert fresh.runs is None and not fresh.view_note.get() and not fresh.patch_enabled.get()
    change(fresh.maneuver_vars["duration_s"], "0.2", fresh)
    fresh.run_button.invoke()
    pending = fresh._comparison
    assert pending is not None and pending.worker is not None
    root.tk.call(root.protocol("WM_DELETE_WINDOW"))
    assert app._root_close == "waiting" and fresh._close_requested
    root.mainloop()
    assert not errors, errors
    assert app._closed and fresh._closed and fresh._comparison is None
    assert not pending.worker.is_alive() and pending.result[3] is None
    assert not fresh._view_traces and not app._dynamics_labs
    assert saved.read_bytes() == before
    other = directory / (pending.result[2] + ".json")
    assert saved != other and set(directory.iterdir()) == {saved, other}
    print("LAB_SAVES=" + json.dumps({
        str(mass): [path.stem, sha256(path.read_bytes()).hexdigest()]
        for mass, path in ((320, saved), (300, other))
    }))


def _read_pairs():
    from lapsim.experiments.dynamics_record import (
        DynamicsComparisonRecord, default_dynamics_run_directory,
    )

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
        assert path.stem == record.run_id and mass in (300, 320)
        assert data["inputs"]["environment"]["wind_world_x_mps"] == (-5 if mass == 320 else 0)
        assert data["validity"]["both_runs_within_declared_road_domain"]
        assert set(data["runs"]) == {"A", "B"}
        for run in data["runs"].values():
            assert run["times_s"] == [i * 0.01 for i in range(21)]
            assert len(run["states"]) == 21 and len(run["evaluations"]) == 20
            first = run["evaluations"][0]
            assert first["apparent_air_speed_mps"] == (17 if mass == 320 else 12)
            grip = [w["road_friction_multiplier"] for w in first["wheels"]]
            assert grip == ([1, 0.6, 1, 0.6] if mass == 320 else [1] * 4)
        evidence[str(int(mass))] = [record.run_id, sha256(before[0]).hexdigest()]
    assert set(evidence) == {"300", "320"}
    print("PAIR_REPLAY=" + json.dumps(evidence))


def _exercise(root, *, stop_first=False) -> None:
    from lapsim.experiments import RunRecord, default_run_directory
    from lapsim.ui.app import LapSimDesktop
    from lapsim.ui.course_catalog import COURSE_OPTIONS, DEFAULT_COURSE_ID, SYNTHETIC_DEMO_COURSE_ID

    errors = []

    def failed(*exc):
        errors.append("".join(traceback.format_exception(*exc)))
        root.quit()

    root.report_callback_exception = failed
    runs = default_run_directory().resolve()
    assert runs.is_relative_to(Path.cwd().resolve(strict=True)) and not list(runs.glob("*.json"))
    app = LapSimDesktop(root)
    root.update_idletasks()
    profiles = app.profile_id_to_display
    courses = {course.course_id: course.label for course in COURSE_OPTIONS}
    entries = app.entry_by_key
    mass = entries["mass_kg"]
    step = entries["solver_step_m"]
    original_mass = mass.get()
    assert app.course_spec.course_id == DEFAULT_COURSE_ID
    assert app.profile_var.get() == profiles["prius_2026_le"]
    _edit(mass, "1510")
    _edit(entries["torque_request_percent"], "80")
    _edit(entries["road_grip_percent"], "100")
    _edit(step, "200")
    _select(app.profile_menu, profiles["repository_baseline"])
    root.update_idletasks()
    assert app.profile_var.get() == profiles["repository_baseline"]
    assert all(entry.cget("state") == "disabled" for entry in app.car_entries.values())
    baseline_mass = float(mass.get())
    assert baseline_mass != 1510 and app._read_run_inputs() == (None, 200.0, 0.8)

    # The same draft fits the fused course but exceeds the shorter loop.
    # Check Run's real validation boundary without opening a native error dialog.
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
    _lab_pair(root, app, errors)
    assert not errors, errors
    assert app._closed and not app._owned_after_ids
    assert list(runs.iterdir()) == [path] and path.read_bytes() == saved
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

    kernel = ct.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateJobObjectW
    create.restype = wt.HANDLE
    job = create(None, None)
    if not job:
        raise ct.WinError(ct.get_last_error())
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
        raise ct.WinError(ct.get_last_error())
    if not kernel.AssignProcessToJobObject(owner, wt.HANDLE(-1)):
        raise ct.WinError(ct.get_last_error())

    class Members(ct.Structure):
        _fields_ = [("assigned", wt.DWORD), ("listed", wt.DWORD), ("ids", ct.c_size_t * 32)]

    def check(*, timed_out=False):
        if timed_out:
            # Terminate only this private Job, including its short-lived
            # supervisor. Killing a venv redirector alone can leave inherited
            # pipes open and block Python's communicate reader threads.
            print("Desktop test timed out. Stopping the Windows Job.", file=sys.stderr, flush=True)
            if not kernel.TerminateJobObject(owner, 124):
                raise ct.WinError(ct.get_last_error())
            raise RuntimeError("Windows Job termination returned unexpectedly")
        info = Members()
        if not kernel.QueryInformationJobObject(owner, 3, ct.byref(info), ct.sizeof(info), None):
            raise ct.WinError(ct.get_last_error())
        assert info.assigned == info.listed == 1 and info.ids[0] == os.getpid()

    # Windows releases the handle when this short-lived supervisor exits.
    check()
    return check


def _run(directory: Path) -> None:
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
    verify_job = _windows_supervisor() if os.name == "nt" and __name__ == "__main__" else None
    deadline = time.monotonic() + 160

    def run(*args):
        with subprocess.Popen(
            [sys.executable, *flags, "-B", "-X", "utf8", *args],
            cwd=directory, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            encoding="utf-8", start_new_session=os.name == "posix",
        ) as child:
            try:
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
        if child.returncode == 1 and "--replay-retained-lap" in args:
            failure = json.loads(Path(args[-1]).read_bytes())
            print("Replay refusal", failure.get("failure"), failure.get("error_type"), flush=True)
        assert child.returncode == 0, (child.returncode, out, err)
        if verify_job:
            verify_job()
        elif os.name == "posix":
            try:
                os.killpg(child.pid, 0)
            except ProcessLookupError:
                pass
            else:
                raise AssertionError("Desktop process group still active")
        return out

    def payload(output, prefix):
        row, = [line for line in output.splitlines() if line.startswith(prefix)]
        return json.loads(row.removeprefix(prefix))

    script = str(Path(__file__).resolve())
    stopped = payload(run(script, "--stop"), "STOP=")
    output = run(script, "--child")
    assert "PASS desktop switch:" in output
    saved = payload(output, "LAB_SAVES=")
    verified = payload(run(script, "--read-pairs"), "PAIR_REPLAY=")
    assert saved == verified and set(verified) == {"300", "320"}
    print("FULL_COMPARE=" + json.dumps({
        "replayed": verified, "states_per_car": 21, "trajectories": 4,
        "changed_inputs_marked": True, "chrono_provider": False,
        "closed_with_pending_result": True, "reader_exit": 0,
    }))
    receipt = payload(output, "RECEIPT=")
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
    report_path = directory / "replay.json"
    run("-m", "lapsim.desktop", "--replay-retained-lap", str(path),
        receipt["run_id"], receipt["file_sha256"], str(report_path))
    report = json.loads(report_path.read_bytes())
    assert report["status"] == "passed" and report["record_unchanged"] is True
    assert report["file_sha256"] == receipt["file_sha256"] == sha256(before[0]).hexdigest()
    assert report["run_id"] == receipt["run_id"]
    assert report["record_bytes"] == receipt["byte_count"] == len(before[0])
    replay = report["replay"]
    assert replay["model_agreement"] is True and replay["replay_completed"] is True
    assert replay["recorded_sample_count"] == replay["replayed_sample_count"] == 392
    assert not replay["mismatch_reasons"] and len(replay["metrics"]) == 17
    for metric in replay["metrics"]:
        assert metric["passed"] is True
        assert 0 <= metric["maximum_absolute_error"] <= metric["tolerance"]
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    assert list(path.parent.iterdir()) == [path]
    print("STOP_RESTART=" + json.dumps(dict(
        stopped, path_handle_differences=differences, replay_samples=392, passing_metrics=17, file_sha256=receipt["file_sha256"],
        record_bytes=len(before[0]), source_runtime_match=report["source_runtime_match"],
        child_exits=[0, 0, 0],
        drained="job" if verify_job else "process groups" if os.name == "posix" else None,
    )))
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
    if sys.argv[1:] in (["--child"], ["--stop"]):
        import tkinter as tk
        desktop = tk.Tk()
        try:
            _exercise(desktop, stop_first=sys.argv[1] == "--stop")
        except BaseException:
            try:
                desktop.destroy()
            except tk.TclError:
                pass
            raise
    elif sys.argv[1:] == ["--read-pairs"]:
        _read_pairs()
    elif len(sys.argv) == 1:
        with TemporaryDirectory(dir=Path.cwd()) as temp:
            _run(Path(temp))
    else:
        raise SystemExit("Run this file without arguments")
