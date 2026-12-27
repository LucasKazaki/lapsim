"""Drive a Tk lap, reopen its receipt after restart, then replay via the CLI."""

from __future__ import annotations

from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import tkinter as tk
import traceback
from unittest.mock import patch

import pytest

import lapsim
from lapsim.experiments import default_run_directory
from lapsim.ui.app import LapSimDesktop
from lapsim.ui.course_catalog import COURSE_OPTIONS, SYNTHETIC_DEMO_COURSE_ID


def _choose(option: tk.OptionMenu, label: str) -> None:
    menu = option["menu"]
    index, = (i for i in range(menu.index("end") + 1) if menu.entrycget(i, "label") == label)
    menu.invoke(index)


def _descendants(parent: tk.Misc):
    for child in parent.winfo_children():
        yield child
        yield from _descendants(child)


def _wait_for_worker(app: LapSimDesktop, kind: str, errors: list[str]) -> None:
    # Only observe. The desktop owns its polling chain and consumes the terminal.
    def observe():
        if app.run_in_progress:
            app.root.after(20, observe)
        else:
            app.root.quit()

    assert not errors, errors
    job = app._lap_job
    assert job is not None and job.kind == kind
    worker = job.worker
    assert isinstance(worker, threading.Thread) and worker is not threading.current_thread()
    assert app.run_in_progress and app.run_button.cget("state") == "disabled"
    app.root.after(20, observe)
    app.root.mainloop()
    assert not errors, errors
    assert worker.ident is not None and not worker.is_alive()
    assert app._lap_job is None and app.result_queue.empty()
    assert job.terminal is not None and job.terminal[2] is None
    assert not app.run_in_progress and app.run_button.cget("state") != "disabled"


def _save(app: LapSimDesktop, receipt_path: Path, errors: list[str]) -> None:
    runs = default_run_directory().resolve()
    assert runs.is_relative_to(Path.cwd()) and not list(runs.glob("*.json"))
    course = next(c for c in COURSE_OPTIONS if c.course_id == SYNTHETIC_DEMO_COURSE_ID)
    _choose(app.course_menu, course.label)
    _choose(app.profile_menu, app.profile_id_to_display["prius_2026_le"])
    _choose(app.driving_mode_menu, "Centerline (default)")
    for key, value in (
        ("solver_step_m", "1"), ("torque_request_percent", "80"), ("road_grip_percent", "100"),
    ):
        entry = app.entry_by_key[key]
        entry.delete(0, tk.END)
        entry.insert(0, value)
    app.root.update_idletasks()
    assert app.course_spec == course and app.cell_count_text.get() == "Centerline grid: 392 cells"
    assert app.saved_runs_button.cget("state") == "disabled"

    app.run_button.invoke()
    _wait_for_worker(app, "single", errors)
    assert app._last_result is not None and app._last_result.completed
    assert app._calculation_progress_mode == "complete"
    assert app.saved_runs_button.cget("state") != "disabled"
    app.saved_runs_button.invoke()
    app.root.update_idletasks()
    assert not errors, errors
    window = app._evidence_window
    assert window is not None and window.winfo_exists()
    details, = (w for w in _descendants(window) if isinstance(w, tk.Text))
    heading, evidence = details.get("1.0", "end-1c").split("\n\n", 1)
    assert heading.startswith("Original Centerline save")
    receipt = json.loads(heading.split("\n", 1)[1])
    run_id = receipt["run_id"]
    assert app._displayed_run_records == (("Lap result", run_id),)
    assert evidence.startswith(f"Lap result\nRecord ID: {run_id}\n")
    assert "Result: completed" in evidence and "392 cells" in evidence
    path = Path(receipt["path"])
    assert path == runs / f"{run_id}.json" and list(runs.iterdir()) == [path]
    saved = path.read_bytes()
    assert sha256(saved).hexdigest() == receipt["file_sha256"]
    assert len(saved) == receipt["byte_count"]

    save, = (
        w for w in _descendants(window)
        if isinstance(w, tk.Button) and w.cget("text") == "Save receipt…"
    )
    assert not receipt_path.exists()
    with patch("tkinter.filedialog.asksaveasfilename", return_value=str(receipt_path)) as pick:
        save.invoke()
    pick.assert_called_once()
    assert not errors, errors
    assert json.loads(receipt_path.read_bytes()) == receipt
    print("DISPLAYED=" + json.dumps(receipt))


def _drive(root: tk.Tk, action: str) -> None:
    errors = []

    def callback_failed(*exc):
        errors.append("".join(traceback.format_exception(*exc)))
        root.quit()

    root.report_callback_exception = callback_failed
    app = LapSimDesktop(root)
    receipt_path = Path.cwd() / "Prius receipt.json"
    if action == "save":
        _save(app, receipt_path, errors)
    else:
        assert action == "verify" and receipt_path.is_file()
        assert not app._displayed_run_records
        with patch("tkinter.filedialog.askopenfilename", return_value=str(receipt_path)) as pick:
            app.verify_lap_button.invoke()
        pick.assert_called_once()
        _wait_for_worker(app, "verify_receipt", errors)
        assert app.verify_lap_button.cget("state") != "disabled"
        status = app.status_text.get()
        assert status.startswith("Replay passed · 392 samples · 17 metrics"), status

    # The saved receipt belongs to a lap. Its setup is still unsaved.
    decisions = []
    folder = app.profile_store.path.parent / "centerline_setups"
    if action == "save":
        limit = time.monotonic() + 5

        def discard_setup():
            dialogs = [w for w in root.winfo_children()
                       if isinstance(w, tk.Toplevel) and w.title() == "Unsaved Centerline setup"]
            try:
                if time.monotonic() >= limit:
                    raise TimeoutError("Centerline Discard did not become ready")
                if not dialogs or not dialogs[0].winfo_viewable() or dialogs[0].grab_current() is not dialogs[0]:
                    root.after(15, discard_setup)
                    return
                dialog, = dialogs
                discard, = (w for w in _descendants(dialog)
                            if isinstance(w, tk.Button) and w.cget("text") == "Discard")
                # On X11 the grab can precede the button's own map event.
                if (not discard.winfo_viewable() or discard.winfo_width() < discard.winfo_reqwidth()
                        or discard.winfo_height() < discard.winfo_reqheight()):
                    root.after(15, discard_setup)
                    return
                assert discard.winfo_viewable() and discard.cget("state") == "normal"
                decisions.append(discard.invoke())
                assert not dialog.winfo_exists()
            except (AssertionError, OSError, ValueError, tk.TclError):
                # root.quit() alone cannot unwind a nested wait_window.
                errors.append(traceback.format_exc())
                for window in dialogs:
                    if window.winfo_exists():
                        window.tk.call(window.protocol("WM_DELETE_WINDOW"))

        root.after(15, discard_setup)
    # Exercise the actual registered close action in both desktop processes.
    root.tk.call(root.protocol("WM_DELETE_WINDOW"))
    assert not errors, errors
    assert len(decisions) == int(action == "save")
    assert not list(folder.glob("*.json"))
    assert app._closed and not app._owned_after_ids


def test_prius_controls_save_close_and_fresh_replay(tmp_path: Path) -> None:
    if sys.platform.startswith("linux") and not os.environ.get("DISPLAY"):
        pytest.skip("A Tk display is required (use xvfb-run on Linux)")
    env = dict(
        os.environ,
        XDG_DATA_HOME=str(tmp_path / "xdg"),
        LOCALAPPDATA=str(tmp_path / "local"),
        PYTHONPATH=str(Path(lapsim.__file__).resolve().parents[1]),
        PYTHONUTF8="1",
    )

    def run(*args: str) -> str:
        # Each process owns its Tk callbacks, threads and files. A stuck modal
        # dialog or unreported worker exit cannot strand the surrounding suite.
        result = subprocess.run(
            [sys.executable, "-B", "-u", *args], cwd=tmp_path, env=env,
            capture_output=True, encoding="utf-8", timeout=180,
        )
        assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)
        return result.stdout

    script = str(Path(__file__).resolve())
    output = run(script, "save")
    line, = (line for line in output.splitlines() if line.startswith("DISPLAYED="))
    receipt = json.loads(line.removeprefix("DISPLAYED="))
    path = Path(receipt["path"])
    saved = path.read_bytes()
    stamp = path.stat().st_mtime_ns
    assert sha256(saved).hexdigest() == receipt["file_sha256"]
    record = json.loads(saved)
    assert record["run_id"] == receipt["run_id"]
    assert record["configuration"]["selected_profile_id"] == "prius_2026_le"
    assert record["configuration"]["user_overrides"] is None
    settings = record["settings"]
    assert settings["track"]["id"] == SYNTHETIC_DEMO_COURSE_ID
    assert settings["track"]["cell_count"] == record["telemetry"]["sample_count"] == 392
    assert settings["driver"]["torque_request_fraction"] == 0.8
    assert settings["solver"]["requested_maximum_cell_length_m"] == 1.0
    assert settings["conditions"]["road_grip_multiplier"] == 1.0
    assert "path_planning" not in settings
    assert record["result"]["completed_laps"] == 1

    # A new desktop must verify the exported receipt without the writer's state.
    exported = tmp_path / "Prius receipt.json"
    receipt_bytes = exported.read_bytes()
    assert json.loads(receipt_bytes) == receipt
    run(script, "verify")
    assert exported.read_bytes() == receipt_bytes
    assert (path.read_bytes(), path.stat().st_mtime_ns) == (saved, stamp)
    assert list(path.parent.iterdir()) == [path]

    # Independently supply only the fields copied from the Text widget.
    report_path = tmp_path / "fresh replay.json"
    run("-m", "lapsim.desktop", "--replay-retained-lap", receipt["path"],
        receipt["run_id"], receipt["file_sha256"], str(report_path))
    report = json.loads(report_path.read_bytes())
    assert report["status"] == "passed" and report["record_unchanged"] is True
    assert report["run_id"] == receipt["run_id"]
    assert report["file_sha256"] == receipt["file_sha256"]
    assert report["record_bytes"] == receipt["byte_count"]
    replay = report["replay"]
    assert replay["replay_completed"] is True and replay["model_agreement"] is True
    assert replay["recorded_sample_count"] == replay["replayed_sample_count"] == 392
    assert not replay["mismatch_reasons"] and len(replay["metrics"]) == 17
    for metric in replay["metrics"]:
        assert metric["passed"] is True
        assert 0 <= metric["maximum_absolute_error"] <= metric["tolerance"]
    assert report["source_runtime_match"] is (not replay["provenance_warnings"])
    assert (path.read_bytes(), path.stat().st_mtime_ns) == (saved, stamp)


if __name__ == "__main__":
    action, = sys.argv[1:]
    assert action in ("save", "verify")
    desktop = tk.Tk()
    try:
        _drive(desktop, action)
    except BaseException:
        try:
            desktop.destroy()
        except tk.TclError:
            pass
        raise
