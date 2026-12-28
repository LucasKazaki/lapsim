"""R318 scripted Tk ticks and worker phases. No native thread or model."""
import json
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from threading import Thread
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from lapsim.ui import app as ui
from test_r257_desktop_profile_precision import desktop as desktop
from test_r293_lap_worker_start import A, B, KINDS, _case, _desktop, _example


def _launch(monkeypatch, kind="single", *, fault=None):
    d = _desktop(kind, monkeypatch)
    d.course_spec.course_id = "fixture"
    c = NS(d=d, threads=[], timers={}, current=None, tick_id=0)
    c.receipt = ui.RunSaveReceipt(A, "d" * 64, 12, Path(f"{A}.json"))
    c.result = NS(completed=True, failure_reason="lost grip")
    d._vehicle_for_profile = Mock(return_value=(object(), object()))
    monkeypatch.setattr(ui, "solver_track_for_course", Mock(return_value=d.track))
    monkeypatch.setattr(ui, "apply_uniform_road_grip", Mock())
    monkeypatch.setattr(ui, "prepare_one_lap_constraints", Mock(
        return_value=NS(braking_speed_ceiling_mps=(12.0,)),
    ))
    monkeypatch.setattr(ui, "run_one_lap", Mock(return_value=c.result))
    monkeypatch.setattr(ui, "summarize_lap", Mock())
    ui.messagebox.askyesno.return_value = True
    c.ask_receipt = ui.messagebox.askyesnocancel
    assert isinstance(c.ask_receipt, Mock)
    c.ask_receipt.return_value = False

    def save(**kwargs):
        if fault == "save":
            raise OSError("disk full")
        if "receipt_sink" in kwargs and fault != "missing":
            kwargs["receipt_sink"](c.receipt)
        return A if d._save_run_record.call_count == 1 else B

    d._save_run_record = Mock(side_effect=save)

    # Exercise real single and comparison handlers. Only the AI batch is a stub.
    c.ai_batch = Mock()

    def ai(*args):
        c.ai_batch(*args)
        payload = _example(d, "ai_single")[1]
        d._post_lap_result(("ai_single", payload, None))

    d._calculate_ai_single = ai
    if fault in ("silent", "foreign-only"):
        d._calculate_single = Mock()
    if fault == "wrong-mode":
        d._calculate_single = ai

    class Worker(Thread):
        @property
        def ident(self):
            return 123

        def start(self):
            c.threads.append(self)
            self.live = True

        def is_alive(self):
            return self.live

        def join(self, *args, **kwargs):
            pytest.fail("Tk must never join the worker")

        def publish(self):
            c.current = self
            try:
                self.run()
            finally:
                c.current = None

    monkeypatch.setattr(ui, "threading", NS(Thread=Worker))
    monkeypatch.setattr(ui, "current_thread", lambda: c.current)

    def after(delay, callback):
        assert delay == 100
        c.tick_id += 1
        token = str(c.tick_id)
        c.timers[token] = callback
        return token

    def tick():
        assert len(c.timers) == 1 and set(c.timers) == d._owned_after_ids
        _, callback = c.timers.popitem()
        callback()
        assert len(c.timers) == int(not d._closed)
        assert set(c.timers) == d._owned_after_ids

    c.tick = tick
    d.root.after.side_effect = after
    d.root.tk.call.return_value = ()
    d.root.destroy.side_effect = lambda: d._on_root_destroy(NS(widget=d.root))
    d._schedule_after(100, d._poll_result)
    c.click = d._start_comparison if kind == "comparison" else d._start_run
    c.click()
    c.worker, = c.threads
    assert d.run_in_progress and d._lap_job.worker is c.worker
    return c


@pytest.mark.parametrize("kind", KINDS)
def test_close_waits_for_post_and_exit_once(monkeypatch, kind):
    c = _launch(monkeypatch, kind)
    d = c.d
    d._request_close()
    d._request_close()
    c.tick()
    d.root.destroy.assert_not_called()
    d._save_run_record.assert_not_called()
    c.worker.publish()
    c.worker.publish()  # Same launch guard still owns the one intended batch.
    c.tick()
    assert d.run_in_progress and d.result_queue.qsize() == 1
    d._request_close()
    d._start_run()
    d._start_comparison()
    assert len(c.threads) == 1
    d.root.destroy.assert_not_called()
    c.worker.live = False
    c.tick()
    assert d._closed and d.result_queue.empty() and not c.timers
    d._request_close()
    d.root.destroy.assert_called_once_with()
    ui.messagebox.askyesno.assert_called_once()
    assert c.ask_receipt.call_count == int(kind == "single")
    ui.messagebox.showerror.assert_not_called()
    assert d.result_queue.put.call_count == 1
    assert c.ai_batch.call_count == int(kind == "ai_single")
    expected = {"single": 1, "comparison": 2, "ai_single": 0}[kind]
    assert ui.run_one_lap.call_count == d._save_run_record.call_count == expected
    if kind == "comparison":
        assert [a.kwargs["profile_name"] for a in d._save_run_record.call_args_list] == [
            "Prius", "Base",
        ]


@pytest.mark.parametrize("finish", [False, True], ids=["stay", "finish"])
def test_nested_prompt_holds_pending_result(monkeypatch, finish):
    c = _launch(monkeypatch)
    d = c.d

    def answer(*args, **kwargs):
        assert kwargs == {"default": "no", "parent": d.root}
        d._request_close()
        c.worker.publish()
        c.worker.live = False
        c.tick()
        assert d.run_in_progress and d.result_queue.qsize() == 1
        d.root.destroy.assert_not_called()
        return finish

    ui.messagebox.askyesno.side_effect = answer
    d._request_close()
    c.tick()
    ui.messagebox.askyesno.assert_called_once()
    d._save_run_record.assert_called_once()
    assert d._closed is finish
    if not finish:
        assert not d.run_in_progress and d._displayed_save_receipt is c.receipt
        d._request_close()
        ui.messagebox.askyesno.assert_called_once()
    d.root.destroy.assert_called_once_with()


@pytest.mark.parametrize("choice", [
    "save", "skip", "cancel", "picker-cancel", "exists", "lap-path", "relative", "io-error", "dialog-error",
])
def test_finish_receipt_choice_after_worker_exit(monkeypatch, tmp_path, choice):
    c = _launch(monkeypatch)
    d = c.d
    lap = tmp_path / f"{A}.json"
    lap.write_bytes(b"original lap")
    c.receipt = replace(c.receipt, path=lap, file_sha256=sha256(lap.read_bytes()).hexdigest())
    target = tmp_path / "Receipt with spaces.json"
    if choice == "exists":
        target.write_bytes(b"prior receipt")
    if choice == "lap-path":
        lap.unlink()  # Even a now-unused lap name must stay reserved.
    if choice == "io-error":
        monkeypatch.setattr("lapsim.desktop.os.link", Mock(side_effect=OSError("no hard links")))
    answer = {"cancel": None, "skip": False}.get(choice, True)

    def check_nested():
        assert d._lap_job is None and d._handling_result and d._receipt_dialog
        assert not c.timers and d.run_in_progress and not c.worker.live
        d._request_close()
        d._start_run()
        d._poll_result()
        d.root.destroy.assert_not_called()

    def ask(title, text, **kwargs):
        check_nested()
        assert "receipt" in title and "absolute path" in text
        assert kwargs == {"parent": d.root, "default": "cancel"}
        return answer

    def choose(**kwargs):
        check_nested()
        assert kwargs["parent"] is d.root
        assert kwargs["initialfile"] == f"{A[:12]}.receipt.json"
        if choice == "dialog-error":
            raise ui.tk.TclError("picker unavailable")
        if choice == "relative":
            monkeypatch.chdir(tmp_path)
            return target.name
        if choice == "picker-cancel":
            return ""
        return str(lap if choice == "lap-path" else target)

    picker = Mock(side_effect=choose)
    monkeypatch.setattr(ui.filedialog, "asksaveasfilename", picker)
    c.ask_receipt.side_effect = ask
    d._request_close()
    c.worker.publish()
    c.tick()
    c.ask_receipt.assert_not_called()
    c.worker.live = False
    c.tick()
    c.ask_receipt.assert_called_once()
    assert picker.call_count == int(answer is True)
    assert not d._receipt_dialog and not d._handling_result
    if choice == "save":
        assert json.loads(target.read_bytes()) == {
            "run_id": A, "path": str(lap), "file_sha256": c.receipt.file_sha256, "byte_count": 12,
        }
    elif choice == "exists":
        assert target.read_bytes() == b"prior receipt"
    else:
        assert not target.exists()
    if choice == "lap-path":
        assert not lap.exists()
    else:
        assert lap.read_bytes() == b"original lap"
    assert not list(tmp_path.glob(".lapsim-report-*"))
    if choice not in ("save", "skip"):
        assert not d._closed and not d.run_in_progress and len(c.timers) == 1
        assert d._displayed_save_receipt is c.receipt
        d._show_result.assert_called_once_with(c.result)
        d.saved_runs_button.configure.assert_called_with(state="normal")
        notice = d.status_text.set.call_args.args[0]
        assert "Saved run details" in notice
        assert ("cancelled" if choice in ("cancel", "picker-cancel") else "Could not") in notice
        # Simulate cancellation of the now-idle poll by the ordinary close.
        d.root.after_cancel.side_effect = c.timers.pop
        d._request_close()
        d.root.after_cancel.assert_called_once()
    assert d._closed and not c.timers and len(c.threads) == 1
    d.root.destroy.assert_called_once_with()
    c.ask_receipt.assert_called_once()
    d._save_run_record.assert_called_once()
    assert isinstance(ui.run_one_lap, Mock)
    ui.run_one_lap.assert_called_once()


@pytest.mark.parametrize("during", ["yes", "no", "picker", "final-check"])
def test_finish_receipt_rechecks_inputs_after_nested_callbacks(monkeypatch, tmp_path, during):
    c = _launch(monkeypatch)
    d = c.d
    target = tmp_path / "new.json"

    def edit():
        d._run_input_signature.return_value = ("changed",)

    def ask(*args, **kwargs):
        if during in ("yes", "no"):
            edit()
        return during in ("yes", "picker")

    def choose(**kwargs):
        edit()
        return str(target)

    c.ask_receipt.side_effect = ask
    picker = Mock(side_effect=choose)
    monkeypatch.setattr(ui.filedialog, "asksaveasfilename", picker)
    if during == "final-check":
        d._verify_exit_copy = edit
    d._request_close()
    c.worker.publish()
    c.worker.live = False
    c.tick()
    c.ask_receipt.assert_called_once()
    assert picker.call_count == int(during == "picker")
    assert not target.exists() and d._displayed_save_receipt is None
    assert not d._closed and not d.run_in_progress and len(c.timers) == 1
    d.root.destroy.assert_not_called()
    d._show_result.assert_not_called()
    d._save_run_record.assert_called_once()


def test_equal_but_foreign_terminal_cannot_close(monkeypatch):
    c = _launch(monkeypatch)
    d = c.d
    d._request_close()
    c.worker.publish()
    real = d.result_queue.get_nowait()
    other = tuple(list(real))
    assert other == real and other is not real
    d._post_lap_result(other)  # Same mode, content and run ID, different producer.
    assert d.result_queue.empty() and d._lap_job.terminal is real
    d.result_queue.put(other)  # Also exercise a foreign entry already in the queue.
    d.result_queue.put(real)
    c.worker.live = False
    c.tick()
    assert d.run_in_progress and d.result_queue.qsize() == 1
    d.root.destroy.assert_not_called()
    c.tick()
    d.root.destroy.assert_called_once_with()
    d._save_run_record.assert_called_once()


@pytest.mark.parametrize("fault", [
    "silent", "foreign-only", "queue-lost", "wrong-mode", "save", "missing",
    "wrong-id", "wrong-path",
    "empty-file", "bad-hash", "incomplete", "stale", "stale-save",
])
def test_failed_close_stays_open_without_retry(monkeypatch, fault):
    c = _launch(monkeypatch, fault="save" if fault == "stale-save" else fault)
    d = c.d
    if fault == "wrong-id":
        c.receipt = replace(c.receipt, run_id=B, path=Path(f"{B}.json"))
    if fault == "wrong-path":
        c.receipt = replace(c.receipt, path=Path(f"{B}.json"))
    if fault == "empty-file":
        c.receipt = replace(c.receipt, byte_count=0)
    if fault == "bad-hash":
        c.receipt = replace(c.receipt, file_sha256="x" * 64)
    if fault == "incomplete":
        c.result.completed = False
    if fault.startswith("stale"):
        d._run_input_signature.return_value = ("changed",)
    d._request_close()
    c.worker.publish()
    if fault == "foreign-only":
        d._post_lap_result(("single", ("Prius", 1.0, c.result, A, d.track, 1.0, c.receipt), None))
    if fault == "queue-lost":
        assert d.result_queue.get_nowait() is d._lap_job.terminal
    c.tick()
    ui.messagebox.showerror.assert_not_called()
    assert d.run_in_progress
    c.worker.live = False
    c.tick()
    c.tick()
    assert d._lap_job is None and not d.run_in_progress and len(c.threads) == 1
    d.root.destroy.assert_not_called()
    ui.messagebox.showerror.assert_called_once()
    c.ask_receipt.assert_not_called()
    detail = ui.messagebox.showerror.call_args.args[1]
    if fault in ("silent", "wrong-mode", "foreign-only", "queue-lost"):
        assert "matching lap result" in detail
    if fault in ("silent", "wrong-mode", "foreign-only"):
        d._save_run_record.assert_not_called()
    else:
        d._save_run_record.assert_called_once()
    if fault in ("save", "stale-save"):
        assert "disk full" in detail
    if fault == "incomplete":
        assert "lost grip" in detail and d._displayed_save_receipt is c.receipt


@pytest.mark.parametrize("phase", ["construct", "refuse"])
def test_start_error_cancels_close(monkeypatch, phase):
    c = _case("single", phase, monkeypatch)
    ui.messagebox.askyesno.return_value = True
    c.d._request_close()
    _, (_, callback) = c.timers.popitem()
    callback()
    c.d.root.destroy.assert_not_called()
    assert c.d._lap_job is None and not c.d.run_in_progress
    assert len(c.timers) == 1 and c.factory.call_count == 1
    ui.messagebox.showerror.assert_called_once_with(
        "Lap calculation failed", "worker startup", parent=c.d.root,
    )
    c.save_batch.assert_not_called()


def test_fresh_manual_run_does_not_inherit_close(monkeypatch):
    c = _launch(monkeypatch)
    d = c.d
    d._request_close()
    c.receipt = replace(c.receipt, byte_count=0)
    c.worker.publish()
    c.worker.live = False
    c.tick()
    assert not d.run_in_progress and d._lap_job is None
    d._save_run_record.reset_mock()
    c.receipt = replace(c.receipt, byte_count=12)
    c.click()
    first, retry = c.threads
    first.publish()
    retry.publish()
    retry.live = False
    c.tick()
    d.root.destroy.assert_not_called()
    ui.messagebox.showerror.assert_called_once()
    d._save_run_record.assert_called_once()
    assert not d.run_in_progress and d._displayed_save_receipt is c.receipt


def test_close_in_post_to_exit_gap_keeps_one_poll(monkeypatch):
    c = _launch(monkeypatch)
    d = c.d
    c.worker.publish()
    c.tick()
    assert d.run_in_progress and d.result_queue.qsize() == 1
    d._request_close()
    c.tick()
    d.root.destroy.assert_not_called()
    assert d.run_in_progress and d.result_queue.qsize() == 1
    c.worker.live = False
    c.tick()
    d.root.destroy.assert_called_once_with()
    ui.messagebox.askyesno.assert_called_once()
    d._save_run_record.assert_called_once()
    assert len(c.threads) == 1 and not c.timers


def test_window_manager_binding_and_idle_close(desktop):
    # The shared precision fixture edits the request to 80% after startup.
    assert desktop.inputs["torque_request_percent"].get() == "80"
    desktop.inputs["torque_request_percent"].set(desktop._setup_baseline[2])
    assert ui.centerline_setup.run_text(desktop) == desktop._setup_baseline
    desktop.root.protocol.assert_called_once_with("WM_DELETE_WINDOW", desktop._request_close)
    desktop.root.protocol.call_args.args[1]()
    desktop.root.destroy.assert_called_once_with()
    ui.messagebox.showerror.assert_not_called()


@pytest.mark.parametrize("order", ["owner-first", "foreign-first"])
@pytest.mark.parametrize("outcome", ["current", "changed", "save-failed", "changed-save-failed"])
def test_only_owner_can_finish_a_managed_lap(monkeypatch, outcome, order):
    failed = outcome.endswith("save-failed")
    changed = outcome.startswith("changed")
    c = _launch(monkeypatch, fault="save" if failed else None)
    d = c.d
    job = d._lap_job
    if changed:
        d._run_input_signature.return_value = ("edited",)
    if changed and failed:
        d._request_close()  # The original disk error must still be shown once.
    saved = ("single", ("Prius", 1.0, c.result, A, d.track, 1.0, c.receipt), None)
    d._post_lap_result(saved)
    assert job.terminal is None and d.result_queue.empty()
    c.worker.publish()
    real = d.result_queue.get_nowait()
    assert real is job.terminal
    if failed:
        assert isinstance(real[2], OSError)
        foreign = saved
    else:
        foreign = tuple(list(real))
        assert foreign == real and foreign is not real
    d._post_lap_result(foreign)
    c.current = c.worker
    d._post_lap_result(foreign)  # Even the owner has only one terminal slot.
    c.current = None
    assert d.result_queue.empty() and job.terminal is real
    assert d.result_queue.put.call_count == 1

    # Bypass the publisher to check both arrival orders at the consumer.
    pair = (real, foreign) if order == "owner-first" else (foreign, real)
    for event in pair:
        d.result_queue.put(event)
    c.tick()
    assert d.run_in_progress and d.result_queue.qsize() == 2
    c.worker.live = False
    c.tick()
    assert d.result_queue.qsize() == 1
    if order == "owner-first":
        assert d._lap_job is None and not d.run_in_progress
        assert d._result_generation == 1
    else:
        assert d._lap_job is job and d.run_in_progress
        assert d._result_generation == 0
    c.tick()
    assert d._lap_job is None and not d.run_in_progress and d.result_queue.empty()

    # A late publication and a raw redelivery must both be harmless.
    d._post_lap_result(saved)
    assert d.result_queue.empty()
    d.result_queue.put(real)
    c.tick()
    assert d._result_generation == 1 and d.result_queue.empty()
    if changed or failed:
        assert d._displayed_run_records == () and d._displayed_save_receipt is None
        d.saved_runs_button.configure.assert_called_with(state="disabled")
        d._show_result.assert_not_called()
    else:
        assert d._displayed_save_receipt is c.receipt
        d._show_result.assert_called_once_with(c.result)
    if failed:
        ui.messagebox.showerror.assert_called_once()
        assert "disk full" in ui.messagebox.showerror.call_args.args[1]
    else:
        ui.messagebox.showerror.assert_not_called()
    assert len(c.threads) == 1
    ui.run_one_lap.assert_called_once()
    d._save_run_record.assert_called_once()
    d.root.destroy.assert_not_called()


def test_retired_worker_cannot_supply_receipt_to_failed_retry(monkeypatch):
    c = _launch(monkeypatch)
    d = c.d
    c.worker.publish()
    prior = d._lap_job.terminal
    c.worker.live = False
    c.tick()
    assert d._displayed_save_receipt is c.receipt
    d._save_run_record.side_effect = OSError("retry failed")
    c.click()
    first, retry = c.threads
    assert first is not retry and first.ident == retry.ident
    c.current = first
    d._post_lap_result(prior)
    c.current = None
    assert d._lap_job.terminal is None and d.result_queue.empty()
    retry.publish()
    d.result_queue.put(prior)
    retry.live = False
    c.tick()
    c.tick()
    assert d._result_generation == 2 and d._lap_job is None
    assert d._displayed_run_records == () and d._displayed_save_receipt is None
    assert not d.run_in_progress and d.result_queue.empty()
    ui.messagebox.showerror.assert_called_once_with(
        "Lap calculation failed", "retry failed", parent=d.root,
    )
    assert len(c.threads) == ui.run_one_lap.call_count == d._save_run_record.call_count == 2


@pytest.mark.parametrize("other", ["pose", "grid"])
def test_idle_lap_filter_leaves_other_work_alone(monkeypatch, other):
    c = _launch(monkeypatch)
    d = c.d
    c.worker.publish()
    c.worker.live = False
    c.tick()
    d._set_busy(True)
    d._active_run_input_signature = d._run_input_signature()
    for kind in KINDS:
        d.result_queue.put((kind, _example(d, kind)[1], None))
    if other == "pose":
        d.pose_record_status = Mock()
        d.result_queue.put(("pose_record_saved", None, OSError("pose fault")))
    else:
        comparison = object()
        d._path_comparison = (None, comparison)
        d._ai_grid_check_serial = 17
        d.ai_grid_context_text = Mock()
        d.result_queue.put(("ai_grid_check", (17, comparison, None), OSError("grid fault")))
    for _ in KINDS:
        c.tick()
        assert d.run_in_progress and d._result_generation == 1
        assert d._displayed_save_receipt is c.receipt
    c.tick()
    assert not d.run_in_progress and d.result_queue.empty()
    if other == "pose":
        d.pose_record_status.set.assert_called_once_with(
            "Could not save synthetic trace: pose fault"
        )
    else:
        d.ai_grid_check_text.set.assert_called_with("Finer-grid check failed: grid fault")
    d._show_result.assert_called_once()
    d._save_run_record.assert_called_once()
    d.root.destroy.assert_not_called()


def test_retirement_is_local_to_one_window(monkeypatch):
    c = _launch(monkeypatch)
    c.worker.publish()
    c.worker.live = False
    c.tick()
    # A separate direct reader has never launched a managed worker.
    reader = _desktop("single", monkeypatch)
    reader._active_run_input_signature = None
    reader._driver_live_mode = False
    reader.run_started_at = 0.0
    reader._poll_live_progress = Mock()
    reader._schedule_after = Mock()
    _, payload, records, receipt = _example(reader, "single")
    reader._post_lap_result(("single", payload, None))
    reader._poll_result()
    assert reader.result_queue.empty() and reader._result_generation == 1
    assert reader._displayed_run_records == records and reader._displayed_save_receipt is receipt
    reader._schedule_after.assert_called_once_with(100, reader._poll_result)
    reader._save_run_record.assert_not_called()
