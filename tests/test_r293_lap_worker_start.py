"""R293 source cases. Synchronous Thread.run, recorded callbacks, no native start."""
from pathlib import Path
from queue import Queue
from threading import Thread
from types import SimpleNamespace as NS
from unittest.mock import Mock, call

import pytest

from lapsim.ui import app as ui


KINDS = ("single", "ai_single", "comparison")
PRIUS, BASE = "prius_2026_le", "repository_baseline"
SETUP = ui.VehicleSetup(torque_request_fraction=0.8)
ASSUMPTIONS = (2.0, 1.4, 0.1)
SIGNATURE = ("original",)
A, B, OLD = "a" * 64, "b" * 64, "c" * 64


def _desktop(kind, monkeypatch):
    d = object.__new__(ui.LapSimDesktop)
    d._closed = d.run_in_progress = False
    d._owned_after_ids = set()
    d._result_generation = d._driver_live_update_serial = 0
    d._calculation_progress_mode = "idle"
    d.result_queue = Mock(wraps=Queue())
    d._save_run_record = Mock(side_effect=AssertionError("unexpected direct save"))
    d.pose_progress_queue = Queue()
    d.track = NS(length_m=100.0)
    d.course_spec = NS(synthetic=True, label="fixture")
    d._displayed_run_records = (("Lap result", OLD),)
    d._displayed_save_receipt = ui.RunSaveReceipt(OLD, "d" * 64, 7, Path("old.json"))
    d._evidence_window = Mock()
    d.saved_profiles = {}
    d.profile_id_to_display = {PRIUS: "Prius", BASE: "Base"}
    d.profile_display_to_id = {"Prius": PRIUS, "Base": BASE}
    d.entry_by_key = {"mass_kg": Mock(), "solver_step_m": Mock()}
    d.driver_values, d.driver_decision_values, d.output_values = {}, {}, {}
    d.ai_output_values = {
        key: Mock() for key in ("baseline", "candidate", "difference", "length")
    }
    d.ai_output_box = d.pose_ai_preview_button = d._latest_pose_run = None
    for name in (
        "root run_button compare_button profile_menu compare_a_menu compare_b_menu "
        "profile_var compare_a_var compare_b_var save_profile_button delete_profile_button "
        "course_menu import_course_button driving_mode_menu saved_runs_button "
        "pose_preview_button pose_save_button pose_load_button pose_scenario_menu "
        "pose_offset_entry ai_compare_button status_text ai_result_text ai_grid_check_text "
        "driver_note_var driver_decision_title driver_progress_var driver_run_label "
        "driver_play_button driver_progress _on_driving_mode_change _update_ai_grid_check_button "
        "_set_calculation_progress _clear_ai_grid_check _update_pose_ai_preview_availability "
        "_draw_plots _draw_driver_view _set_driver_replay_options _pause_driver_playback "
        "_set_driver_box_mode _switch_tab _show_result _activate_driver_playback "
        "_set_driver_run _show_comparison"
    ).split():
        setattr(d, name, Mock())
    d.profile_var.get.return_value = d.compare_a_var.get.return_value = "Prius"
    d.compare_b_var.get.return_value = "Base"
    d._read_run_inputs = Mock(return_value=(SETUP, 1.0, 0.8))
    d._read_run_settings = Mock(return_value=(0.8, 1.0))
    d._read_road_grip_multiplier = Mock(return_value=1.0)
    d._ai_mode_selected = Mock(return_value=kind == "ai_single")
    d._read_ai_assumptions = Mock(return_value=ASSUMPTIONS)
    d._read_ai_road = Mock(return_value=None)
    d._ai_grid_check_eligible = Mock(return_value=False)
    d._run_input_signature = Mock(return_value=SIGNATURE)
    monkeypatch.setattr(ui, "messagebox", Mock())
    return d


def _example(d, kind):
    """One terminal payload per worker. No model, file or save API calls."""
    result = NS(completed=True)
    other = NS(completed=True)
    if kind == "comparison":
        plans = ((PRIUS, "Prius", SETUP), (BASE, "Base", None))
        outcomes = (("Prius", result), ("Base", other))
        return (
            (plans, 1.0, 0.8, 1.0), (1.0, 0.8, outcomes, (A, B), d.track, 1.0),
            (("Car A", A), ("Car B", B)), None,
        )
    args = (PRIUS, "Prius", SETUP, 1.0, 0.8)
    if kind == "single":
        receipt = ui.RunSaveReceipt(A, "e" * 64, 9, Path("new.json"))
        return (
            (*args, 1.0), ("Prius", 1.0, result, A, d.track, 1.0, receipt),
            (("Lap result", A),), receipt,
        )
    plan = NS(
        baseline_track=d.track, max_abs_offset_m=0.1, source_vs_processed_length_fraction=0.0,
    )
    comparison = NS(
        baseline_time_s=1.0, candidate_time_s=1.2, baseline_diagnostic_time_s=None,
        candidate_diagnostic_time_s=None, rank_status="candidate_not_faster",
        selection_margin_s=0.02, baseline_path_audit=None, candidate_path_audit=None,
        baseline_run=result, candidate_run=other, candidate_track=d.track,
        candidate_strength=0.5, trials=(),
    )
    return (
        (*args, ASSUMPTIONS, 1.0, None),
        ("Prius", result, d.track, "centerline", plan, comparison, ASSUMPTIONS,
         A, 1.0, None, object(), 0.8),
        (("AI result", A),), None,
    )


class _StepThread(Thread):
    """Only the launch order is controlled. Never call Thread.start."""
    def run(self):
        self.entries += 1
        if self.phase == "claimed":
            # The installed wrapper has taken the claim. Defer the rest of run.
            self.finish = super().run
        else:
            super().run()

    def start(self):
        self.starts += 1
        if self.phase == "refuse":
            raise self.failure
        if self.phase == "pending":
            return
        self.run()
        if self.phase in ("claimed", "published"):
            raise self.failure


def _case(kind, phase, monkeypatch):
    d = _desktop(kind, monkeypatch)
    args, payload, records, receipt = _example(d, kind)
    error_type = OSError if phase == "construct" else RuntimeError
    c = NS(
        d=d, phase=phase, message=(kind, payload, None), records=records, receipt=receipt,
        previous=d._evidence_window, failure=error_type("worker startup"),
        threads=[], save_batch=Mock(), timers={}, issued=0,
    )
    c.click = d._start_comparison if kind == "comparison" else d._start_run

    def emit(*received):
        # A single marker covers the worker's whole save batch, including both cars.
        c.save_batch(*received)
        d.result_queue.put(c.message)

    for mode in KINDS:
        setattr(d, "_calculate_" + mode, Mock(side_effect=AssertionError("wrong worker")))
    setattr(d, "_calculate_" + kind, emit)
    c.request = call(target=emit, args=args, daemon=True)

    def construct(**kwargs):
        if c.phase == "construct":
            raise c.failure
        thread = _StepThread(**kwargs)
        thread.phase, thread.failure = c.phase, c.failure
        thread.starts = thread.entries = 0
        c.threads.append(thread)
        return thread

    c.factory = Mock(side_effect=construct)
    monkeypatch.setattr(ui, "threading", NS(Thread=c.factory))

    def after(delay, callback):
        c.issued += 1
        token = str(c.issued)
        c.timers[token] = (delay, callback)
        return token

    d.root.after.side_effect = after
    d._schedule_after(100, d._poll_result)
    c.click()
    assert c.factory.call_args_list == [c.request]
    assert c.issued == 1 and not d._displayed_run_records
    assert d._displayed_save_receipt is None and d._evidence_window is None
    c.previous.destroy.assert_called_once_with()
    _busy(c, True)
    return c


def _busy(c, expected):
    d = c.d
    assert d.run_in_progress is expected
    assert d._active_run_input_signature == (SIGNATURE if expected else None)
    for w in (d.run_button, d.compare_button, d.profile_menu, *d.entry_by_key.values()):
        w.configure.assert_called_with(state="disabled" if expected else "normal")
    d.pose_save_button.configure.assert_called_with(state="disabled")
    if expected:
        before = c.factory.call_count
        d._start_run()
        d._start_comparison()
        assert c.factory.call_count == before


def _poll(c):
    before = c.issued
    assert len(c.timers) == 1 and set(c.timers) == c.d._owned_after_ids
    _, (delay, callback) = c.timers.popitem()
    assert delay == 100
    callback()
    assert c.issued == before + 1 and len(c.timers) == 1
    assert set(c.timers) == c.d._owned_after_ids
    assert c.d.result_queue.empty()
    c.d._save_run_record.assert_not_called()


def _success(c, expected_puts):
    d = c.d
    assert c.save_batch.call_args_list == [call(*c.request.kwargs["args"])]
    assert d.result_queue.put.call_count == expected_puts
    assert d.result_queue.put.call_args == call(c.message)
    assert all(t.starts == 1 for t in c.threads)
    _poll(c)
    _busy(c, False)
    assert d._displayed_run_records == c.records and d._displayed_save_receipt is c.receipt
    d.saved_runs_button.configure.assert_called_with(state="normal")
    d._show_result.assert_called_once()
    assert d._set_calculation_progress.call_args.args[0] == "complete"
    for t in c.threads:
        t.run()
    _poll(c)
    assert c.factory.call_count == expected_puts and d.result_queue.put.call_count == expected_puts
    assert c.save_batch.call_count == 1 and d._result_generation == expected_puts
    assert sum(t.entries for t in c.threads) == 1


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("phase", ["construct", "refuse"])
def test_start_failure_requires_manual_retry(kind, phase, monkeypatch):
    c = _case(kind, phase, monkeypatch)
    d = c.d
    assert len(c.threads) == int(phase == "refuse")
    assert d.result_queue.put.call_args_list == [call((kind, None, c.failure))]
    ui.messagebox.showerror.assert_not_called()
    _poll(c)
    _busy(c, False)
    assert d._result_generation == 1 and not d._driver_stream_active
    assert not d._displayed_run_records and d._displayed_save_receipt is None
    d.saved_runs_button.configure.assert_called_with(state="disabled")
    d.status_text.set.assert_called_with("Calculation failed: worker startup")
    assert d._set_calculation_progress.call_args.args[0] == "stopped"
    ui.messagebox.showerror.assert_called_once_with(
        "Lap calculation failed", "worker startup", parent=d.root,
    )
    _poll(c)
    assert c.factory.call_count == 1 and d.result_queue.put.call_count == 1
    c.save_batch.assert_not_called()

    c.phase = "pending"
    c.click()
    _busy(c, True)
    assert c.factory.call_args_list == [c.request, c.request]
    if phase == "refuse":
        c.threads[0].run()  # The retired launch arrives while the retry is pending.
        assert c.threads[0].entries == 0
    c.save_batch.assert_not_called()
    assert d.result_queue.empty() and c.issued == 3
    c.threads[-1].run()
    _success(c, 2)
    ui.messagebox.showerror.assert_called_once()


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("phase", ["claimed", "published", "normal"])
def test_original_worker_keeps_ownership(kind, phase, monkeypatch):
    c = _case(kind, phase, monkeypatch)
    thread, = c.threads
    assert thread.entries == 1
    if phase == "claimed":
        assert c.d.result_queue.empty()
        c.d.result_queue.put.assert_not_called()
        c.save_batch.assert_not_called()
        _poll(c)
        _busy(c, True)
        thread.run()
        assert thread.entries == 1
        c.save_batch.assert_not_called()
        thread.finish()
    _success(c, 1)
    ui.messagebox.showerror.assert_not_called()


@pytest.mark.parametrize("kind", KINDS)
def test_changed_inputs_keep_existing_invalidation(kind, monkeypatch):
    c = _case(kind, "refuse", monkeypatch)
    d = c.d
    d._run_input_signature.return_value = ("changed",)
    _poll(c)
    _busy(c, False)
    assert d._result_generation == 1 and d._last_result is None
    assert d._displayed_run_records == () and d._displayed_save_receipt is None
    assert d._set_calculation_progress.call_args.args[0] == "idle"
    assert "Inputs changed" in d.status_text.set.call_args.args[0]
    ui.messagebox.showerror.assert_not_called()
    c.threads[0].run()
    assert c.threads[0].entries == 0
    _poll(c)
    c.save_batch.assert_not_called()
    assert c.factory.call_count == 1
    assert d.result_queue.put.call_args_list == [call((kind, None, c.failure))]
