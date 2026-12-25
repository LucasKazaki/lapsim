"""Receipt verification remains local, exact and independent of the displayed lap."""

from hashlib import sha256
import json
from pathlib import Path
from queue import Queue
from unittest.mock import Mock

import pytest

from lapsim import desktop
from lapsim.ui import app


@pytest.fixture
def receipt(tmp_path, monkeypatch):
    folder = tmp_path / "local runs"
    folder.mkdir()
    monkeypatch.setattr(app, "default_run_directory", lambda: folder)
    source = folder / ("d" * 64 + ".json")
    source.write_bytes(b"synthetic")
    fields = dict(
        run_id=source.stem, file_sha256=sha256(source.read_bytes()).hexdigest(),
        path=str(source), byte_count=source.stat().st_size,
    )
    return tmp_path / "receipt.json", fields


@pytest.mark.parametrize("change", [
    {"run_id": "../other"}, {"file_sha256": "A" * 64}, {"byte_count": True},
    {"byte_count": 0}, {"byte_count": 9.0}, {"unexpected": "field"},
    {"path": "somewhere-else.json"}, {"run_id": "0" * 64},
])
def test_invalid_receipt_cannot_select_a_file(receipt, monkeypatch, change):
    path, fields = receipt
    path.write_text(json.dumps(fields | change), encoding="utf-8")
    replay = Mock()
    monkeypatch.setattr(desktop, "_retained_lap_report", replay)
    with pytest.raises(ValueError):
        app._verify_local_receipt(path)
    replay.assert_not_called()


def test_duplicate_keys_are_rejected(receipt):
    path, fields = receipt
    path.write_text('{"byte_count":9,' + json.dumps(fields)[1:], encoding="utf-8")
    with pytest.raises(ValueError):
        app._verify_local_receipt(path)


@pytest.mark.parametrize("fault", ["size", "hash", "missing"])
def test_changed_run_refuses_before_solver(receipt, monkeypatch, fault):
    from lapsim.experiments import lap_replay

    path, fields = receipt
    path.write_text(json.dumps(fields), encoding="utf-8")
    source = Path(fields["path"])
    if fault == "missing":
        source.unlink()
    else:
        source.write_bytes(b"x" * (9 if fault == "hash" else 10))
    replay = Mock()
    monkeypatch.setattr(lap_replay, "_replay_loaded_lap", replay)
    assert app._verify_local_receipt(path).startswith("Replay failed")
    replay.assert_not_called()


def _window():
    window = object.__new__(app.LapSimDesktop)
    window.root = Mock()
    window._closed = window.run_in_progress = False
    window.result_queue = Queue()
    window._displayed_run_records = (("Lap result", "c" * 64),)
    window._evidence_window = Mock()
    window.status_text = Mock()
    window._set_busy = Mock(side_effect=lambda busy: setattr(window, "run_in_progress", busy))
    window._schedule_after = Mock()
    window._poll_live_progress = window._poll_pose_progress = Mock()
    return window


def test_cancel_and_late_close_do_not_launch(monkeypatch):
    window = _window()
    monkeypatch.setattr(app.filedialog, "askopenfilename", lambda **kwargs: "")
    window._verify_saved_lap()
    assert window._lap_job is None

    def closing(**kwargs):
        window._closed = True
        return "receipt.json"

    monkeypatch.setattr(app.filedialog, "askopenfilename", closing)
    window._verify_saved_lap()
    assert window._lap_job is None
    window._set_busy.assert_not_called()


def test_save_requires_fresh_destination_and_unchanged_selection(receipt, monkeypatch):
    path, fields = receipt
    window = _window()
    original = app.RunSaveReceipt(**(fields | {"path": Path(fields["path"])}))
    window._displayed_save_receipt = original
    window._displayed_run_records = (("Lap result", original.run_id),)
    owner = window._evidence_window
    guidance = Mock()
    monkeypatch.setattr(app.filedialog, "asksaveasfilename", lambda **kwargs: str(path))
    window._save_lap_receipt(owner, original, guidance)
    assert json.loads(path.read_bytes()) == fields
    path.write_bytes(b"unchanged")
    window._save_lap_receipt(owner, original, guidance)
    assert path.read_bytes() == b"unchanged"
    assert "unused" in guidance.configure.call_args.kwargs["text"]

    def stale(**kwargs):
        window._displayed_save_receipt = None
        return str(path.with_suffix(".other"))

    monkeypatch.setattr(app.filedialog, "asksaveasfilename", stale)
    window._save_lap_receipt(owner, original, guidance)
    assert not path.with_suffix(".other").exists()


def test_close_during_replay_and_failure_preserve_results(receipt, monkeypatch):
    path, _ = receipt
    path.write_bytes(b"bad")
    window = _window()
    prior = window._displayed_run_records
    monkeypatch.setattr(app.filedialog, "askopenfilename", lambda **kwargs: str(path))
    window._verify_saved_lap()
    job = window._lap_job
    assert job.kind == "verify_receipt"
    window._request_close()
    assert window.run_in_progress and not window._closed
    job.worker.join(timeout=5)
    assert not job.worker.is_alive()
    window._poll_result()
    assert window.status_text.set.call_args.args[0].startswith("Replay failed")
    assert window._displayed_run_records is prior
    assert window._lap_job is None and not window.run_in_progress
    window._schedule_after.assert_called_once()
