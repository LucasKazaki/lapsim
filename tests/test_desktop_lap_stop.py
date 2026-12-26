"""Centerline Stop owns the decision to save for exactly one worker."""

import json
from queue import Queue
import time

import pytest

from lapsim.ui import app
from lapsim.ui.course_catalog import COURSE_OPTIONS, SYNTHETIC_DEMO_COURSE_ID, load_course


def test_stop_and_save_exclude_each_other():
    stopped = app._LapJob("single")
    assert stopped.request_stop()
    assert not stopped.request_stop()
    with pytest.raises(app._LapStopped):
        stopped.check_stop(before_save=True)
    saving = app._LapJob("single")
    saving.check_stop(before_save=True)
    assert not saving.request_stop()
    assert not app._LapJob("comparison").request_stop()
    assert not app._LapJob("single", closing=True).request_stop()
    assert not app._LapJob("single", prompting=True).request_stop()


@pytest.mark.parametrize("phase", ["constraints", "first cell"])
def test_real_lap_halts_before_save(phase):
    # Observe the real worker at its synchronous progress callback. No Tk
    # objects are needed for this solver-level boundary test.
    window = app.LapSimDesktop.__new__(app.LapSimDesktop)
    window.course_spec = next(
        c for c in COURSE_OPTIONS if c.course_id == SYNTHETIC_DEMO_COURSE_ID
    )
    window.track = load_course(window.course_spec.course_id)
    window.result_queue = Queue()
    window.run_in_progress = True
    vehicle, manifest = window._vehicle_for_profile("repository_baseline", None)
    window._vehicle_for_profile = lambda *_: (vehicle, manifest)
    saves = []
    window._save_run_record = lambda **kwargs: saves.append(kwargs)
    requests = []

    def observe(_name, _phase, track, snapshot):
        if (track is None) == (phase == "constraints") and not requests:
            requests.append(window._lap_job.request_stop())

    window._queue_live_progress = observe
    window._start_lap_worker(
        "single", target=window._calculate_single,
        args=("repository_baseline", "Baseline", None, 5.0, 0.8),
    )
    job = window._lap_job
    job.worker.join(30)
    assert not job.worker.is_alive()
    assert window.result_queue.get_nowait() is job.terminal
    assert window.result_queue.empty()
    assert isinstance(job.terminal[2], app._LapStopped), job.terminal
    assert requests == [True] and not job.saving and not saves
    if phase == "constraints":
        assert job.accepted is None and vehicle.time_s == 0
    else:
        assert job.accepted.cell_index == 0
        assert job.accepted.elapsed_time_s == vehicle.time_s > 0
        assert job.accepted.total_distance_m == vehicle.distance_m > 0


@pytest.mark.parametrize("action", ["stop", "finish and close", "last cell"])
def test_step_job_obeys_accepted_boundaries(action, tmp_path, monkeypatch):
    # Use the real solver, bounded display queue, save and worker. In the
    # last-cell case every nonterminal boundary must yield exactly once.
    monkeypatch.setattr(app, "default_run_directory", lambda: tmp_path)
    window = app.LapSimDesktop.__new__(app.LapSimDesktop)
    window.course_spec = next(
        c for c in COURSE_OPTIONS if c.course_id == SYNTHETIC_DEMO_COURSE_ID
    )
    window.track = load_course(window.course_spec.course_id)
    window.course_source_json = json.dumps(
        app.course_source_metadata(window.course_spec, window.track)
    )
    window.result_queue = Queue()
    window.progress_queue = Queue(maxsize=1)
    window.run_in_progress = True
    window._start_lap_worker(
        "single", target=window._calculate_single, stepping=True,
        args=("repository_baseline", "Baseline", None, 5.0, 0.8),
    )
    job = window._lap_job
    assert job is not None and job.worker is not None
    deadline = time.monotonic() + 40
    accepted = []
    try:
        for index in range(391 if action == "last cell" else 2):
            while True:
                item = window.progress_queue.get(timeout=max(0, deadline - time.monotonic()))
                if item[2] is not None:
                    break
            snapshot = item[3]
            assert job.accepted is snapshot and job.paused
            assert snapshot.cell_count == 392 and snapshot.cell_index == index
            assert job.worker.is_alive() and not job.saving
            assert window.result_queue.empty()
            assert snapshot.elapsed_time_s > (accepted[-1].elapsed_time_s if index else 0)
            accepted.append(snapshot)
            if index == 0:
                job.prompting = True
                assert not job.advance() and not job.advance(resume=True)
                assert not job.request_stop()
                job.prompting = False
                assert job.paused and job.accepted is snapshot
                assert not list(tmp_path.iterdir())
            if index == 1 and action != "last cell":
                if action == "stop":
                    assert job.request_stop()
                else:
                    job.finish_and_close()
                break
            assert job.advance()
        job.worker.join(timeout=max(0, deadline - time.monotonic()))
        assert not job.worker.is_alive() and not job.paused
    finally:
        if job.worker.is_alive():
            job.request_stop()
            job.worker.join(5)
    assert window.result_queue.get_nowait() is job.terminal
    assert window.result_queue.empty()
    assert job.terminal is not None and job.accepted is not None
    assert not job.advance() and not job.advance(resume=True)
    if action == "stop":
        assert isinstance(job.terminal[2], app._LapStopped)
        assert job.accepted is accepted[-1] and not job.saving
        assert window.progress_queue.empty() and not list(tmp_path.iterdir())
    else:
        assert job.terminal[2] is None, job.terminal
        assert job.saving and job.accepted.cell_index == 391
        assert job.closing == (action == "finish and close")
        assert window.progress_queue.get_nowait()[3] is job.accepted
        (record_path,) = tmp_path.iterdir()
        assert job.terminal[1] is not None
        receipt = job.terminal[1][-1]
        assert record_path == receipt.path
        saved = json.loads(record_path.read_bytes())
        assert saved["result"]["status"] == "completed"
        assert saved["telemetry"]["sample_count"] == 392
