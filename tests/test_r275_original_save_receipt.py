"""R275 source cases. Real worker handoff, disk I/O and parser. No model or Tk root."""
from dataclasses import FrozenInstanceError, replace
from hashlib import sha256
import json
import os
from pathlib import Path
from queue import Queue
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

import pytest

from lapsim import desktop
from lapsim.experiments import lap_replay, run_record as rr
from lapsim.ui import app as ui


PRIUS = "prius_2026_le"
LABEL = "Prius Δ"
TITLE = "Original Centerline save"


def _capture(result, manifest, settings, **kwargs):
    # Loader-valid v2 geometry and settings. No actual lap or replay provenance.
    values = settings.to_dict()
    payload = {
        "schema_version": 2,
        "configuration": {
            "selected_profile_id": values["profile_id"],
            "selected_profile_label": values["profile_label"],
        },
        "settings": values,
        "result": {"status": "completed" if result.completed else "failed"},
    }
    body = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return rr.RunRecord(sha256(body.encode("utf-8")).hexdigest(), body)


@pytest.fixture
def app(tmp_path, monkeypatch):
    d = object.__new__(ui.LapSimDesktop)
    d._closed = False
    d.course_spec = NS(course_id="fixture_loop")
    d.course_source_json = '{"source_kind":"synthetic"}'
    d.track = rr.SpatialTrack(
        distance_m=(0.0, 1.0, 2.0), x_m=(0.0, 1.0, 0.0),
        y_m=(0.0, 0.0, 0.0), curvature_per_m=(0.0, 0.0), closed=True,
    )
    d._vehicle_for_profile = Mock(return_value=(object(), object()))
    d.result_queue = Queue()
    d.root, d.saved_runs_button, d.status_text = object(), Mock(), Mock()
    d._result_generation, d.run_started_at = 0, 0.0
    d._active_run_input_signature = None
    d._driver_live_mode = d.run_in_progress = False
    d._displayed_run_records = ()
    d._evidence_window = d._displayed_save_receipt = None
    d._theme_colors = Mock(return_value=("white", "black"))
    for method in (
        "_window_ai_grid_context", "_poll_live_progress", "_poll_pose_progress",
        "_set_busy", "_set_calculation_progress", "_set_driver_replay_options",
        "_show_result", "_activate_driver_playback", "_schedule_after",
        "_update_pose_ai_preview_availability",
    ):
        setattr(d, method, Mock())
    monkeypatch.setattr(ui, "default_run_directory", lambda: tmp_path)
    monkeypatch.setattr(ui, "solver_track_for_course", Mock(return_value=d.track))
    monkeypatch.setattr(ui, "apply_uniform_road_grip", Mock())
    monkeypatch.setattr(ui, "run_one_lap", Mock(return_value=NS(completed=True)))
    monkeypatch.setattr(ui, "summarize_lap", Mock())
    monkeypatch.setattr(ui, "path_solver_settings", Mock(return_value={"maximum_passes": 120}))
    monkeypatch.setattr(ui, "endurance_run_config", lambda _: rr.EnduranceRunConfig(laps=1))
    monkeypatch.setattr(ui, "capture_lap_run", _capture)
    monkeypatch.setattr(ui, "messagebox", Mock())
    return d


def _worker(d, *, baseline=False):
    if baseline:
        args = ("repository_baseline", "Recipient grid self-test", None, 5.0)
    else:
        args = (PRIUS, LABEL, ui.VehicleSetup(torque_request_fraction=0.8), 1.0)
    d._calculate_single(*args, 0.8, 1.0)
    event = d.result_queue.get_nowait()
    assert d.result_queue.empty()
    return event


def _receipt(event):
    kind, payload, error = event
    assert error is None and kind == "single", error
    assert len(payload) == 7 and type(payload[3]) is str
    receipt = payload[6]
    assert isinstance(receipt, rr.RunSaveReceipt) and receipt.run_id == payload[3]
    return receipt


def _poll(d, event):
    d.result_queue.put(event)
    d._poll_result()
    assert d.result_queue.empty()


def _details(d):
    with patch.object(ui, "tk") as tk:
        d._open_saved_run_details()
        insert = tk.Text.return_value.insert
        insert.assert_called_once()
        assert insert.call_args.args[0] == "1.0"
        return insert.call_args.args[1]


def _copy(text):
    first, body = text.split("\n\n", 1)
    heading, raw = first.split("\n", 1)
    assert heading.startswith(TITLE) and body.startswith("Lap result\n")
    return json.loads(raw)


def _wire(record, newline):
    text = json.dumps(record.to_dict(), indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    return text.replace("\n", newline).encode("utf-8")


def test_original_utf8_save_and_path_api(app, tmp_path):
    event = _worker(app)
    receipt = _receipt(event)
    assert receipt.path == (tmp_path / f"{receipt.run_id}.json").resolve()
    assert list(tmp_path.resolve().iterdir()) == [receipt.path]
    result = event[1]
    assert result[:2] == (LABEL, 1.0) and result[2].completed
    assert result[4] is app.track and result[5] == 1.0
    record = rr.RunRecord.load(receipt.path)
    raw = receipt.path.read_bytes()
    assert LABEL.encode("utf-8") in raw and raw == _wire(record, os.linesep)
    assert record.run_id == receipt.run_id != receipt.file_sha256
    assert (receipt.file_sha256, receipt.byte_count) == (sha256(raw).hexdigest(), len(raw))
    assert record.to_dict()["configuration"]["selected_profile_id"] == PRIUS
    assert record.to_dict()["settings"]["solver"]["requested_maximum_cell_length_m"] == 1.0
    with pytest.raises(FrozenInstanceError):
        receipt.byte_count = 0
    other = tmp_path / "chosen export.json"
    assert record.save(other) == other.resolve()
    assert other.read_bytes() == raw and rr.RunRecord.load(other) == record


def test_same_run_two_line_endings_and_exact_byte_cap(app, tmp_path):
    record = rr.RunRecord.load(_receipt(_worker(app)).path)
    assert rr._MAX_RUN_RECORD_BYTES == 128 * 1024 * 1024
    pins = []
    for name, newline in (("lf", "\n"), ("crlf", "\r\n")):
        path = tmp_path / f"{name}.json"
        raw = _wire(record, newline)
        with patch.object(rr, "os", NS(linesep=newline, replace=os.replace)):
            with patch.object(rr, "_MAX_RUN_RECORD_BYTES", len(raw)):
                receipt = record.save_with_receipt(path)
                assert rr.RunRecord.load(path) == record
            with patch.object(rr, "_MAX_RUN_RECORD_BYTES", len(raw) - 1):
                with pytest.raises(ValueError, match="128 MiB"):
                    record.save(path)
        assert path.read_bytes() == raw
        assert receipt.byte_count == len(raw)
        assert receipt.run_id == record.run_id
        assert receipt.file_sha256 == sha256(raw).hexdigest()
        pins.append(receipt.file_sha256)
    assert pins[0] != pins[1]
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.parametrize("change", ["unchanged", "whitespace"])
def test_copied_original_pins_reach_r273(app, tmp_path, change):
    committed = []

    def publish(stage, path):
        os.replace(stage, path)
        committed.append(path.read_bytes())
        if change == "whitespace":
            # Same ID, different bytes, before even returning to the save caller.
            with path.open("ab") as stream:
                stream.write(b"\n")

    with patch.object(rr, "os", NS(linesep=os.linesep, replace=publish)):
        event = _worker(app)
    original, = committed
    receipt = _receipt(event)
    assert rr.RunRecord.load(receipt.path).run_id == receipt.run_id
    _poll(app, event)
    assert app._last_result is event[1][2]
    copied = _copy(_details(app))
    assert copied == {
        "path": str(receipt.path), "run_id": event[1][3],
        "file_sha256": sha256(original).hexdigest(), "byte_count": len(original),
    }
    # No input-file pin helper. The only new operand is a fresh report name.
    dest = tmp_path / "new report.json"
    args = [
        "--replay-retained-lap", copied["path"], copied["run_id"],
        copied["file_sha256"], str(dest),
    ]
    with (
        patch.object(desktop, "_publish_lap_report") as sink,
        patch.object(lap_replay, "_replay_loaded_lap", side_effect=RuntimeError("stop")) as replay,
    ):
        assert desktop._retained_lap_main(args) == 1
    sink.assert_called_once()
    target, report = sink.call_args.args
    assert target == dest.resolve() and report["status"] == "failed"
    assert report["expected_run_id"] == copied["run_id"]
    assert report["expected_file_sha256"] == copied["file_sha256"]
    assert report["replay"] is None and report["source_runtime_match"] is None
    assert report["record_unchanged"] is None
    if change == "unchanged":
        assert report["record_bytes"] == copied["byte_count"]
        assert report["file_sha256"] == copied["file_sha256"]
        assert report["run_id"] == copied["run_id"]
        replay.assert_called_once_with(rr.RunRecord._from_bytes(original))
        assert report["failure"] == "replay" and report["error_type"] == "RuntimeError"
    else:
        assert report["record_bytes"] == copied["byte_count"] + 1
        assert report["file_sha256"] == sha256(original + b"\n").hexdigest()
        assert report["failure"] == "file_sha256" and "run_id" not in report
        replay.assert_not_called()


@pytest.mark.parametrize("fault", ["write", "short", "replace"])
def test_failed_publication_clears_receipt(app, tmp_path, fault):
    event = _worker(app)
    receipt = _receipt(event)
    _poll(app, event)
    _copy(_details(app))
    old_window = app._evidence_window
    previous = receipt.path.read_bytes() + b" "
    receipt.path.write_bytes(previous)
    write = Path.write_bytes

    def interrupted(path, data):
        if fault == "replace":
            return write(path, data)
        count = write(path, data[:7])
        if fault == "write":
            raise OSError("partial write")
        return count

    publish = Mock(side_effect=OSError("replace failed"))
    with (
        patch.object(Path, "write_bytes", interrupted),
        patch.object(rr, "os", NS(linesep=os.linesep, replace=publish)),
        patch.object(rr, "RunSaveReceipt") as issue,
    ):
        failed = _worker(app)
    assert failed[:2] == ("single", None) and isinstance(failed[2], OSError)
    assert publish.call_count == int(fault == "replace")
    issue.assert_not_called()
    assert list(tmp_path.resolve().iterdir()) == [receipt.path] and receipt.path.read_bytes() == previous
    _poll(app, failed)
    assert app._displayed_run_records == () and app._displayed_save_receipt is None
    old_window.destroy.assert_called_once()
    assert app._evidence_window is None


def test_pending_baseline_is_separate_and_new_result_replaces_old(app):
    first = _worker(app)
    _poll(app, first)
    old = _copy(_details(app))
    old_window = app._evidence_window
    second = _worker(app, baseline=True)
    current = _receipt(second)
    # desktop.py's temporary check consumes positions 2 and 3 without UI polling.
    assert second[1][:2] == ("Recipient grid self-test", 5.0)
    assert second[1][2].completed and second[1][3] == current.run_id
    doc = rr.RunRecord.load(current.path).to_dict()
    assert doc["configuration"]["selected_profile_id"] == "repository_baseline"
    assert doc["settings"]["solver"]["requested_maximum_cell_length_m"] == 5.0
    assert current.run_id != old["run_id"]
    assert app._displayed_save_receipt is first[1][6]
    # Explicitly poll as a different displayed result, unlike the self-test.
    _poll(app, second)
    old_window.destroy.assert_called_once()
    text = _details(app)
    assert _copy(text)["run_id"] == current.run_id
    assert old["run_id"] not in text and old["file_sha256"] not in text


def test_resave_same_id_replaces_visible_original_bytes(app):
    with patch.object(rr, "os", NS(linesep="\n", replace=os.replace)):
        first = _worker(app)
    _poll(app, first)
    old = _copy(_details(app))
    old_window = app._evidence_window
    with patch.object(rr, "os", NS(linesep="\r\n", replace=os.replace)):
        second = _worker(app)
    _poll(app, second)
    old_window.destroy.assert_called_once()
    current = _copy(_details(app))
    assert old["path"] == current["path"] and old["run_id"] == current["run_id"]
    assert old["file_sha256"] != current["file_sha256"] == _receipt(second).file_sha256
    assert old["byte_count"] < current["byte_count"] == _receipt(second).byte_count


@pytest.mark.parametrize("width", [5, 6])
def test_old_single_payload_clears_same_id_receipt(app, width):
    event = _worker(app)
    _poll(app, event)
    _copy(_details(app))
    old_window = app._evidence_window
    _poll(app, ("single", event[1][:width], None))
    old_window.destroy.assert_called_once()
    assert app._displayed_save_receipt is None
    text = _details(app)
    assert TITLE not in text and f"Record ID: {event[1][3]}" in text


@pytest.mark.parametrize("case", ["wrong-id", "wrong-path", "substitution"])
def test_receipt_cannot_relabel_a_different_file(app, case):
    first, other = _worker(app), _worker(app, baseline=True)
    receipt, b = _receipt(first), _receipt(other)
    if case == "substitution":
        receipt.path.write_bytes(b.path.read_bytes())
        assert rr.RunRecord.load(receipt.path).run_id == b.run_id
    elif case == "wrong-id":
        receipt = b
    else:
        receipt = replace(receipt, path=b.path)
    _poll(app, ("single", (*first[1][:6], receipt), None))
    with patch.object(rr.RunRecord, "load", wraps=rr.RunRecord.load) as load:
        text = _details(app)
    assert TITLE not in text and b.run_id not in text
    assert f"Record ID: {first[1][3]}" in text
    if case == "wrong-path":
        load.assert_not_called()
    else:
        load.assert_called_once_with(_receipt(first).path)
    if case == "wrong-id":
        assert app._displayed_save_receipt is None and f"Profile: {LABEL}" in text
    else:
        assert "Could not read saved run:" in text and "Profile:" not in text


def test_stale_inputs_never_install_the_receipt(app):
    event = _worker(app)
    app._active_run_input_signature = ("old",)
    app._run_input_signature = Mock(return_value=("new",))
    app._invalidate_stale_result = Mock()
    _poll(app, event)
    app._invalidate_stale_result.assert_called_once_with(force=True)
    assert app._displayed_run_records == () and app._displayed_save_receipt is None


def test_saved_incomplete_lap_replaces_old_evidence(app):
    _poll(app, _worker(app))
    old = _copy(_details(app))
    ui.run_one_lap.return_value = NS(completed=False, failure_reason="model stopped")
    event = _worker(app)
    _poll(app, event)
    text = _details(app)
    assert "Result: failed" in text and old["run_id"] not in text
    assert _copy(text)["run_id"] == _receipt(event).run_id


@pytest.mark.parametrize("mode", ["AI", "Compare"])
def test_other_modes_do_not_inherit_the_single_receipt(app, mode):
    event = _worker(app)
    _poll(app, event)
    _copy(_details(app))
    old_window = app._evidence_window
    a = _receipt(event).run_id
    b = _receipt(_worker(app, baseline=True)).run_id
    entries = (("AI result", a),) if mode == "AI" else (("Car A", a), ("Car B", b))
    app._set_displayed_run_records(entries)
    old_window.destroy.assert_called_once()
    assert app._displayed_save_receipt is None
    text = _details(app)
    assert TITLE not in text
    for label, run_id in entries:
        assert f"{label}\nRecord ID: {run_id}" in text
