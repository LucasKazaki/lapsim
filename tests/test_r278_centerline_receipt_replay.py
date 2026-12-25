"""One in-process Centerline receipt check. No native GUI or fresh-process claim."""
from hashlib import sha256
import json
import os
from pathlib import Path
from queue import Queue
import sys
from types import SimpleNamespace
from unittest.mock import Mock, patch

from lapsim import desktop
from lapsim.experiments import lap_replay, run_record
from lapsim.profiles import adapter
from lapsim.ui import app as ui


PROFILE = "prius_2026_le"
COURSE = "synthetic_rounded_rectangle_v1"


def _window():
    """Use the real worker and result queue without starting Tk or a scheduler."""
    window = object.__new__(ui.LapSimDesktop)
    window._closed = False
    window.course_spec = next(c for c in ui.COURSE_OPTIONS if c.course_id == COURSE)
    window.track = ui.load_course(COURSE)
    window.course_source_json = json.dumps(
        ui.course_source_metadata(window.course_spec, window.track),
        sort_keys=True, separators=(",", ":"), allow_nan=False,
    )
    window.result_queue = Queue()
    window.progress_queue = Queue(maxsize=1)
    window.root, window.saved_runs_button, window.status_text = object(), Mock(), Mock()
    window.run_started_at = 0.0
    window._result_generation = 0
    window._active_run_input_signature = None
    window._driver_live_mode = window.run_in_progress = False
    window._displayed_run_records = ()
    window._evidence_window = window._displayed_save_receipt = None
    window._theme_colors = Mock(return_value=("white", "black"))
    for name in (
        "_poll_live_progress", "_poll_pose_progress", "_set_busy",
        "_set_calculation_progress", "_set_driver_replay_options", "_show_result",
        "_activate_driver_playback", "_update_pose_ai_preview_availability",
        "_schedule_after", "_window_ai_grid_context",
    ):
        setattr(window, name, Mock())
    return window


def _copy_receipt(window):
    with patch.object(ui, "tk") as tk:
        window._open_saved_run_details()
        insert = tk.Text.return_value.insert
        insert.assert_called_once()
        position, text = insert.call_args.args
    assert position == "1.0"
    first, details = text.split("\n\n", 1)
    heading, raw = first.split("\n", 1)
    assert heading.startswith("Original Centerline save")
    assert details.startswith("Lap result\n")
    return json.loads(raw)


def _check_walkthrough(record):
    assert record["schema_version"] == 2
    assert record["simulation_mode"] == "prescribed_path_distance_domain"
    config = record["configuration"]
    settings = record["settings"]
    assert config["selected_profile_id"] == settings["profile_id"] == PROFILE
    assert config["base_profile_manifest"]["profile_id"] == PROFILE
    assert config["user_overrides"] is None
    assert "path_planning" not in settings
    assert settings["driver"]["torque_request_fraction"] == 0.8
    assert settings["conditions"] == {
        "road_grip_multiplier": 1.0, "source": "assumed_uniform_surface_sensitivity",
    }
    tire = config["effective_vehicle_config"]["fields"]["tire"]["fields"]
    assert tire["road_grip_multiplier"] == 1.0
    assert settings["solver"]["requested_maximum_cell_length_m"] == 1.0
    track = settings["track"]
    assert track["id"] == track["source_course"]["selected_course_id"] == COURSE
    assert track["source_course"]["source_kind"] == "synthetic"
    assert track["cell_count"] == len(track["geometry"]["curvature_per_m"]) == 392
    assert record["telemetry"]["sample_count"] == 392
    result = record["result"]
    assert result["status"] == result["termination_reason"] == "completed"
    assert result["completed_laps"] == 1


def test_prius_centerline_replays_displayed_receipt(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    runs = root / "runs"
    monkeypatch.setattr(ui, "default_run_directory", lambda: runs)
    monkeypatch.setattr(ui, "messagebox", Mock())
    # Block optional Git children in checkouts. Let the real provenance helper
    # handle unavailable Git without inventing a commit or a clean worktree.
    monkeypatch.setattr(adapter, "subprocess", SimpleNamespace(
        run=Mock(side_effect=OSError("no child processes")),
        SubprocessError=adapter.subprocess.SubprocessError,
    ))
    window = _window()
    info = next(p for p in ui.list_profiles() if p.profile_id == PROFILE)
    assert info.available
    setup = ui.VehicleSetup(torque_request_fraction=0.8)
    saves = []
    save = run_record.RunRecord.save_with_receipt

    def observe_save(record, path):
        receipt = save(record, path)
        saves.append((receipt, receipt.path.read_bytes(), receipt.path.stat()))
        return receipt

    with (
        patch.object(ui, "run_one_lap", wraps=ui.run_one_lap) as solve,
        patch.object(ui, "capture_lap_run", wraps=ui.capture_lap_run) as capture,
        patch.object(run_record.RunRecord, "save_with_receipt", observe_save),
    ):
        window._calculate_single(PROFILE, f"Built-in: {info.name}", setup, 1.0, 0.8, 1.0)
    assert window.result_queue.qsize() == 1
    window._poll_result()
    assert window.result_queue.empty()
    ui.messagebox.showerror.assert_not_called()
    solve.assert_called_once()
    capture.assert_called_once()
    assert capture.call_args.args[0] is window._last_result
    assert window._last_result.completed
    (receipt, committed, stamp), = saves
    assert window._displayed_save_receipt is receipt
    assert list(runs.iterdir()) == [receipt.path]

    # Only these four displayed fields supply reader inputs and expectations.
    copied = _copy_receipt(window)
    source = Path(copied["path"])
    run_id, digest, size = copied["run_id"], copied["file_sha256"], copied["byte_count"]
    assert source == receipt.path == runs / f"{run_id}.json"
    assert run_id == receipt.run_id and len(run_id) == 64
    assert digest == receipt.file_sha256 == sha256(committed).hexdigest()
    assert size == receipt.byte_count == len(committed)
    assert source.read_bytes() == committed
    saved = json.loads(committed)
    assert saved["run_id"] == run_id
    _check_walkthrough(saved)

    report_path = root / "reader report.json"
    assert not report_path.exists()
    monkeypatch.setattr(sys, "argv", [
        "LapSim", "--replay-retained-lap", copied["path"], run_id, digest, str(report_path),
    ])
    reader = lap_replay._replay_loaded_lap
    calls = []
    results = []

    def observe_replay(record):
        calls.append(record)
        result = reader(record)
        results.append(result)
        return result

    with (
        patch.dict(os.environ),
        patch.object(lap_replay, "_replay_loaded_lap", observe_replay),
    ):
        code = desktop.main()
    assert code == 0
    loaded, = calls
    assert loaded.run_id == run_id and loaded.to_dict() == saved
    assert set(root.iterdir()) == {runs, report_path}
    assert list(runs.iterdir()) == [source]
    assert source.read_bytes() == committed
    assert desktop._lap_file_stamp(source.stat()) == desktop._lap_file_stamp(stamp)

    report = json.loads(report_path.read_bytes())
    assert report["format"] == "lapsim.retained-lap.v1"
    assert report["status"] == "passed" and "failure" not in report
    assert report["expected_run_id"] == report["run_id"] == run_id
    assert report["expected_file_sha256"] == report["file_sha256"] == digest
    assert report["record_bytes"] == size
    assert report["record_unchanged"] is True
    replay = report["replay"]
    numerical, = results
    assert replay == json.loads(json.dumps(numerical.to_dict(), allow_nan=False))
    assert replay["run_id"] == run_id
    assert replay["replay_completed"] is True and replay["model_agreement"] is True
    assert replay["recorded_sample_count"] == replay["replayed_sample_count"] == 392
    assert replay["mismatch_reasons"] == []
    assert replay["metrics"]
    for metric in replay["metrics"]:
        assert metric["passed"] is True
        assert 0 <= metric["maximum_absolute_error"] <= metric["tolerance"]
    # Neither provenance outcome determines numerical agreement.
    assert report["source_runtime_match"] is (not replay["provenance_warnings"])
