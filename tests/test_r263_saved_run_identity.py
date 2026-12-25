"""R263. Exercise the desktop evidence method and real record I/O in tmp_path."""
from hashlib import sha256
import json
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from lapsim.ui import app as ui


def _record(profile, planning=None):
    payload = {
        "schema_version": 1,
        "configuration": {"selected_profile_label": profile},
        "settings": {} if planning is None else {"path_planning": planning},
        "result": {"status": "completed"},
    }
    body = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return ui.RunRecord(sha256(body.encode("utf-8")).hexdigest(), body)


def _path(directory, record):
    return (directory / f"{record.run_id}.json").resolve()


def _put(directory, record, *, at=None):
    requested = record if at is None else at
    path = _path(directory, requested)
    record.save(path)
    # A substitution must pass the genuine loader before the UI is exercised.
    assert ui.RunRecord.load(path) == record
    if at is not None:
        assert record.run_id != requested.run_id


def _planning(base, trial, sibling):
    return {
        "mode": "experimental_racing_line",
        "baseline_record": {"run_id": base.run_id},
        "candidate_trials": [
            {"run_id": trial.run_id, "offset_strength": 0.5},
            {"run_id": sibling.run_id, "strategy": "grip_detour"},
        ],
    }


def _failure(label, record):
    return (
        f"{label}\nRecord ID: {record.run_id}\n"
        "Could not read saved run: Saved record ID does not match the requested ID"
    )


def _ok(directory, label, record):
    return ui._run_evidence_text(label, _path(directory, record), record.to_dict())


def _show(directory, entries, reads, formatted, *, links=()):
    refs = tuple((label, record.run_id) for label, record in entries)
    result, comparison = object(), object()
    desktop = SimpleNamespace(
        root=object(), run_in_progress=False, _evidence_window=None,
        _displayed_run_records=refs, _last_result=result, _comparison_results=comparison,
        _window_ai_grid_context=Mock(return_value=None),
        _theme_colors=Mock(return_value=("white", "black")),
    )
    with (
        patch.object(ui, "tk") as tk,
        patch.object(ui, "default_run_directory", return_value=directory),
        patch.object(ui.RunRecord, "load", wraps=ui.RunRecord.load) as load,
        patch.object(ui, "_run_evidence_text", wraps=ui._run_evidence_text) as render,
        patch.object(ui, "_linked_ai_run_references", wraps=ui._linked_ai_run_references) as expand,
    ):
        ui.LapSimDesktop._open_saved_run_details(desktop)
        insert = tk.Text.return_value.insert
        insert.assert_called_once()
        start, text = insert.call_args.args
        assert start == "1.0"
        assert desktop._evidence_window is tk.Toplevel.return_value
    assert desktop._displayed_run_records is refs
    assert desktop._last_result is result and desktop._comparison_results is comparison
    assert desktop.run_in_progress is False
    assert load.call_args_list == [call(_path(directory, record)) for record in reads]
    assert render.call_args_list == [
        call(label, _path(directory, record), record.to_dict()) for label, record in formatted
    ]
    assert expand.call_args_list == [call(plan) for plan in links]
    return text.split("\n\n")


def test_valid_b_at_a_reports_only_requested_identity(tmp_path):
    a, b = _record("A"), _record("B")
    _put(tmp_path, b, at=a)
    sections = _show(tmp_path, [("Lap result", a)], [a], [])
    assert sections == [_failure("Lap result", a)]


def test_compare_displays_b_once_under_car_b(tmp_path):
    a, b = _record("A"), _record("B")
    _put(tmp_path, b, at=a)
    _put(tmp_path, b)
    entries = [("Car A", a), ("Car B", b)]
    sections = _show(tmp_path, entries, [a, b], [("Car B", b)])
    assert sections == [_failure("Car A", a), _ok(tmp_path, "Car B", b)]


def test_wrong_ai_root_never_follows_its_links(tmp_path):
    base, trial, sibling = _record("base"), _record("trial"), _record("sibling")
    for item in (base, trial, sibling):
        _put(tmp_path, item)
    plan = _planning(base, trial, sibling)
    a, b = _record("A", plan), _record("B", plan)
    _put(tmp_path, b, at=a)
    sections = _show(tmp_path, [("AI result", a)], [a], [])
    assert sections == [_failure("AI result", a)]


def test_wrong_trial_keeps_readable_ai_sibling(tmp_path):
    base, trial, sibling = _record("base"), _record("trial"), _record("sibling")
    plan = _planning(base, trial, sibling)
    root = _record("winner", plan)
    for item in (root, base, sibling):
        _put(tmp_path, item)
    _put(tmp_path, sibling, at=trial)
    valid = [("AI result", root), ("Geometric baseline", base), ("Grip-aware detour", sibling)]
    sections = _show(tmp_path, valid[:1], [root, base, trial, sibling], valid, links=[plan])
    assert sections == [
        _ok(tmp_path, "AI result", root),
        _ok(tmp_path, "Geometric baseline", base),
        _failure("AI offset 0.5×", trial),
        _ok(tmp_path, "Grip-aware detour", sibling),
    ]


def test_matching_keeps_full_details_and_arbitrary_export_name(tmp_path):
    a = _record("A")
    _put(tmp_path, a)
    exported = a.save(tmp_path / "chosen-name.json")
    assert ui.RunRecord.load(exported) == a
    entries = [("Lap result", a)]
    sections = _show(tmp_path, entries, [a], entries)
    assert sections == [_ok(tmp_path, "Lap result", a)]
    assert "Profile: A" in sections[0].splitlines()


def test_duplicate_requested_ids_are_read_once_even_on_mismatch(tmp_path):
    a, b = _record("A"), _record("B")
    _put(tmp_path, b, at=a)
    _put(tmp_path, b)
    entries = [("Car A", a), ("A again", a), ("Car B", b), ("B again", b)]
    sections = _show(tmp_path, entries, [a, b], [("Car B", b)])
    assert sections == [_failure("Car A", a), _ok(tmp_path, "Car B", b)]


def test_unreadable_record_keeps_readable_sibling(tmp_path):
    a, b = _record("A"), _record("B")
    _put(tmp_path, b)
    assert not _path(tmp_path, a).exists()
    entries = [("Car A", a), ("Car B", b)]
    first, second = _show(tmp_path, entries, [a, b], [("Car B", b)])
    assert first.startswith(f"Car A\nRecord ID: {a.run_id}\nCould not read saved run: ")
    assert "Profile:" not in first
    assert second == _ok(tmp_path, "Car B", b)
