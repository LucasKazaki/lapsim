"""R337. Manual Tk ticks and worker phases, with temporary files for Garage and lab drafts."""
import json
from pathlib import Path
from threading import Lock
from types import SimpleNamespace as NS
from unittest.mock import MagicMock, Mock

import pytest

from lapsim.ui import app as ui
from lapsim.ui import centerline_setup
from lapsim.ui import dynamics_lab as full
from lapsim.ui import lab_draft
from test_r257_desktop_profile_precision import Var, _file_snapshot, _interrupted_copy
from test_r293_lap_worker_start import _desktop
from test_r318_lap_close import _launch


def _idle(monkeypatch):
    d = _desktop("single", monkeypatch)
    timers = {}

    def after(delay, callback):
        assert delay == 100 and not timers and not d._closed
        key = object()
        timers[key] = callback
        return key

    def tick():
        assert len(timers) == 1 and set(timers) == d._owned_after_ids
        _, callback = timers.popitem()
        callback()
        assert len(timers) == int(not d._closed)
        assert set(timers) == d._owned_after_ids

    def destroy():
        assert not d._dynamics_labs and not d._closed
        d._request_close()  # Reentry during root destruction.
        d._on_root_destroy(NS(widget=d.root))

    d.root.after.side_effect = after
    d.root.after_cancel.side_effect = timers.pop
    d.root.tk.call.return_value = ()
    d.root.destroy.side_effect = destroy
    d._schedule_after(100, d._poll_result)
    return NS(d=d, timers=timers, tick=tick)


def _labs(monkeypatch, d):
    """Use Full's real begin, claim, save path, poll, presentation and close methods."""
    b = NS(labs=[], workers=[], saves=[], invalid=False, fail_save=False)
    d.is_dark = Mock()
    d.is_dark.get.return_value = False

    class Worker:
        def __init__(self, *, target, daemon):
            self.publish = target
            self.live = False
            b.workers.append(self)

        def start(self):
            self.live = True

        def is_alive(self):
            return self.live

        def join(self, *args, **kwargs):
            pytest.fail("Tk must not join a comparison")

    def init(lab, parent, *, dark):
        assert parent is d.root and dark is False
        b.labs.append(lab)
        lab._closed = lab._close_requested = False
        lab._comparison = lab.canvas = lab.settings = lab.runs = None
        lab.status, lab.run_button, lab.cancel_button = Mock(), Mock(), Mock()
        lab.status.get.side_effect = lambda: (
            lab.status.set.call_args.args[0] if lab.status.set.called else "Ready"
        )
        lab.time_scale, lab.time_index, lab.metric_values = Mock(), Mock(), {}
        lab._draw_results = Mock()
        lab._read_settings = Mock(return_value=NS(
            config=object(), environment=object(), controls=lambda name: name,
            step_count=1, output_step_s=0.01, equal_total_required=True,
        ))
        timers = {}

        def after(delay, callback):
            assert delay == 100 and not timers and not lab._closed
            key = object()
            timers[key] = callback
            return key

        def tick():
            assert len(timers) == 1
            timers.pop(lab._poll_id)()
            assert len(timers) == int(not lab._closed)

        def destroy():
            assert lab._comparison is None and not lab._closed
            if d._root_close is not None:
                d._request_close()  # Reentry during child teardown.
            lab._on_destroy(NS(widget=lab.window))

        lab.window = NS(
            after=after, after_cancel=timers.pop, destroy=Mock(side_effect=destroy),
        )
        lab._poll_id = after(100, lab._poll_result)
        lab.tick = tick
        lab.close = Mock(wraps=lab.close)

    def pair(settings, *, progress):
        run = NS(states=[NS(yaw_rate_rad_s=0.0)], road_valid=not b.invalid,
                 invalid_road_queries=int(b.invalid),
                 evaluations=[NS(energy_balance_residual_w=0.0)])
        return run, run

    def capture(**kwargs):
        def save(path, *, exclusive, before_commit, after_commit):
            before_commit()
            b.saves.append(path)
            if b.fail_save:
                raise OSError("lab disk full")
            after_commit()

        return NS(run_id=f"{len(b.saves) + 1:064x}", save=save)

    def open_lab(*, busy=True):
        d._open_dynamics_lab()
        lab = b.labs[-1]
        assert lab in d._dynamics_labs
        if busy:
            lab._start_run()
            assert lab._comparison.worker is b.workers[-1]
        return lab

    b.open = open_lab
    monkeypatch.setattr(full.DynamicsLab, "__init__", init)
    monkeypatch.setattr(full, "threading", NS(Thread=Worker, Lock=Lock))
    monkeypatch.setattr(full, "run_maneuver_pair", pair)
    monkeypatch.setattr(full, "capture_dynamics_comparison", capture)
    monkeypatch.setattr(full, "default_dynamics_run_directory", lambda: Path("dry"))
    monkeypatch.setattr(full, "messagebox", Mock())
    return b


def _repeat(d, b):
    count = len(b.labs)
    job = d._lap_job
    d._request_close()
    d._open_dynamics_lab()
    d._start_run()
    d._start_comparison()
    d._start_ai_grid_check()
    d._start_pose_preview()
    d._save_pose_record()
    d._load_pose_record()
    assert len(b.labs) == count and d._lap_job is job
    d.root.destroy.assert_not_called()


def test_no_labs_close_once(monkeypatch):
    c = _idle(monkeypatch)
    c.d._request_close()
    c.d._request_close()
    assert c.d._closed and not c.timers
    c.d.root.destroy.assert_called_once_with()


def test_multiple_labs_and_previously_closed_window(monkeypatch):
    c = _idle(monkeypatch)
    d = c.d
    b = _labs(monkeypatch, d)
    old = b.open(busy=False)
    old.close()
    first, idle, second = b.open(), b.open(busy=False), b.open()
    a, z = b.workers
    d._request_close()
    _repeat(d, b)
    old.close.assert_called_once_with()
    for lab in old, idle:
        lab.window.destroy.assert_called_once_with()
    assert d._dynamics_labs == (first, second)
    for lab in first, second:
        assert lab._close_requested
        lab.close.assert_called_once_with()
        lab._start_run()
    assert len(b.workers) == 2
    a.publish()
    a.publish()
    first.tick()
    z.publish()
    z.live = False
    second.tick()
    c.tick()
    _repeat(d, b)
    assert second._closed and not first._closed and d._dynamics_labs == (first,)
    assert len(set(b.saves)) == len(b.saves) == 2
    a.live = False
    first.tick()
    d.root.destroy.assert_not_called()
    c.tick()
    assert d._closed and not c.timers
    d.root.destroy.assert_called_once_with()
    for lab in first, second:
        lab.window.destroy.assert_called_once_with()
        lab._draw_results.assert_called_once_with(immediate=True)


@pytest.mark.parametrize("fault", ["missing", "token", "settings", "lost-window"])
def test_unresolved_lab_blocks_root(monkeypatch, fault):
    c = _idle(monkeypatch)
    b = _labs(monkeypatch, c.d)
    lab = b.open()
    job = lab._comparison
    c.d._request_close()
    job.worker.live = False
    if fault == "token":
        job._terminal = (object(), (job.settings, None, "foreign", None))
    if fault == "settings":
        job._terminal = (job._token, (object(), None, "wrong", None))
    lab.tick()
    assert "outcome unknown" in lab.status.set.call_args.args[0]
    if fault == "lost-window":
        lab._on_destroy(NS(widget=lab.window))
    for _ in range(3):
        c.tick()
        _repeat(c.d, b)
    assert c.d._dynamics_labs == (lab,) and lab._comparison is job
    assert not b.saves and len(b.workers) == 1
    lab.close.assert_called_once_with()
    lab.window.destroy.assert_not_called()


@pytest.mark.parametrize("first", ["desktop", "lab"])
def test_simultaneous_saves_wait_for_both_owners(monkeypatch, first):
    c = _launch(monkeypatch)
    d = c.d
    b = _labs(monkeypatch, d)
    lab = b.open()
    worker, = b.workers
    d._request_close()
    _repeat(d, b)
    lab.close.assert_not_called()
    c.worker.publish()
    c.worker.publish()
    worker.publish()
    worker.publish()
    c.tick()
    lab.tick()
    lab.close.assert_not_called()
    d.root.destroy.assert_not_called()
    if first == "lab":
        worker.live = False
        lab.tick()
        assert lab._comparison is None and not lab._closed
    c.worker.live = False
    c.tick()
    if first == "desktop":
        assert d._lap_job is None and lab._close_requested
        _repeat(d, b)
        c.tick()
        d.root.destroy.assert_not_called()
        worker.live = False
        lab.tick()
        c.tick()
    assert len(b.saves) == len(b.workers) == len(c.threads) == 1
    d._save_run_record.assert_called_once()
    ui.messagebox.askyesno.assert_called_once()
    lab.window.destroy.assert_called_once_with()
    d.root.destroy.assert_called_once_with()
    assert d._closed and not c.timers


def test_stay_open_keeps_every_lab_and_result(monkeypatch):
    c = _launch(monkeypatch)
    d = c.d
    b = _labs(monkeypatch, d)
    busy, idle = b.open(), b.open(busy=False)

    def stay(*args, **kwargs):
        _repeat(d, b)
        c.worker.publish()
        c.worker.live = False
        c.tick()
        assert d.result_queue.qsize() == 1
        return False

    ui.messagebox.askyesno.side_effect = stay
    d._request_close()
    c.tick()
    assert d._displayed_save_receipt is c.receipt and d._root_close is None
    for lab in busy, idle:
        lab.close.assert_not_called()
    d.root.destroy.assert_not_called()
    d._save_run_record.assert_called_once()
    ui.messagebox.askyesno.assert_called_once()


@pytest.mark.parametrize("fault", ["save", "missing", "silent", "stale", "incomplete"])
def test_desktop_refusal_precedes_child_close(monkeypatch, fault):
    c = _launch(monkeypatch, fault=fault)
    d = c.d
    b = _labs(monkeypatch, d)
    lab = b.open()
    if fault == "incomplete":
        c.result.completed = False
    d._request_close()
    if fault == "stale":
        d._run_input_signature.return_value = ("changed",)
    ui.messagebox.showerror.side_effect = lambda *a, **kw: _repeat(d, b)
    c.worker.publish()
    c.worker.live = False
    c.tick()
    c.tick()
    ui.messagebox.showerror.assert_called_once()
    assert d._root_close is None and not d.run_in_progress
    assert len(c.threads) == 1 and d._save_run_record.call_count == int(fault != "silent")
    lab.close.assert_not_called()
    d.root.destroy.assert_not_called()


@pytest.mark.parametrize("outcome", ["save-error", "invalid-road"])
def test_child_dialog_retains_ownership(monkeypatch, outcome):
    c = _idle(monkeypatch)
    b = _labs(monkeypatch, c.d)
    b.invalid = outcome == "invalid-road"
    b.fail_save = outcome == "save-error"
    lab = b.open()
    worker, = b.workers
    c.d._request_close()
    worker.publish()
    worker.live = False

    def nested(title, detail, *, parent):
        assert parent is lab.window and lab._comparison is not None
        assert ("A/B ranking withheld" if b.invalid else "lab disk full") in detail
        lab._start_run()
        lab._poll_result()
        _repeat(c.d, b)
        c.tick()
        c.d.root.destroy.assert_not_called()

    dialog = full.messagebox.showwarning if b.invalid else full.messagebox.showerror
    dialog.side_effect = nested
    lab.tick()
    dialog.assert_called_once()
    assert lab._closed and len(b.workers) == len(b.saves) == 1
    c.tick()
    c.d.root.destroy.assert_called_once_with()


def test_close_in_lab_constructor_cannot_bypass_registration(monkeypatch):
    c = _idle(monkeypatch)
    b = _labs(monkeypatch, c.d)
    original = full.DynamicsLab.__init__

    def nested(lab, *args, **kwargs):
        _repeat(c.d, b)
        original(lab, *args, **kwargs)

    monkeypatch.setattr(full.DynamicsLab, "__init__", nested)
    lab = b.open(busy=False)
    assert c.d._dynamics_labs == (lab,)
    c.d._request_close()
    lab.window.destroy.assert_called_once_with()
    c.d.root.destroy.assert_called_once_with()


def test_busy_nonlap_cannot_be_mistaken_for_idle(monkeypatch):
    c = _idle(monkeypatch)
    b = _labs(monkeypatch, c.d)
    lab = b.open(busy=False)
    c.d.run_in_progress = True
    c.d._request_close()
    c.d.root.destroy.assert_not_called()
    lab.close.assert_not_called()
    assert c.d._root_close is None
    c.d.run_in_progress = False
    c.d._request_close()
    lab.window.destroy.assert_called_once_with()
    c.d.root.destroy.assert_called_once_with()


@pytest.mark.parametrize("path", ["idle", "saved"])
@pytest.mark.parametrize("stage", ["callback", "image", "destroy"])
def test_retry_only_failed_lab(monkeypatch, path, stage):
    c = _launch(monkeypatch) if path == "saved" else _idle(monkeypatch)
    d = c.d
    d._saved_lap_complete = Mock(wraps=d._saved_lap_complete)
    b = _labs(monkeypatch, d)
    failed, later, active = b.open(busy=False), b.open(busy=False), b.open()
    worker, = b.workers
    destroy = failed.window.destroy.side_effect

    def teardown(*args):
        _repeat(d, b)  # A nested close cannot start a second pass.
        if attempt.call_count == 1:
            failed._start_run()
            later._start_run()
            raise ui.tk.TclError("teardown interrupted")
        if stage == "destroy":
            destroy()

    attempt = Mock(side_effect=teardown)
    if stage == "destroy":
        failed.window.destroy = attempt
    else:
        failed.canvas = NS(
            get_tk_widget=lambda: NS(after_cancel=attempt),
            _idle_draw_id="draw" if stage == "callback" else None,
            _tkphoto=NS(name="plot", tk=NS(call=attempt)) if stage == "image" else None,
        )

    d._request_close()
    if path == "saved":
        failed.close.assert_not_called()
        c.worker.publish()
        c.worker.live = False
        c.tick()
        assert d._lap_job is None and d._has_retired_lap and d.run_in_progress
        assert d.result_queue.empty()
    assert d._root_close == "waiting" and d._failed_lab_closes() == (failed,)
    assert d._dynamics_labs == (failed, active)
    assert "Close LapSim again to retry" in d.status_text.set.call_args.args[0]
    assert later._closed and active._close_requested
    assert len(c.timers) == 1 and set(c.timers) == d._owned_after_ids
    for lab in failed, later, active:
        lab.close.assert_called_once_with()
    d._open_dynamics_lab()
    d._start_run()
    failed._start_run()
    assert len(b.labs) == 3 and len(b.workers) == 1
    worker.publish()
    worker.publish()
    active.tick()
    for _ in range(2):
        c.tick()
    failed.close.assert_called_once_with()
    assert attempt.call_count == 1 and active._comparison is not None
    d.root.destroy.assert_not_called()

    d._request_close()
    d._request_close()
    assert d._lab_close_retry == (failed,) and len(c.timers) == 1
    c.tick()
    assert not d._lab_close_retry
    assert failed._closed and failed.close.call_count == attempt.call_count == 2
    assert not d._failed_lab_closes() and d._dynamics_labs == (active,)
    assert len(c.timers) == 1 and set(c.timers) == d._owned_after_ids
    _repeat(d, b)
    c.tick()
    later.close.assert_called_once_with()
    active.close.assert_called_once_with()
    assert active._comparison is not None and not active._closed
    d.root.destroy.assert_not_called()
    worker.live = False
    active.tick()
    c.tick()
    d._request_close()
    d.root.destroy.assert_called_once_with()
    assert d._closed and not c.timers and not d._owned_after_ids
    assert failed.close.call_count == 2 and len(b.workers) == len(b.saves) == 1
    expected = int(path == "saved")
    assert d._saved_lap_complete.call_count == d._save_run_record.call_count == expected
    assert ui.messagebox.askyesno.call_count == expected
    if path == "saved":
        assert len(c.threads) == ui.run_one_lap.call_count == d.result_queue.put.call_count == 1


def test_deferred_teardown_failure_requires_an_explicit_retry(monkeypatch):
    c = _idle(monkeypatch)
    d = c.d
    b = _labs(monkeypatch, d)
    first, deferred, sibling = b.open(busy=False), b.open(), b.open()
    for lab in first, deferred:
        lab._cancel_canvas_callbacks = Mock(side_effect=[ui.tk.TclError("teardown"), None])
    d._request_close()
    assert d._failed_lab_closes() == (first,)
    for worker in b.workers:
        worker.publish()
        worker.live = False
    # Full's finalizer re-arms its own poll after the window fails to close.
    with pytest.raises(ui.tk.TclError, match="teardown"):
        deferred.tick()
    assert deferred._comparison is None and deferred._poll_id is not None
    sibling.tick()  # Its nested close request must not resubmit the first failure.
    first.close.assert_called_once_with()
    assert not d._lab_close_retry
    assert sibling._closed and sibling.close.call_count == 2
    c.tick()
    assert d._failed_lab_closes() == (first, deferred)
    deferred.tick()
    c.tick()
    assert deferred.close.call_count == 2 and first.close.call_count == 1
    d.root.destroy.assert_not_called()
    d._request_close()
    assert d._lab_close_retry == (first, deferred)
    first.close()  # The operator closed this child before the retry tick.
    c.tick()
    assert first.close.call_count == 2 and deferred.close.call_count == 3
    assert all(lab._closed for lab in b.labs)
    assert len(b.saves) == len(b.workers) == 2
    assert not c.timers and not d._owned_after_ids
    d.root.destroy.assert_called_once_with()


def test_second_failure_waits_for_another_close(monkeypatch):
    c = _idle(monkeypatch)
    d = c.d
    b = _labs(monkeypatch, d)
    first, second = b.open(busy=False), b.open(busy=False)
    first._cancel_canvas_callbacks = Mock(side_effect=[
        ui.tk.TclError("first attempt"), ui.tk.TclError("retry"), None,
    ])
    second._cancel_canvas_callbacks = Mock(side_effect=[ui.tk.TclError("busy"), None])
    d._request_close()
    assert d._failed_lab_closes() == (first, second)
    d._request_close()
    c.tick()
    assert second._closed and d._failed_lab_closes() == (first,)
    assert not d._lab_close_retry and d._root_close == "waiting"
    for _ in range(2):
        c.tick()
    assert first.close.call_count == second.close.call_count == 2
    d.root.destroy.assert_not_called()
    d._request_close()
    assert d._lab_close_retry == (first,)
    c.tick()
    assert first.close.call_count == 3 and second.close.call_count == 2
    assert d._closed and not c.timers and not b.workers and not b.saves
    d.root.destroy.assert_called_once_with()


@pytest.mark.parametrize("path", ["idle", "saved"])
@pytest.mark.parametrize("teardown", ["ok", "fail"])
def test_nested_sibling_completion_blocks_relaunch(monkeypatch, path, teardown):
    c = _launch(monkeypatch) if path == "saved" else _idle(monkeypatch)
    d = c.d
    b = _labs(monkeypatch, d)
    first, active, last = b.open(busy=False), b.open(), b.open(busy=False)
    worker, = b.workers
    owner = active._comparison
    worker.publish()
    worker.live = False
    assert owner.result[0] is owner.settings and active._comparison is owner
    assert not worker.is_alive() and len(b.saves) == 1
    events = []

    def observe_destroy(window, label):
        destroy = window.destroy.side_effect

        def observed():
            destroy()
            events.append(label)

        window.destroy.side_effect = observed

    for lab, label in ((first, "first"), (active, "active"), (last, "last")):
        observe_destroy(lab.window, label)
    observe_destroy(d.root, "root")
    present = active._present_comparison

    def presentation(job):
        events.append(("present", job is owner, active._comparison is owner))
        present(job)

    def release():
        events.append("release")
        if teardown == "fail" and active._cancel_canvas_callbacks.call_count == 1:
            raise ui.tk.TclError("deferred teardown failed")

    def finish_sibling():
        # Observe here and assert after the desktop's close exception boundary.
        events.append(("intent", tuple(lab._close_requested for lab in b.labs)))
        try:
            active.tick()
        except ui.tk.TclError as error:
            events.append(str(error))
        events.append(("relaunch", active._comparison is None, active._closed))
        active._start_run()
        events.append(("returned", len(b.workers), len(b.saves), d.root.destroy.call_count))

    active._present_comparison = presentation
    active._cancel_canvas_callbacks = Mock(side_effect=release)
    active._start_run = Mock(wraps=active._start_run)
    first._cancel_canvas_callbacks = Mock(side_effect=finish_sibling)
    d._saved_lap_complete = Mock(wraps=d._saved_lap_complete)
    d._request_close()
    if path == "saved":
        assert not events
        c.worker.publish()
        c.worker.live = False
        c.tick()
        assert d._has_retired_lap and d._lap_job is None and d.result_queue.empty()

    failed = teardown == "fail"
    expected = [
        ("intent", (True, True, True)), ("present", True, True), "release",
        "deferred teardown failed" if failed else "active",
        ("relaunch", True, not failed), ("returned", 1, 1, 0), "first", "last",
    ]
    active._start_run.assert_called_once_with()
    active._read_settings.assert_called_once_with()
    active.run_button.configure.assert_called_once_with(state="disabled")
    active._draw_results.assert_called_once_with(immediate=True)
    active.close.assert_called_once_with()
    assert active._comparison is None and not d._lab_close_retry
    if failed:
        assert events == expected and active._poll_id is not None
        assert d._dynamics_labs == d._failed_lab_closes() == (active,)
        assert d._root_close == "waiting" and d.run_in_progress == (path == "saved")
        assert "Close LapSim again to retry" in d.status_text.set.call_args.args[0]
        active.tick()
        c.tick()
        c.tick()
        assert events == expected and len(c.timers) == 1
        active.close.assert_called_once_with()
        active.window.destroy.assert_not_called()
        d.root.destroy.assert_not_called()
        d._request_close()
        d._request_close()
        assert d._lab_close_retry == (active,) and len(c.timers) == 1
        c.tick()
        expected.extend(["release", "active"])
    assert events == expected + ["root"]
    assert first.close.call_count == last.close.call_count == 1
    assert active.close.call_count == active._cancel_canvas_callbacks.call_count == 1 + int(failed)
    for lab in first, active, last:
        assert lab._closed and lab._comparison is None and lab._poll_id is None
        lab.window.destroy.assert_called_once_with()
    assert b.workers == [worker] and len(b.saves) == 1
    count = int(path == "saved")
    assert d._saved_lap_complete.call_count == d._save_run_record.call_count == count
    assert ui.messagebox.askyesno.call_count == count
    if path == "saved":
        assert len(c.threads) == ui.run_one_lap.call_count == d.result_queue.put.call_count == 1
    assert d._closed and not d._dynamics_labs and not d._lab_close_retry
    assert not c.timers and not d._owned_after_ids
    d.root.destroy.assert_called_once_with()


def test_root_close_during_child_finalizer_does_not_reenter(monkeypatch):
    c = _idle(monkeypatch)
    d = c.d
    b = _labs(monkeypatch, d)
    lab = b.open()
    worker, = b.workers
    lab.close()
    worker.publish()
    worker.live = False
    # Full has cleared its owner but is still inside the poll's deferred close.
    lab._cancel_canvas_callbacks = Mock(side_effect=d._request_close)
    lab.tick()
    assert lab._closed and lab._comparison is None and lab._poll_id is None
    assert lab.close.call_count == 2 and len(b.workers) == len(b.saves) == 1
    lab._cancel_canvas_callbacks.assert_called_once_with()
    lab.window.destroy.assert_called_once_with()
    assert not d._lab_close_retry and len(c.timers) == 1
    d.root.destroy.assert_not_called()
    c.tick()
    assert d._closed and not c.timers
    d.root.destroy.assert_called_once_with()


def _with_edits(lab, decision="cancel"):
    raw = {"config.mass_kg": "325.00", "equal_total": True}
    lab._draft_baseline = {**raw, "config.mass_kg": "300"}
    lab._draft_fields = Mock(side_effect=raw.copy)
    lab._ask_draft = Mock(return_value=decision)
    return raw


@pytest.mark.parametrize("saved_lap", [False, True])
@pytest.mark.parametrize("active", [False, True])
def test_cancel_desktop_before_discarding_any_edits(monkeypatch, saved_lap, active):
    c = _launch(monkeypatch) if saved_lap else _idle(monkeypatch)
    d = c.d
    d.progress_queue = ui.queue.Queue()
    d.root.after_cancel.side_effect = c.timers.pop
    b = _labs(monkeypatch, d)
    first = b.open(busy=False)
    _with_edits(first, "discard")
    other = b.open(busy=active)
    raw = _with_edits(other)
    d._request_close()
    if saved_lap:
        c.worker.publish()
        c.worker.live = False
        c.tick()
    if active:
        assert d._root_close == "waiting" and other._close_requested
        assert not first._ask_draft.called and not first._closed
        worker, = b.workers
        worker.publish()
        worker.live = False
        other.tick()
        c.tick()
    assert d._root_close is None and not d._closed and not d.run_in_progress
    assert not first._closed and not other._closed
    assert not first._close_requested and not other._close_requested
    first._ask_draft.assert_called_once()
    other._ask_draft.assert_called_once()
    assert raw["config.mass_kg"] == "325.00" and len(c.timers) == 1
    if saved_lap:
        assert d._displayed_save_receipt is c.receipt
        d._save_run_record.assert_called_once()
    c.tick()
    other._ask_draft.return_value = "discard"
    d._request_close()
    assert first._ask_draft.call_count == 2 and d._closed and not c.timers
    assert len(b.workers) == int(active)


def test_draft_save_failure_or_late_edit_keeps_all_labs(monkeypatch):
    from lapsim.ui import lab_draft

    c = _idle(monkeypatch)
    b = _labs(monkeypatch, c.d)
    first, later = b.open(busy=False), b.open(busy=False)
    raw = _with_edits(first, "discard")
    _with_edits(later, "save")
    save = Mock(side_effect=OSError("Disk full"))
    monkeypatch.setattr(lab_draft, "save_draft", save)
    c.d._request_close()
    assert not c.d._closed and not first._closed and not later._closed
    assert c.d._root_close is None and len(c.timers) == 1
    save.assert_called_once()
    full.messagebox.showerror.assert_called_once()

    def changed():
        raw["config.mass_kg"] = "-"
        return "discard"

    later._ask_draft.side_effect = changed
    c.d._request_close()
    assert not first._closed and not later._closed and c.d._root_close is None
    assert len(c.timers) == 1 and not b.workers


def test_deferred_lab_close_cancel_restores_controls(monkeypatch):
    c = _idle(monkeypatch)
    b = _labs(monkeypatch, c.d)
    lab = b.open()
    _with_edits(lab)
    worker, = b.workers
    assert lab._comparison.request_cancel()
    lab.close()
    assert lab._close_requested
    worker.publish()
    worker.live = False
    lab.tick()
    assert not lab._closed and not lab._close_requested
    assert lab._comparison is None and not b.saves
    lab.run_button.configure.assert_called_with(state="normal")
    lab._ask_draft.assert_called_once()
    lab._start_run()
    assert len(b.workers) == 2


@pytest.mark.parametrize("saved_lap", [False, True])
def test_cancel_edit_after_root_teardown_failed(monkeypatch, saved_lap):
    c = _launch(monkeypatch) if saved_lap else _idle(monkeypatch)
    d = c.d
    d.progress_queue = ui.queue.Queue()
    d.root.after_cancel.side_effect = c.timers.pop
    b = _labs(monkeypatch, d)
    lab = b.open(busy=False)
    raw = _with_edits(lab, "discard")
    destroy = lab.window.destroy.side_effect
    lab.window.destroy.side_effect = ui.tk.TclError("teardown interrupted")
    d._request_close()
    if saved_lap:
        c.worker.publish()
        c.worker.live = False
        c.tick()
    assert d._root_close == "waiting" and d._failed_lab_closes() == (lab,)
    raw["config.mass_kg"] = "326"
    lab._ask_draft.return_value = "cancel"
    lab.window.destroy.side_effect = destroy
    d._request_close()
    c.tick()
    assert lab._ask_draft.call_count == 2
    assert not lab._closed and not lab._close_requested and d._root_close is None
    assert not d.run_in_progress and len(c.timers) == 1
    if saved_lap:
        assert d._displayed_save_receipt is c.receipt
        d._save_run_record.assert_called_once()
    lab._ask_draft.return_value = "discard"
    d._request_close()
    assert lab._closed and d._closed and not c.timers


def test_nested_history_verify_cannot_claim_lab_during_close_prompt(monkeypatch):
    c = _idle(monkeypatch)
    b = _labs(monkeypatch, c.d)
    lab = b.open(busy=False)
    _with_edits(lab)
    lab._history = Mock(choosing=False)
    lab._history.window.winfo_exists.return_value = True

    def nested():
        lab._verify_history("a" * 64)
        lab._start_run()
        return "discard"

    lab._ask_draft.side_effect = nested
    lab.close()
    assert lab._closed and lab._comparison is None and not b.workers


def test_new_edits_after_local_teardown_failure_need_fresh_consent(monkeypatch):
    c = _idle(monkeypatch)
    b = _labs(monkeypatch, c.d)
    lab = b.open(busy=False)
    raw = _with_edits(lab, "discard")
    destroy = lab.window.destroy.side_effect
    lab.window.destroy.side_effect = ui.tk.TclError("interrupted")
    with pytest.raises(ui.tk.TclError):
        lab.close()
    lab.window.destroy.side_effect = destroy
    raw["config.mass_kg"] = "301"
    lab._ask_draft.return_value = "cancel"
    lab.close()
    assert not lab._closed and lab._ask_draft.call_count == 2 and not lab._close_requested
    lab._ask_draft.return_value = "discard"
    lab.close()
    assert lab._closed and not b.workers


def test_failed_deferred_lab_close_restores_compare_and_history(monkeypatch):
    c = _idle(monkeypatch)
    b = _labs(monkeypatch, c.d)
    lab = b.open()
    worker, = b.workers
    lab.history_button = Mock()
    lab.close()
    lab.window.destroy.side_effect = ui.tk.TclError("interrupted")
    worker.publish()
    worker.live = False
    with pytest.raises(ui.tk.TclError, match="interrupted"):
        lab.tick()
    assert lab._comparison is None and not lab._closed and not lab._close_requested
    lab.run_button.configure.assert_called_with(state="normal")
    lab.cancel_button.grid_remove.assert_called_once()
    lab.run_button.grid.assert_called_once()
    lab.history_button.configure.assert_called_once_with(state="normal")
    lab.tick()
    assert len(b.workers) == len(b.saves) == 1


def _garage(c, monkeypatch, tmp_path):
    """Exercise actual Garage and draft persistence with scripted dialog answers."""
    d = c.d
    monkeypatch.setattr(lab_draft, "default_draft_directory", lambda: tmp_path / "drafts")
    d.root.after_cancel.side_effect = c.timers.pop
    d.profile_store = ui.ProfileStore(tmp_path / "profiles.json")
    d.builtin_profiles = {
        "prius_2026_le": NS(name="Prius", profile_id="prius_2026_le", available=True)
    }
    d.profile_menu, d.compare_a_menu, d.compare_b_menu = MagicMock(), MagicMock(), MagicMock()
    d.profile_var = Var("Built-in: Prius")
    d._set_profile_menus(())
    d.inputs = {key: Var(value) for key, value in ui._editable_car_text(ui.VehicleSetup()).items()}
    d._car_baseline = d._car_text()
    d.inputs["peak_power_kw"].set("144.665775168123")
    d._confirm_profile_switch = Mock(return_value=("save", "Edited"))
    return d


def _still_open(c, lab):
    d = c.d
    assert d._root_close is None and not d._closed and not d._switching_profile
    assert not d.run_in_progress and len(c.timers) == 1
    assert not lab._closed and not lab._root_review and not lab._close_requested
    assert lab._approved_draft is None
    lab.run_button.configure.assert_called_with(state="normal")
    d.root.destroy.assert_not_called()


@pytest.mark.parametrize("finish", [False, True], ids=["idle", "finish-and-save"])
def test_root_lab_veto_defers_garage_copy_until_retry(monkeypatch, tmp_path, finish):
    c = _launch(monkeypatch) if finish else _idle(monkeypatch)
    d = _garage(c, monkeypatch, tmp_path)
    lab = _labs(monkeypatch, d).open(busy=False)
    fields = _with_edits(lab)
    raw = d._car_text()
    d._request_close()
    if finish:
        c.worker.publish()
        c.tick()
        d._confirm_profile_switch.assert_not_called()
        c.worker.live = False
        c.tick()
        assert d._displayed_save_receipt is c.receipt
    _still_open(c, lab)
    d._confirm_profile_switch.assert_called_once_with(None, d.profile_var.get(), raw)
    lab._ask_draft.assert_called_once()
    assert d._car_text() == raw != d._car_baseline and lab._draft_fields() == fields
    assert not d.profile_store.path.exists() and not lab_draft.list_drafts()
    lab._ask_draft.return_value = "save"
    d._request_close()
    d._request_close()
    assert d._closed and lab._closed and not c.timers
    d.root.destroy.assert_called_once()
    assert d._confirm_profile_switch.call_count == lab._ask_draft.call_count == 2
    assert d._save_run_record.call_count == int(finish)
    saved, = d.profile_store.list_profiles()
    assert saved.name == "Edited" and saved.inputs == dict(zip(ui.CAR_INPUT_KEYS, map(float, raw)))
    draft, = lab_draft.list_drafts()
    assert lab_draft.load_draft(draft, fields) == (fields, None)


def test_root_garage_cancel_then_discard_after_lap_stop(monkeypatch, tmp_path):
    c = _launch(monkeypatch)
    d = _garage(c, monkeypatch, tmp_path)
    d.inputs["mass_kg"].set("1e-")
    d._confirm_profile_switch.return_value = None
    d._stop_lap()
    d._request_close()
    d._confirm_profile_switch.assert_not_called()
    c.worker.publish()
    c.worker.live = False
    c.tick()
    assert d._lap_job is None and not d.run_in_progress and not d._closed
    d._request_close()
    d._confirm_profile_switch.assert_called_once_with(None, d.profile_var.get(), d._car_text())
    assert d.inputs["mass_kg"].get() == "1e-" and not d._closed and len(c.timers) == 1
    d._confirm_profile_switch.return_value = ("discard", "")
    d._request_close()
    assert d._closed and not c.timers and d._confirm_profile_switch.call_count == 2
    d._save_run_record.assert_not_called()
    ui.messagebox.askyesno.assert_not_called()
    assert not d.profile_store.path.exists()


@pytest.mark.parametrize("late", ["car", "lab"])
def test_root_rechecks_both_forms_after_nested_prompt(monkeypatch, tmp_path, late):
    c = _idle(monkeypatch)
    d = _garage(c, monkeypatch, tmp_path)
    b = _labs(monkeypatch, d)
    lab = b.open(busy=False)
    fields = _with_edits(lab)

    def changed():
        _repeat(d, b)
        lab._start_run()
        if late == "car":
            d.inputs["mass_kg"].set("1550.500")
        else:
            fields["config.mass_kg"] = "1e-"
        return "save"

    lab._ask_draft.side_effect = changed
    d._request_close()
    _still_open(c, lab)
    assert not b.workers and not d.profile_store.path.exists() and not lab_draft.list_drafts()
    assert d._confirm_profile_switch.call_count == lab._ask_draft.call_count == 1
    if late == "car":
        assert d.inputs["mass_kg"].get() == "1550.500"
    else:
        assert lab._draft_fields()["config.mass_kg"] == "1e-"


@pytest.mark.parametrize("failure", ["profile-preflight", "lab-write", "profile-write"])
def test_root_save_failure_keeps_both_forms_without_duplicate_files(monkeypatch, tmp_path, failure):
    c = _idle(monkeypatch)
    d = _garage(c, monkeypatch, tmp_path)
    lab = _labs(monkeypatch, d).open(busy=False)
    fields = _with_edits(lab, "save")
    raw = d._car_text()
    with monkeypatch.context() as fault:
        if failure == "profile-preflight":
            d.profile_store.path.write_bytes(b"broken")
        elif failure == "lab-write":
            fault.setattr(lab_draft, "save_draft", Mock(side_effect=OSError("Lab disk full")))
        else:
            fault.setattr(d.profile_store, "_write", Mock(side_effect=OSError("Garage disk full")))
        d._request_close()
    _still_open(c, lab)
    assert d._car_text() == raw != d._car_baseline and lab._draft_fields() == fields
    if failure == "profile-preflight":
        assert d.profile_store.path.read_bytes() == b"broken"
        d.profile_store.path.rename(tmp_path / "damaged-backup.json")
    else:
        assert not d.profile_store.path.exists()
    prior = lab_draft.list_drafts()
    assert len(prior) == int(failure == "profile-write")
    d._request_close()
    assert d._closed and lab._closed and not c.timers
    saved, = d.profile_store.list_profiles()
    assert saved.name == "Edited" and saved.inputs["peak_power_kw"] == 144.665775168123
    draft, = lab_draft.list_drafts()
    assert lab_draft.load_draft(draft, fields) == (fields, None)
    if prior:
        assert prior == [draft] and lab._ask_draft.call_count == 1


def _failed_teardown_with_copy(monkeypatch, tmp_path):
    c = _idle(monkeypatch)
    d = _garage(c, monkeypatch, tmp_path)
    lab = _labs(monkeypatch, d).open(busy=False)
    fields = _with_edits(lab, "discard")
    with monkeypatch.context() as fault:
        fault.setattr(lab.window.destroy, "side_effect", ui.tk.TclError("close failed"))
        d._request_close()
    assert d._failed_lab_closes() == (lab,) and not d._closed
    return c, lab, fields


@pytest.mark.parametrize("cancel_retry", [False, True], ids=["same-edits", "edit-after-cancel"])
def test_root_copy_consent_only_survives_same_teardown_retry(monkeypatch, tmp_path, cancel_retry):
    c, lab, fields = _failed_teardown_with_copy(monkeypatch, tmp_path)
    d = c.d
    saved, = d.profile_store.list_profiles()
    stamp = d.profile_store.path.stat().st_mtime_ns
    if cancel_retry:
        fields["config.mass_kg"] = "390"
        lab._ask_draft.return_value = "cancel"
    d._request_close()
    c.tick()
    d._confirm_profile_switch.assert_called_once()
    assert d.profile_store.list_profiles() == (saved,)
    assert d.profile_store.path.stat().st_mtime_ns == stamp
    if not cancel_retry:
        assert d._closed and lab._closed and not c.timers
        return

    _still_open(c, lab)
    # A new edit may have the same text as one saved during an abandoned close.
    d.vehicle_label_var, d.input_help_var = Var(), Var()
    d.car_entries = {key: Mock() for key in ui.CAR_INPUT_KEYS}
    d._finish_profile_switch(saved.profile_id, d.profile_var.get(), d._car_text())
    d._confirm_delete = lambda name, copy_name, commit: commit()
    d._delete_profile()
    assert not d.saved_profiles and not d.profile_store.list_profiles()
    d.inputs["peak_power_kw"].set("144.665775168123")
    assert d._car_text() != d._car_baseline
    d._confirm_profile_switch.reset_mock()
    d._confirm_profile_switch.return_value = None
    lab._ask_draft.return_value = "discard"
    d._request_close()
    d._confirm_profile_switch.assert_called_once_with(None, d.profile_var.get(), d._car_text())
    _still_open(c, lab)
    assert not d.profile_store.list_profiles()


def test_root_missing_copy_during_retry_prompt_vetoes_before_lab_write(monkeypatch, tmp_path):
    c, lab, fields = _failed_teardown_with_copy(monkeypatch, tmp_path)
    d = c.d
    raw = d._car_text()
    fields["config.mass_kg"] = "325.123"
    prior = d.profile_store.path.read_bytes()
    moved = tmp_path / "moved.json"

    def move_during_prompt():
        d.profile_store.path.rename(moved)
        return "save"

    lab._ask_draft.side_effect = move_during_prompt
    d._request_close()
    c.tick()
    _still_open(c, lab)
    d._confirm_profile_switch.assert_called_once()
    assert moved.read_bytes() == prior and not d.profile_store.path.exists()
    assert not lab_draft.list_drafts() and lab._draft_fields() == fields
    assert d._car_text() == raw != d._car_baseline
    assert "Saved copy changed" in d.status_text.set.call_args.args[0]
    d._confirm_profile_switch.return_value = None
    d._request_close()
    assert d._confirm_profile_switch.call_count == 2
    _still_open(c, lab)


def test_root_rechecks_missing_copy_when_failed_lab_closes_locally(monkeypatch, tmp_path):
    c, lab, _ = _failed_teardown_with_copy(monkeypatch, tmp_path)
    d = c.d
    raw = d._car_text()
    d.profile_store.path.rename(tmp_path / "moved.json")
    lab.close()
    assert lab._closed
    c.tick()
    assert not d._closed and d._root_close is None and len(c.timers) == 1
    assert d._car_text() == raw != d._car_baseline
    assert "Saved copy changed" in d.status_text.set.call_args.args[0]
    d._confirm_profile_switch.return_value = None
    d._request_close()
    assert d._confirm_profile_switch.call_count == 2 and not d._closed


def _setup_edits(c, monkeypatch, tmp_path):
    """Add real synthetic Centerline inputs to the Garage and scripted Tk fixture."""
    from lapsim.profiles import adapter

    monkeypatch.setattr(adapter, "_code_identity", lambda: (None, None))
    d = _garage(c, monkeypatch, tmp_path)
    d.inputs["peak_power_kw"].set(ui._editable_car_text(ui.VehicleSetup())["peak_power_kw"])
    d.course_spec = next(s for s in ui.COURSE_OPTIONS if s.course_id == ui.SYNTHETIC_DEMO_COURSE_ID)
    d.course_options, d.imported_courses = (d.course_spec,), {}
    d.track = ui.load_course(d.course_spec.course_id)
    d.course_source_json = json.dumps(ui.course_source_metadata(d.course_spec, d.track))
    d.driving_mode_var = Var(centerline_setup.MODE)
    d.inputs.update(solver_step_m=Var("1.0"), torque_request_percent=Var("100"), road_grip_percent=Var("100"))
    d._setup_baseline = (d.course_spec.course_id, "1.0", "100", "100")
    prompt = Mock(return_value=("save", "Short cells"))
    monkeypatch.setattr(centerline_setup, "ask_exit", prompt, raising=False)
    return d, prompt


@pytest.mark.parametrize("case", ["verified", "moved", "edited", "discarded", "damaged"])
def test_close_unconfirmed_copy_needs_review_and_fresh_close(monkeypatch, tmp_path, case):
    c = _idle(monkeypatch)
    d, setup_prompt = _setup_edits(c, monkeypatch, tmp_path)
    d.vehicle_label_var, d.input_help_var = Var(), Var()
    d.car_entries = {key: Mock() for key in ui.CAR_INPUT_KEYS}
    d.status_text = Var()
    d.inputs["mass_kg"].set("1550.2500")
    d.inputs["solver_step_m"].set("0.25")
    raw, snapshot = d._car_text(), centerline_setup.capture(d)
    lab = _labs(monkeypatch, d).open(busy=False)
    fields = _with_edits(lab, "save")
    if case == "discarded":
        setup_prompt.return_value = ("discard", "")
    _interrupted_copy(d, monkeypatch, "readback", d._request_close)
    _still_open(c, lab)
    assert d.status_text.get() == ui.UNCONFIRMED_NOTICE
    assert d._car_text() == raw != d._car_baseline
    copy, = d.profile_store.list_profiles()
    assert copy == d._pending_profile_copy.candidate
    path = d.profile_store.path
    disk = _file_snapshot(path)
    draft, = lab_draft.list_drafts()
    before = _file_snapshot(draft)
    assert lab_draft.load_draft(draft, fields) == (fields, None)
    setup_files = list((tmp_path / "centerline_setups").glob("*.json"))
    saved, receipt = tmp_path / "absent", None
    if case == "discarded":
        assert not setup_files
    else:
        saved, = setup_files
        assert centerline_setup.read(d, saved) == ("Short cells", snapshot)
        receipt = _file_snapshot(saved)
        if case == "moved":
            saved = saved.rename(tmp_path / "parked.json")

    d._confirm_profile_switch.return_value = ("save", "Second")
    d._request_close()  # Even a scripted retry cannot save again or resume shutdown.
    _still_open(c, lab)
    assert setup_prompt.call_count == 1 and _file_snapshot(path) == disk
    d._confirm_profile_switch.return_value = None
    d._request_close()
    _still_open(c, lab)
    d._confirm_profile_switch.return_value = ("discard", "")
    if case == "damaged":
        path.write_bytes(b"{")
        d._request_close()
        assert d._closed and lab._closed and path.read_bytes() == b"{"
        return
    d._confirm_profile_reload = Mock(return_value=True)
    d._reload_profiles()
    assert d.profile_var.get() == d.profile_id_to_display[copy.profile_id]
    assert d._car_baseline == d._car_text() == raw and not d._closed
    if case == "edited":
        d.inputs["solver_step_m"].set("1e-")
    d._confirm_profile_switch.reset_mock()
    setup_prompt.return_value = None
    d._request_close()
    d._confirm_profile_switch.assert_not_called()
    if case == "verified":
        assert d._closed and lab._closed and setup_prompt.call_count == 1
    else:
        _still_open(c, lab)
        assert setup_prompt.call_count == 2
    assert _file_snapshot(path) == disk and _file_snapshot(draft) == before
    assert lab_draft.list_drafts() == [draft] and lab._ask_draft.call_count == 1
    if case != "discarded":
        assert _file_snapshot(saved) == receipt


def test_root_setup_save_after_lab_veto_preserves_original(monkeypatch, tmp_path):
    c = _idle(monkeypatch)
    d, prompt = _setup_edits(c, monkeypatch, tmp_path)
    folder = tmp_path / "centerline_setups"
    original = centerline_setup.capture(d)
    old = centerline_setup.save(folder, "Initial", original)
    before = old.read_bytes(), old.stat().st_mtime_ns
    d.inputs["mass_kg"].set("1550.25")
    d.inputs["solver_step_m"].set("0.25")
    d.inputs["torque_request_percent"].set("75")
    d.inputs["road_grip_percent"].set("85")
    pending = centerline_setup.capture(d)
    assert (original["cells"], pending["cells"]) == (392, 785)
    lab = _labs(monkeypatch, d).open(busy=False)
    fields = _with_edits(lab)
    review = Mock()
    review.attach_mock(d._confirm_profile_switch, "garage")
    review.attach_mock(prompt, "setup")
    review.attach_mock(lab._ask_draft, "lab")
    d._request_close()
    _still_open(c, lab)
    assert [entry[0] for entry in review.mock_calls] == ["garage", "setup", "lab"]
    prompt.assert_called_once_with(d, pending, "")
    assert not lab_draft.list_drafts() and not d.profile_store.path.exists()
    assert list(folder.iterdir()) == [old] and centerline_setup.capture(d) == pending
    assert lab._draft_fields() == fields

    lab._ask_draft.return_value = "save"
    d._request_close()
    assert d._closed and lab._closed and not c.timers
    assert [entry[0] for entry in review.mock_calls] == ["garage", "setup", "lab"] * 2
    assert before == (old.read_bytes(), old.stat().st_mtime_ns)
    new, = set(folder.iterdir()) - {old}
    assert centerline_setup.read(d, new) == ("Short cells", pending)
    profile, = d.profile_store.list_profiles()
    assert profile.inputs == {k: float(pending["inputs"][k]) for k in ui.CAR_INPUT_KEYS}
    draft, = lab_draft.list_drafts()
    assert lab_draft.load_draft(draft, fields) == (fields, None)


@pytest.mark.parametrize("change", ["solver_step_m", "torque_request_percent", "road_grip_percent"])
def test_root_setup_cancel_then_discard_run_only_edit(monkeypatch, tmp_path, change):
    c = _idle(monkeypatch)
    d, prompt = _setup_edits(c, monkeypatch, tmp_path)
    d.inputs[change].set("0.5")
    pending = centerline_setup.capture(d)
    prompt.return_value = None
    d._request_close()
    prompt.assert_called_once_with(d, pending, "")
    assert not d._closed and len(c.timers) == 1 and d.inputs[change].get() == "0.5"
    prompt.return_value = ("discard", "")
    d._request_close()
    assert d._closed and not c.timers and prompt.call_count == 2
    d._confirm_profile_switch.assert_not_called()
    assert not list(tmp_path.rglob("*.json"))


def test_root_setup_invalid_after_stop_keeps_text_and_does_not_save_lap(monkeypatch, tmp_path):
    c = _launch(monkeypatch)
    d, prompt = _setup_edits(c, monkeypatch, tmp_path)
    d.inputs["torque_request_percent"].set("1e-")
    prompt.return_value = None
    d._stop_lap()
    d._request_close()
    c.worker.publish()
    c.worker.live = False
    c.tick()
    prompt.assert_not_called()
    assert d._lap_job is None and not d._closed
    d._request_close()
    prompt.assert_called_once()
    app, snapshot, problem = prompt.call_args.args
    assert app is d and snapshot is None and "driver request" in problem.lower()
    assert d.inputs["torque_request_percent"].get() == "1e-" and not d._closed
    prompt.return_value = ("discard", "")
    d._request_close()
    assert d._closed and not c.timers and prompt.call_count == 2
    d._save_run_record.assert_not_called()
    assert not list(tmp_path.rglob("*.json"))


def test_root_setup_changes_inside_lab_prompt_prevent_all_writes(monkeypatch, tmp_path):
    c = _idle(monkeypatch)
    d, prompt = _setup_edits(c, monkeypatch, tmp_path)
    d.inputs["mass_kg"].set("1550.25")
    d.inputs["road_grip_percent"].set("85")
    pending = centerline_setup.capture(d)
    b = _labs(monkeypatch, d)
    lab = b.open(busy=False)
    fields = _with_edits(lab)

    def changed():
        _repeat(d, b)
        d.inputs["road_grip_percent"].set("90")
        return "save"

    lab._ask_draft.side_effect = changed
    d._request_close()
    _still_open(c, lab)
    prompt.assert_called_once_with(d, pending, "")
    assert d.inputs["road_grip_percent"].get() == "90" and lab._draft_fields() == fields
    assert not list(tmp_path.rglob("*.json")) and not b.workers


def test_root_setup_review_refuses_edit_during_garage_question(monkeypatch, tmp_path):
    c = _idle(monkeypatch)
    d, prompt = _setup_edits(c, monkeypatch, tmp_path)
    d.inputs["mass_kg"].set("1550.25")

    def change_step(*args):
        d.inputs["solver_step_m"].set("0.25")
        return "save", "Edited"

    d._confirm_profile_switch.side_effect = change_step
    d._request_close()
    d._confirm_profile_switch.assert_called_once()
    prompt.assert_not_called()
    assert not d._closed and len(c.timers) == 1 and not list(tmp_path.rglob("*.json"))
    assert d.inputs["solver_step_m"].get() == "0.25" and d.inputs["mass_kg"].get() == "1550.25"


@pytest.mark.parametrize("moved", [False, True], ids=["retry", "missing-during-retry"])
def test_root_setup_teardown_retry_only_reuses_verified_file(monkeypatch, tmp_path, moved):
    c = _idle(monkeypatch)
    d, prompt = _setup_edits(c, monkeypatch, tmp_path)
    d.inputs["solver_step_m"].set("0.25")
    pending = centerline_setup.capture(d)
    lab = _labs(monkeypatch, d).open(busy=False)
    fields = _with_edits(lab, "discard")
    with monkeypatch.context() as fault:
        fault.setattr(lab.window.destroy, "side_effect", ui.tk.TclError("close failed"))
        d._request_close()
    assert d._failed_lab_closes() == (lab,) and not d._closed
    path, = (tmp_path / "centerline_setups").iterdir()
    before = path.read_bytes(), path.stat().st_mtime_ns
    assert centerline_setup.read(d, path) == ("Short cells", pending)
    if moved:
        fields["config.mass_kg"] = "325.125"
        lab._ask_draft.side_effect = lambda: path.rename(tmp_path / "moved.json") and "save"
    d._request_close()
    c.tick()
    prompt.assert_called_once_with(d, pending, "")
    if moved:
        _still_open(c, lab)
        assert lab._draft_fields() == fields and not lab_draft.list_drafts()
        assert (tmp_path / "moved.json").read_bytes() == before[0]
        assert not list(path.parent.iterdir())
    else:
        assert lab._closed and d._closed and not c.timers
        assert list(path.parent.iterdir()) == [path]
        assert (path.read_bytes(), path.stat().st_mtime_ns) == before


@pytest.mark.parametrize("restore", [False, True], ids=["save", "restore"])
def test_root_setup_explicit_action_updates_close_baseline(monkeypatch, tmp_path, restore):
    c = _idle(monkeypatch)
    d, prompt = _setup_edits(c, monkeypatch, tmp_path)
    d.inputs["road_grip_percent"].set("85")
    pending = centerline_setup.capture(d)
    folder = tmp_path / "centerline_setups"
    if restore:
        path = centerline_setup.save(folder, "Wet", pending)
        d.inputs["road_grip_percent"].set("100")
        d.vehicle_label_var, d.input_help_var = Var(), Var()
        d.car_entries = {key: Mock() for key in ui.CAR_INPUT_KEYS}
        monkeypatch.setattr(centerline_setup, "ask_restore", lambda app, _: (path, *centerline_setup.read(app, path)))
        d._restore_setup()
    else:
        monkeypatch.setattr(centerline_setup, "ask_save", lambda *_: "Wet")
        d._save_setup()
        path, = folder.iterdir()
    assert centerline_setup.read(d, path) == ("Wet", pending)
    assert centerline_setup.capture(d) == pending
    assert d._setup_baseline == (d.course_spec.course_id, "1.0", "100", "85")
    before = path.read_bytes(), path.stat().st_mtime_ns
    d._request_close()
    prompt.assert_not_called()
    assert d._closed and not c.timers and list(folder.iterdir()) == [path]
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
