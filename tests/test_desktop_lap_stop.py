"""Centerline Stop owns the decision to save for exactly one worker."""

from queue import Queue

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
