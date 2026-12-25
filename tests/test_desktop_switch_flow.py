"""Switch real desktop inputs, correct an invalid grid and save one baseline lap."""

from __future__ import annotations

from hashlib import sha256
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import traceback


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


def _exercise(root) -> None:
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
    root.tk.call(root.protocol("WM_DELETE_WINDOW"))
    assert not errors, errors
    assert app._closed and not app._owned_after_ids
    assert list(runs.iterdir()) == [path] and path.read_bytes() == saved
    print(f"PASS desktop switch: repository_baseline, 392 samples, run {receipt.run_id}, closed")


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
    # Bound Tk startup, the worker and shutdown even if a native dialog blocks.
    result = subprocess.run(
        [sys.executable, *flags, "-B", "-X", "utf8", str(Path(__file__).resolve()), "--child"],
        cwd=directory, env=env, capture_output=True, encoding="utf-8", timeout=120,
    )
    assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)
    assert "PASS desktop switch:" in result.stdout
    print(result.stdout.strip())


def test_desktop_switch_validate_retry_save_close(tmp_path: Path) -> None:
    if sys.platform.startswith("linux") and not os.environ.get("DISPLAY"):
        import pytest
        pytest.skip("A Tk display is required (use xvfb-run on Linux)")
    _run(tmp_path)


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("This regression requires assertions enabled")
    if sys.argv[1:] == ["--child"]:
        import tkinter as tk
        desktop = tk.Tk()
        try:
            _exercise(desktop)
        except BaseException:
            try:
                desktop.destroy()
            except tk.TclError:
                pass
            raise
    elif len(sys.argv) == 1:
        with TemporaryDirectory(dir=Path.cwd()) as temp:
            _run(Path(temp))
    else:
        raise SystemExit("Run this file without arguments")
