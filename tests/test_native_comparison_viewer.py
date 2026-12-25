"""Actual Tk saved-pair workflow contracts; run only with allocated GUI ownership."""

import builtins
import json
import subprocess
import threading
import time
import tkinter as tk
from hashlib import sha256

import pytest

from lapsim.experiments import suspension_study as study
from lapsim.ui.native_record_viewer import NativeRecordViewer
from test_suspension_compare import fixture_record


@pytest.fixture
def root():
    window = tk.Tk()
    window.withdraw()
    yield window
    window.destroy()


@pytest.fixture
def saved(tmp_path):
    paths = {}
    for name, record in (
        ("left", fixture_record()),
        ("plant", fixture_record(step=0.0005)),
        ("logging", fixture_record(logging=0.05)),
    ):
        # GUI-only synthetic observations declare their world/SI plotting claims;
        # these analytic values remain a no-physics fixture, not native evidence.
        record["payload"]["frame"] = (
            "right-handed world X initially forward, Y left, Z up; chassis COM"
        )
        record["payload"]["units"] = (
            "SI; steering request normalized, tire slip ratio dimensionless"
        )
        record["content_id"] = sha256(
            json.dumps(
                record["payload"], sort_keys=True, separators=(",", ":"), allow_nan=False
            ).encode("utf-8")
        ).hexdigest()
        record["receipt_id"] = sha256(
            json.dumps(
                {key: value for key, value in record.items() if key != "receipt_id"},
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
        ).hexdigest()
        path = tmp_path / (name + ".json")
        path.write_text(json.dumps(record), encoding="utf-8")
        paths[name] = path
    return paths


def wait(root, condition):
    deadline = time.monotonic() + 5
    while not condition():
        root.update()
        if time.monotonic() > deadline:
            pytest.fail("bounded saved-pair desktop operation did not finish")
        time.sleep(0.01)
    root.update()


def viewer_with_left(root, saved, *, dark=False):
    viewer = NativeRecordViewer(root, dark=dark)
    assert viewer.compare_button.cget("state") == "disabled"
    assert viewer.load_path(saved["left"])
    wait(root, lambda: not viewer.busy)
    assert viewer.record is not None
    assert viewer.compare_button.cget("state") == "normal"
    viewer.compare_button.invoke()
    assert viewer.comparison_window.winfo_exists()
    return viewer


def choose_kind(viewer, kind):
    viewer.comparison_kind_buttons[0 if kind == "plant-step" else 1].invoke()


def open_pair(root, viewer, path, kind):
    choose_kind(viewer, kind)
    assert viewer.compare_path(path)
    wait(root, lambda: not viewer.busy)
    assert viewer.comparison_report is not None


def _replace_reader_thread(patch, factory):
    from types import SimpleNamespace

    from lapsim.ui import native_record_viewer as module

    # Limit injection to this viewer module, after its locks are constructed.
    patch.setattr(module, "threading", SimpleNamespace(Thread=factory))


def _primary_sample(window):
    text = next(w for w in window.winfo_children() if isinstance(w, tk.Text))
    assert text.cget("state") == "disabled"
    return json.loads(text.get("1.0", "end"))["selected_sample"]


@pytest.mark.parametrize(
    "operation,failure",
    [
        pytest.param("primary", "construct", id="primary-construct"),
        pytest.param("primary", "start", id="primary-start"),
        pytest.param("comparison", "construct", id="comparison-construct"),
        pytest.param("comparison", "start", id="comparison-start"),
    ],
)
def test_reader_startup_recovers(root, saved, monkeypatch, operation, failure):
    from lapsim.ui import native_record_viewer as module

    def inputs():
        return {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in saved.values()}

    attempts = []
    windows_at_creation = []
    reads = []
    reader = module.read_study_record

    def observe_read(path):
        reads.append(path)
        return reader(path)

    class BrokenThread(threading.Thread):
        def __init__(self, **kwargs):
            attempts.append("construct")
            exists = tuple(bool(w.winfo_exists()) for w in snapshots)
            windows_at_creation.append((threading.get_ident(), exists))
            if failure == "construct":
                raise RuntimeError("private detail\n" + "x" * 1000)
            super().__init__(**kwargs)

        def start(self):
            attempts.append("start")
            raise RuntimeError("private detail\n" + "x" * 1000)

    before = inputs()
    viewer = viewer_with_left(root, saved)
    try:
        open_pair(root, viewer, saved["plant"], "plant-step")
        viewer.select(0)
        first = viewer.inspect()
        manual = viewer.inspect()
        viewer.select(2)
        left, summary, selected = viewer.record, viewer.summary, viewer.selected_sample
        snapshots = (first, viewer.inspect())
        samples = (left["payload"]["samples"][0], selected)
        assert tuple(map(_primary_sample, snapshots)) == samples
        assert viewer._primary_details == {*snapshots, manual}
        root.update_idletasks()
        manual.destroy()
        assert not manual.winfo_exists() and viewer._primary_details == set(snapshots)
        details = viewer.inspect_comparison()
        caller = threading.get_ident()
        notifications = []
        accept = viewer._accept_result

        def track_result(*args):
            notifications.append(threading.get_ident())
            accept(*args)

        monkeypatch.setattr(viewer, "_accept_result", track_result)
        primary = operation == "primary"
        request = viewer.load_path if primary else viewer.compare_path
        path = saved["logging" if primary else "plant"]
        monkeypatch.setattr(module, "read_study_record", observe_read)
        with monkeypatch.context() as fault:
            _replace_reader_thread(fault, BrokenThread)
            assert request(path) is False

        # The caller must recover immediately, without a worker or a poll.
        assert not viewer.busy and viewer.active_job is viewer.worker is None
        assert viewer.results.empty() and not reads
        expected = ["construct"] if failure == "construct" else ["construct", "start"]
        assert attempts == expected and notifications == [caller]
        assert windows_at_creation == [(caller, (not primary, not primary))]
        assert viewer.open_button.cget("state") == "normal"
        assert viewer.comparison_report is viewer.comparison_json is None
        assert viewer.comparison_details_window is None and not details.winfo_exists()
        if primary:
            assert not viewer._primary_details
            assert not any(w.winfo_exists() for w in snapshots)
            error = viewer.status.get()
            assert error.startswith("Open failed: ")
            assert viewer.record is viewer.summary is viewer.selected_sample is None
            assert viewer.comparison_window is None and viewer.index.get() == 0
            assert viewer.sample_label.get() == "No sample"
            assert viewer.clocks.get() == viewer.values.get() == ""
            assert viewer.wheel_values.get() == ""
            assert left["content_id"][:12] not in viewer.identity.get()
            for axis in (
                viewer.path_axes,
                viewer.height_axes,
                viewer.spring_axes,
                viewer.force_axes,
            ):
                assert not axis.lines
            for widget in (
                viewer.details_button,
                viewer.compare_button,
                viewer.previous_button,
                viewer.next_button,
                viewer.slider,
            ):
                assert widget.cget("state") == "disabled"
            retry = viewer.open_button
        else:
            assert viewer._primary_details == set(snapshots)
            assert tuple(map(_primary_sample, snapshots)) == samples
            error = viewer.comparison_text.get("1.0", "end")
            assert error.startswith("Comparison failed: ")
            assert viewer.record is left and viewer.summary is summary
            assert viewer.selected_sample is selected and viewer.index.get() == 2
            assert viewer.comparison_right.get() == "Right: record was not opened"
            assert viewer.comparison_details_button.cget("state") == "disabled"
            assert viewer.compare_button.cget("state") == "normal"
            retry = viewer.comparison_choose_button
        action = "create" if failure == "construct" else "start"
        assert f"Could not {action} the file reader" in error
        assert len(error) < 180 and "private detail" not in error
        assert retry.cget("state") == "normal"
        root.update()
        assert not reads and viewer.active_job is None
        monkeypatch.setattr(
            "tkinter.filedialog.askopenfilename", lambda **kw: str(path)
        )
        retry.invoke()
        assert viewer.busy
        wait(root, lambda: not viewer.busy)
        assert reads == [path] and viewer.active_job is None
        if primary:
            assert viewer.record == json.loads(path.read_bytes())
            assert viewer.record["content_id"] != left["content_id"]
            assert viewer.selected_sample is viewer.record["payload"]["samples"][0]
            viewer.select(2)
            replacement = viewer.inspect()
            assert viewer._primary_details == {replacement}
            assert viewer.record["content_id"][:12] in replacement.title()
            assert _primary_sample(replacement) == viewer.selected_sample != selected
            assert viewer.slider.cget("state") == "normal"
            assert viewer.compare_button.cget("state") == "normal"
        else:
            assert viewer.record is left and viewer.selected_sample is selected
            assert viewer._primary_details == set(snapshots)
            assert tuple(map(_primary_sample, snapshots)) == samples
            assert viewer.comparison_report["status"] == "compared"
            assert viewer.comparison_report["comparison_kind"] == "plant-step"
            assert viewer.comparison_details_button.cget("state") == "normal"
        assert notifications == [caller, caller] and inputs() == before
    finally:
        viewer.close()


def test_cancelled_reader_cannot_publish_during_retry(root, saved, monkeypatch):
    from lapsim.ui import native_record_viewer as module

    delayed, reads = [], []
    reader = module.read_study_record

    def observe_read(path):
        reads.append(path)
        return reader(path)

    class DelayedThread(threading.Thread):
        def start(self):
            delayed.append(self.run)
            raise RuntimeError("no confirmed launch")

    viewer = NativeRecordViewer(root)
    try:
        monkeypatch.setattr(module, "read_study_record", observe_read)
        with monkeypatch.context() as fault:
            _replace_reader_thread(fault, DelayedThread)
            assert viewer.load_path(saved["plant"]) is False
        stale = viewer.generation
        assert viewer.load_path(saved["left"])
        owner = viewer.active_job
        delayed.pop()()
        viewer._accept_result(stale, "record", None, "late result")
        assert viewer.busy and viewer.active_job == owner != stale
        assert viewer.load_path(saved["plant"]) is False
        wait(root, lambda: not viewer.busy)
        assert reads == [saved["left"]] and viewer.results.empty()
        assert viewer.record == json.loads(saved["left"].read_bytes())
    finally:
        viewer.close()


def test_dispatched_comparison_keeps_owner_on_start_error(root, saved, monkeypatch):
    release = threading.Event()

    class DispatchedThread(threading.Thread):
        def run(self):
            if release.wait(3):
                super().run()

        def start(self):
            super().start()
            raise RuntimeError("already dispatched")

    viewer = viewer_with_left(root, saved)
    try:
        choose_kind(viewer, "plant-step")
        with monkeypatch.context() as fault:
            _replace_reader_thread(fault, DispatchedThread)
            assert viewer.compare_path(saved["plant"]) is True
        owner = viewer.active_job
        assert viewer.busy and owner is not None and viewer.worker.is_alive()
        assert viewer.load_path(saved["left"]) is False
        assert viewer.compare_path(saved["logging"]) is False
        assert viewer.active_job == owner
        release.set()
        wait(root, lambda: not viewer.busy)
        assert viewer.active_job is None and viewer.results.empty()
        assert viewer.comparison_report["comparison_kind"] == "plant-step"
        assert viewer.comparison_choose_button.cget("state") == "normal"
    finally:
        release.set()
        viewer.close()


@pytest.mark.parametrize("replacement", ("missing", "valid"))
def test_primary_details_retire_before_async_result(root, saved, tmp_path, replacement):
    viewer = viewer_with_left(root, saved)
    try:
        old = viewer.inspect()
        missing = tmp_path / "missing.json"
        path = missing if replacement == "missing" else saved["logging"]
        assert viewer.load_path(path)
        assert viewer.busy and viewer.record is None
        assert not old.winfo_exists() and not viewer._primary_details
        wait(root, lambda: not viewer.busy)
        assert viewer.active_job is None and viewer.results.empty()
        assert not old.winfo_exists() and not viewer._primary_details
        if replacement == "missing":
            assert viewer.status.get().startswith("Open failed: ")
            assert viewer.record is None and viewer.inspect() is None
        else:
            expected = json.loads(path.read_bytes())
            assert viewer.record == expected
            sample = expected["payload"]["samples"][0]
            assert _primary_sample(viewer.inspect()) == sample
    finally:
        viewer.close()


def test_primary_details_survive_cancel_until_disposal(root, saved, monkeypatch):
    viewer = viewer_with_left(root, saved)
    try:
        viewer.close_comparison()
        old = viewer.inspect()
        # A descendant's Destroy event also reaches the toplevel binding.
        child = tk.Label(old)
        child.pack()
        root.update_idletasks()
        child.destroy()
        assert viewer._primary_details == {old}
        generation = viewer.generation
        picked = []

        def cancel(**kwargs):
            picked.append(kwargs["parent"])
            return ""

        monkeypatch.setattr("tkinter.filedialog.askopenfilename", cancel)
        viewer.open_button.invoke()
        assert picked == [viewer.window] and viewer.generation == generation
        assert viewer._primary_details == {old} and old.winfo_exists()
        assert _primary_sample(old) == viewer.selected_sample
        viewer.close()
        assert viewer.closed and not viewer._primary_details and not old.winfo_exists()
    finally:
        viewer.close()


def test_published_comparison_keeps_owner_until_poll(root, saved, monkeypatch):
    from lapsim.ui import native_record_viewer as module

    reads, publications, completions, before_raise = [], [], [], []
    reader = module.read_study_record

    class PublishedThread(threading.Thread):
        def start(self):
            # Synchronous target, no thread identifier, no intervening Tk poll.
            self.run()
            before_raise.append((self.ident, viewer.results.qsize(), len(completions)))
            raise RuntimeError("raised after publication")

    viewer = viewer_with_left(root, saved)
    try:
        choose_kind(viewer, "plant-step")
        old = viewer.inspect()
        publish, accept = viewer._publish, viewer._accept_result

        def observe_read(path):
            reads.append(path)
            return reader(path)

        def observe_publish(*result):
            publications.append(result)
            publish(*result)

        def observe_accept(*result):
            owner = viewer.active_job
            accept(*result)
            completions.append((owner, result, viewer.active_job))

        monkeypatch.setattr(module, "read_study_record", observe_read)
        monkeypatch.setattr(viewer, "_publish", observe_publish)
        monkeypatch.setattr(viewer, "_accept_result", observe_accept)
        with monkeypatch.context() as fault:
            _replace_reader_thread(fault, PublishedThread)
            assert viewer.compare_path(saved["plant"]) is True

        owner = viewer.active_job
        assert before_raise == [(None, 1, 0)] and reads == [saved["plant"]]
        assert isinstance(viewer.worker, PublishedThread)
        assert viewer.worker.ident is None
        assert viewer.busy and owner is not None and owner == viewer.generation
        assert len(publications) == 1 and not completions
        generation, kind, value, error = publications[0]
        assert (generation, kind, error) == (owner, "comparison", None)
        assert value[0]["status"] == "compared" and viewer.comparison_report is None
        assert viewer.load_path(saved["logging"]) is False
        assert viewer.compare_path(saved["plant"]) is False
        assert viewer.active_job == owner and viewer.busy
        assert viewer.results.qsize() == 1
        assert viewer._primary_details == {old} and old.winfo_exists()
        wait(root, lambda: not viewer.busy)
        assert reads == [saved["plant"]] and len(publications) == 1
        assert completions == [(owner, publications[0], None)]
        assert viewer.active_job is None and viewer.results.empty()
        assert viewer.comparison_report is value[0]
        assert viewer.comparison_choose_button.cget("state") == "normal"
        assert _primary_sample(old) == viewer.selected_sample
    finally:
        viewer.close()


def test_explicit_kind_required_and_second_picker_cancel_is_unchanged(
    root, saved, monkeypatch
):
    viewer = viewer_with_left(root, saved)
    assert viewer.comparison_kind.get() == ""
    assert viewer.comparison_choose_button.cget("state") == "disabled"
    assert viewer.compare_path(saved["logging"]) is False
    open_pair(root, viewer, saved["logging"], "logging-period")
    prior = viewer.comparison_report
    monkeypatch.setattr("tkinter.filedialog.askopenfilename", lambda **kwargs: "")
    viewer.comparison_choose_button.invoke()
    assert viewer.comparison_report is prior
    viewer.close()


@pytest.mark.parametrize(
    "kind,name", (("plant-step", "plant"), ("logging-period", "logging"))
)
def test_normal_picker_flow_details_passivity_and_input_identity(
    root, saved, monkeypatch, kind, name
):
    before = {
        key: (path.read_bytes(), path.stat().st_mtime_ns) for key, path in saved.items()
    }
    original_import = builtins.__import__

    def checked_import(module, *args, **kwargs):
        assert not module.startswith("pychrono") and "chrono_vehicle" not in module
        return original_import(module, *args, **kwargs)

    def forbidden(*args, **kwargs):
        pytest.fail("Saved-pair desktop review launched physics, replay or a process")

    monkeypatch.setattr(builtins, "__import__", checked_import)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    for field in ("run_study", "replay_study", "_source", "_code_identity"):
        monkeypatch.setattr(study, field, forbidden)
    viewer = viewer_with_left(root, saved)
    left = viewer.record
    viewer.select(2)
    selected = viewer.selected_sample
    choose_kind(viewer, kind)
    monkeypatch.setattr(
        "tkinter.filedialog.askopenfilename", lambda **kwargs: str(saved[name])
    )
    viewer.comparison_choose_button.invoke()
    wait(root, lambda: not viewer.busy)
    report = viewer.comparison_report
    assert report["comparison_kind"] == kind and report["status"] == "compared"
    assert viewer.record is left and viewer.selected_sample is selected
    assert viewer.comparison_text.cget("state") == "disabled"
    assert report["report_id"][:12] in viewer.comparison_text.get("1.0", "end")
    details = viewer.inspect_comparison()
    text = next(
        child for child in details.winfo_children() if isinstance(child, tk.Text)
    )
    assert text.cget("state") == "disabled"
    assert json.loads(text.get("1.0", "end")) == report
    assert viewer.comparison_window.grab_current() is None
    assert {
        key: (path.read_bytes(), path.stat().st_mtime_ns) for key, path in saved.items()
    } == before
    viewer.close()


def test_failure_kind_change_and_primary_reload_clear_old_pair_and_details(
    root, saved, tmp_path
):
    viewer = viewer_with_left(root, saved)
    open_pair(root, viewer, saved["logging"], "logging-period")
    details = viewer.inspect_comparison()
    old_left = viewer.record
    bad = tmp_path / "invalid.json"
    bad.write_text("{bad", encoding="utf-8")
    assert viewer.compare_path(bad)
    assert viewer.comparison_report is viewer.comparison_json is None
    assert not details.winfo_exists()
    wait(root, lambda: not viewer.busy)
    assert "Comparison failed" in viewer.comparison_text.get("1.0", "end")
    assert viewer.comparison_report is None and viewer.record is old_left
    assert viewer.comparison_details_button.cget("state") == "disabled"
    assert viewer.compare_path(saved["logging"])
    wait(root, lambda: not viewer.busy)
    assert viewer.comparison_report is not None
    details = viewer.inspect_comparison()
    choose_kind(viewer, "plant-step")
    assert viewer.comparison_report is viewer.comparison_json is None
    assert viewer.comparison_right.get() == "Right: no record selected"
    assert not details.winfo_exists()
    assert viewer.compare_path(saved["plant"])
    wait(root, lambda: not viewer.busy)
    details = viewer.inspect_comparison()
    assert viewer.load_path(saved["left"])
    assert viewer.comparison_window is viewer.comparison_report is None
    assert not details.winfo_exists()
    wait(root, lambda: not viewer.busy)
    viewer.open_comparison()
    assert viewer.comparison_kind.get() == "" and viewer.comparison_report is None
    viewer.close()


@pytest.mark.parametrize("condition", ("incompatible", "unavailable"))
def test_inspectable_claim_statuses_are_reports_and_not_load_failures(
    root, saved, tmp_path, monkeypatch, condition
):
    from lapsim.experiments import suspension_compare as comparison

    viewer = viewer_with_left(root, saved)
    if condition == "unavailable":
        monkeypatch.setattr(
            comparison,
            "__file__",
            str(tmp_path / "absent/experiments/suspension_compare.py"),
        )

        def unavailable():
            raise OSError("source unavailable in this runtime")

        monkeypatch.setattr(study, "_implementation_source", unavailable)
    kind = "logging-period" if condition == "incompatible" else "plant-step"
    open_pair(root, viewer, saved["plant"], kind)
    assert viewer.comparison_details_button.cget("state") == "normal"
    text = viewer.comparison_text.get("1.0", "end")
    if condition == "incompatible":
        assert viewer.comparison_report["status"] == "incompatible"
        assert "No numerical result" in text
    else:
        assert viewer.comparison_report["status"] == "compared"
        assert "Comparison recipe: incomplete · ID unavailable" in text
        assert "Saved-fixture endpoint criterion: not applied" in text
    assert "Comparison failed" not in text
    viewer.close()


@pytest.mark.parametrize("invalidate", ("close", "kind"))
def test_late_completion_is_discarded_but_owner_released_and_primary_scrubbing_works(
    root, saved, monkeypatch, invalidate
):
    from lapsim.ui import native_record_viewer as module

    viewer = viewer_with_left(root, saved)
    choose_kind(viewer, "plant-step")
    started, release = threading.Event(), threading.Event()
    reader = module.read_study_record

    def delayed(path):
        if path == saved["plant"]:
            started.set()
            assert release.wait(3)
        return reader(path)

    monkeypatch.setattr(module, "read_study_record", delayed)
    assert viewer.compare_path(saved["plant"])
    assert started.wait(1)
    owner = viewer.active_job
    viewer.step(1)
    assert viewer.index.get() == 1
    viewer.force_kind.set("Computed")
    viewer.change_force()
    assert viewer.compare_path(saved["logging"]) is False
    assert viewer.load_path(saved["left"]) is False
    if invalidate == "close":
        viewer.close_comparison()
        viewer.open_comparison()
    choose_kind(viewer, "logging-period")
    assert viewer.busy and viewer.active_job == owner
    assert viewer.comparison_report is None
    release.set()
    wait(root, lambda: not viewer.busy)
    assert viewer.active_job is None and viewer.comparison_report is None
    assert viewer.comparison_details_button.cget("state") == "disabled"
    assert viewer.comparison_choose_button.cget("state") == "normal"
    assert viewer.compare_path(saved["logging"])
    wait(root, lambda: not viewer.busy)
    assert viewer.comparison_report["comparison_kind"] == "logging-period"
    viewer.close()


def test_parent_close_discards_pending_pair_and_callbacks(root, saved, monkeypatch):
    from lapsim.ui import native_record_viewer as module

    viewer = viewer_with_left(root, saved)
    choose_kind(viewer, "logging-period")
    started, release = threading.Event(), threading.Event()
    reader = module.read_study_record

    def delayed(path):
        started.set()
        assert release.wait(3)
        return reader(path)

    monkeypatch.setattr(module, "read_study_record", delayed)
    assert viewer.compare_path(saved["logging"])
    assert started.wait(1)
    viewer.close()
    release.set()
    viewer.worker.join(timeout=3)
    root.update()
    assert not viewer.worker.is_alive()
    assert viewer.results.empty()
    assert viewer.record is viewer.comparison_window is viewer.comparison_report is None


def test_kind_arrows_wrap_once_clear_old_report_and_preserve_native_space_tab(
    root, saved
):
    viewer = viewer_with_left(root, saved)
    open_pair(root, viewer, saved["plant"], "plant-step")
    details = viewer.inspect_comparison()
    selected = viewer.selected_sample
    first, second = viewer.comparison_kind_buttons
    wait(root, lambda: details.winfo_viewable() and first.winfo_viewable())
    first.focus_force()
    root.update()
    wait(root, lambda: first.focus_get() is first)
    assert first.focus_get() is first
    first.event_generate("<Right>")
    root.update()
    assert viewer.comparison_kind.get() == "logging-period"
    assert first.focus_get() is second
    assert viewer.comparison_report is None and not details.winfo_exists()
    second.event_generate("<Right>")
    root.update()
    assert viewer.comparison_kind.get() == "plant-step" and first.focus_get() is first
    first.event_generate("<Left>")
    root.update()
    assert (
        viewer.comparison_kind.get() == "logging-period" and first.focus_get() is second
    )
    second.event_generate("<Up>")
    root.update()
    assert viewer.comparison_kind.get() == "plant-step"
    first.event_generate("<Down>")
    root.update()
    assert viewer.comparison_kind.get() == "logging-period"
    first.focus_force()
    wait(root, lambda: first.focus_get() is first)
    assert first.focus_get() is first
    first.event_generate("<space>")
    root.update()
    assert viewer.comparison_kind.get() == "plant-step"
    first.event_generate("<Tab>")
    root.update()
    focus = first.focus_get()
    assert focus is not None and focus.winfo_toplevel() is viewer.comparison_window
    focus.event_generate("<Shift-Tab>")
    root.update()
    assert (
        first.focus_get() is not None
        and first.focus_get().winfo_toplevel() is viewer.comparison_window
    )
    assert viewer.selected_sample is selected
    viewer.close()


@pytest.mark.parametrize("dark", (False, True))
@pytest.mark.parametrize("size", ("960x720", "1180x840"))
def test_actions_resize_and_escape_keeps_primary_keyboard_cursor(
    root, saved, dark, size
):
    viewer = viewer_with_left(root, saved, dark=dark)
    viewer.window.geometry(size)
    root.update()
    for button in (
        viewer.open_button,
        viewer.details_button,
        viewer.compare_button,
        viewer.force_menu,
    ):
        assert button.winfo_ismapped()
        assert (
            button.winfo_rootx() + button.winfo_width()
            <= viewer.window.winfo_rootx() + viewer.window.winfo_width()
        )
    pair = viewer.comparison_window
    pair.geometry("720x520")
    root.update()
    for button in (
        *viewer.comparison_kind_buttons,
        viewer.comparison_choose_button,
        viewer.comparison_details_button,
    ):
        assert button.winfo_ismapped()
        assert (
            button.winfo_rootx() + button.winfo_width()
            <= pair.winfo_rootx() + pair.winfo_width()
        )
    pair.focus_force()
    pair.event_generate("<Escape>")
    root.update()
    assert viewer.comparison_window is None and viewer.window.winfo_exists()
    assert viewer.compare_button.focus_get() is viewer.compare_button
    viewer.slider.focus_force()
    viewer.slider.event_generate("<Right>")
    root.update()
    assert viewer.index.get() == 1
    viewer.close()
