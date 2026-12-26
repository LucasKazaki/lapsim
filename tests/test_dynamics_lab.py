"""Desktop maneuver settings and paired-run invariants, including a hosted Tk layout check."""

from dataclasses import replace
from math import radians
import queue

import pytest

from lapsim.dynamics import (
    PlanarEnvironment,
    PlanarRoad,
    PlanarVehicleConfig,
    RectangularGripPatch,
)
from lapsim.ui.dynamics_lab import (
    DynamicsLab,
    SYNTHETIC_CONFIG,
    ManeuverSettings,
    run_maneuver_pair,
)
from lapsim.experiments.dynamics_record import DynamicsComparisonRecord


def example_settings() -> ManeuverSettings:
    return ManeuverSettings(
        config=PlanarVehicleConfig(**SYNTHETIC_CONFIG),
        initial_speed_mps=12.0,
        steering_angle_rad=radians(1.0),
        duration_s=1.0,
        output_step_s=0.01,
        torque_a_nm=(0.0, 0.0, 120.0, 120.0),
        torque_b_nm=(0.0, 0.0, 110.0, 130.0),
    )


def test_history_worker_starts_once_even_if_entry_is_late(monkeypatch) -> None:
    from lapsim.ui import dynamics_lab

    calls = []

    def read(run_id, *, progress):
        calls.append(run_id)
        return "verified", {"run_id": run_id}

    monkeypatch.setattr(dynamics_lab, "verify_lab_record", read)
    first = dynamics_lab._HistoryJob("a" * 64)
    assert first.claim()  # launch failed and revoked ownership
    first.run()
    assert not calls and first.result is None

    retry = dynamics_lab._HistoryJob("b" * 64)
    retry.run()
    assert not retry.claim()
    retry.run()
    assert calls == ["b" * 64]
    assert retry.result == ("verified", {"run_id": "b" * 64})


def test_cancel_before_history_claim_skips_reader(monkeypatch) -> None:
    from lapsim.ui import dynamics_lab

    job = dynamics_lab._HistoryJob("a" * 64)
    monkeypatch.setattr(dynamics_lab, "verify_lab_record", lambda *a, **kw: pytest.fail("read"))
    assert job.request_cancel()
    assert not job.request_cancel()
    job.run()
    assert job.cancelled and not job.request_cancel()
    assert job.result is job.error is job.progress is None


@pytest.mark.parametrize("after_last_step", [False, True])
def test_cancel_owns_history_until_acknowledged(monkeypatch, after_last_step) -> None:
    from lapsim.ui import dynamics_lab

    job = dynamics_lab._HistoryJob("a" * 64)

    def read(run_id, *, progress):
        progress("A", 1, 1)
        progress("B", int(after_last_step), 1)
        assert job.progress == ("B", int(after_last_step), 1)
        assert job.request_cancel() and not job.request_cancel()
        assert not job.cancelled and job.result is None
        if not after_last_step:
            progress("B", 1, 1)
            pytest.fail("worker continued after the cancellation checkpoint")
        return "verified", {"run_id": run_id}

    monkeypatch.setattr(dynamics_lab, "verify_lab_record", read)
    job.run()
    assert job.cancelled and job.progress == ("B", 1, 1)
    assert job.result is job.error is None


def test_completed_history_cannot_be_relabelled_as_cancelled(monkeypatch) -> None:
    from lapsim.ui import dynamics_lab

    job = dynamics_lab._HistoryJob("b" * 64)
    result = ("verified", {"run_id": job.run_id})
    monkeypatch.setattr(dynamics_lab, "verify_lab_record", lambda run_id, *, progress: result)
    job.run()
    assert not job.request_cancel()
    assert not job.cancelled and not job.cancel_requested and job.result is result


def test_comparison_cancel_before_start_retires_only_that_worker(monkeypatch) -> None:
    from concurrent.futures import CancelledError
    from lapsim.ui import dynamics_lab

    job = dynamics_lab._ComparisonJob(example_settings(), "prior")
    monkeypatch.setattr(dynamics_lab, "run_maneuver_pair", lambda *a, **kw: pytest.fail("solver ran"))
    assert job.request_cancel() and not job.request_cancel()
    job.run()
    assert job.cancelled and not job.committing and not job.published
    assert job.result[:3] == (None, None, None) and isinstance(job.result[3], CancelledError)
    original = job.result
    job.run()
    assert not job.request_cancel() and job.result is original


def test_comparison_commit_excludes_cancel_even_when_disk_refuses(tmp_path, monkeypatch) -> None:
    from lapsim.ui import dynamics_lab
    from lapsim.experiments import dynamics_record

    monkeypatch.setattr(dynamics_lab, "default_dynamics_run_directory", lambda: tmp_path)
    job = dynamics_lab._ComparisonJob(replace(example_settings(), duration_s=0.02), "prior")

    def refuse(stage, destination):
        assert job.committing and not job.published and not job.request_cancel()
        assert stage.is_file() and not destination.exists()
        raise OSError("cannot publish")

    monkeypatch.setattr(dynamics_record.os, "replace", refuse)
    job.run()
    assert isinstance(job.result[3], OSError) and str(job.result[3]) == "cannot publish"
    assert not job.cancelled and not job.published and not job.request_cancel()
    assert not list(tmp_path.iterdir())


def test_default_pair_uses_same_total_request_and_initial_state() -> None:
    settings = example_settings()
    assert sum(settings.torque_a_nm) == sum(settings.torque_b_nm)
    first, second = run_maneuver_pair(settings)
    assert first.times_s == second.times_s
    assert first.states[0] == second.states[0]
    assert len(first.states) == settings.step_count + 1
    assert second.states[-1].yaw_rate_rad_s > first.states[-1].yaw_rate_rad_s


def test_zero_step_maneuver_and_unequal_request_are_rejected() -> None:
    settings = example_settings()
    with pytest.raises(ValueError, match="1 to 2000 steps"):
        replace(settings, duration_s=1e-12)
    with pytest.raises(ValueError, match="equal total wheel torque"):
        replace(settings, torque_b_nm=(0.0, 0.0, 110.0, 131.0))


def test_unknown_scenario_is_rejected() -> None:
    with pytest.raises(ValueError, match="A or B"):
        example_settings().controls("C")


def test_pair_uses_identical_wind_and_contact_patch_for_both_scenarios() -> None:
    settings = replace(
        example_settings(),
        environment=PlanarEnvironment(
            wind_world_x_mps=-5.0,
            drag_area_m2=0.8,
            road=PlanarRoad(patches=(
                RectangularGripPatch(-1.0, 1.0, -1.0, 0.0, 0.6),
            )),
        ),
    )
    first, second = run_maneuver_pair(settings)
    for run in (first, second):
        initial = run.evaluations[0]
        assert initial.apparent_air_speed_mps == pytest.approx(17.0)
        assert initial.aero_body_force_x_n < 0.0
        assert [wheel.road_friction_multiplier for wheel in initial.wheels] == [
            1.0, 0.6, 1.0, 0.6,
        ]
        assert run.road_valid
    assert first.evaluations[0].aero_body_force_x_n == second.evaluations[0].aero_body_force_x_n


def test_lab_worker_saves_exact_ab_conditions(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(
        "lapsim.ui.dynamics_lab.default_dynamics_run_directory", lambda: tmp_path,
    )
    lab = DynamicsLab.__new__(DynamicsLab)
    lab.result_queue = queue.Queue()
    settings = example_settings()
    lab._calculate(settings)
    returned_settings, runs, record_id, error = lab.result_queue.get_nowait()
    assert error is None
    assert returned_settings == settings
    assert runs is not None
    record = DynamicsComparisonRecord.load(tmp_path / f"{record_id}.json")
    payload = record.to_dict()
    assert payload["inputs"]["environment"]["drag_area_m2"] == 0.0
    assert payload["runs"]["A"]["states"][-1]["yaw_rate_rad_s"] == pytest.approx(
        runs[0].states[-1].yaw_rate_rad_s,
    )


def test_display_tracks_effective_inputs_across_edits_and_reverts():
    """Use real Tcl traces, including intermediate edits that aren't numbers."""
    import tkinter as tk
    from lapsim.ui.dynamics_lab import DynamicsLab, SYNTHETIC_CONFIG

    interp = tk.Tcl()

    def field(value):
        return tk.StringVar(interp, value=str(value))

    lab = object.__new__(DynamicsLab)
    lab.settings = None
    lab.config_vars = {k: field(v) for k, v in SYNTHETIC_CONFIG.items()}
    lab.maneuver_vars = dict(
        initial_speed_mps=field(12), steering_angle_deg=field(1),
        duration_s=field(0.2), output_step_s=field(0.01),
    )
    lab.torque_vars = {
        label: tuple(field(t) for t in row)
        for label, row in (("A", (0, 0, 120, 120)), ("B", (0, 0, 110, 130)))
    }
    lab.environment_vars = dict(
        wind_world_x_mps=field(0), wind_world_y_mps=field(0), air_density_kgpm3=field(1.225),
        drag_area_m2=field(0.8), base_friction_multiplier=field(1), x_min_m=field(-1),
        x_max_m=field(1), y_min_m=field(-1), y_max_m=field(0), patch_friction_multiplier=field(0.6),
    )
    lab.equal_total = tk.BooleanVar(interp, value=True)
    lab.patch_enabled = tk.BooleanVar(interp, value=False)
    lab.status = field("Ready")
    lab.view_note = field("")
    lab._watch_inputs()
    lab.settings = lab._read_settings()
    lab.status.set("Saved A/B")
    assert lab.view_note.get() == ""
    lab.environment_vars["x_min_m"].set(-2)  # ignored while disabled
    assert lab.view_note.get() == ""
    for var, new in (
        (lab.config_vars["mass_kg"], "320"),
        (lab.maneuver_vars["duration_s"], "."),
        (lab.environment_vars["wind_world_x_mps"], "-5"),
        (lab.patch_enabled, True),
        (lab.equal_total, False),
        (lab.torque_vars["A"][0], "1"),
        (lab.torque_vars["B"][3], "131"),
    ):
        original = var.get()
        var.set(new)
        assert "Inputs changed" in lab.view_note.get()
        assert lab.status.get() == "Saved A/B"
        var.set(original)
        assert lab.view_note.get() == ""
    lab.config_vars["mass_kg"].set("300.00")
    assert lab.view_note.get() == ""
    lab.config_vars["mass_kg"].set("320")
    lab.settings = lab._read_settings()
    lab.status.set("Saved new A/B")
    assert lab.view_note.get() == ""
    lab._unwatch_inputs()
    assert not lab.config_vars["mass_kg"].trace_info()


@pytest.mark.parametrize("dpi", [96, 120])
def test_lab_compact_replay_and_configuration(
    tmp_path, monkeypatch, record_testsuite_property, dpi: int,
) -> None:
    """Map both windows at the smallest sizes, including a real saved pair."""
    import json
    import time
    import tkinter as tk
    from tkinter import font

    from lapsim.experiments.dynamics_record import default_dynamics_run_directory

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    directory = default_dynamics_run_directory()
    assert directory.is_relative_to(tmp_path)
    try:
        root = tk.Tk()
    except tk.TclError as error:
        pytest.skip(f"Tk display unavailable: {error}")
        return
    root.withdraw()
    original = root.tk.call("tk", "scaling")
    errors: list[str] = []
    root.report_callback_exception = lambda _kind, error, _tb: errors.append(str(error))

    def fits(widget, *, natural=True):
        assert widget.winfo_viewable(), widget
        w, h = widget.winfo_width(), widget.winfo_height()
        x, y = widget.winfo_rootx(), widget.winfo_rooty()
        assert min(w, h) > 1
        if natural:
            assert w >= widget.winfo_reqwidth(), (widget, w, widget.winfo_reqwidth())
            assert h >= widget.winfo_reqheight(), (widget, h, widget.winfo_reqheight())
        parent = widget
        while parent is not widget.winfo_toplevel():
            parent = parent.master
            assert 0 <= x - parent.winfo_rootx() <= parent.winfo_width() - w, (widget, parent)
            assert 0 <= y - parent.winfo_rooty() <= parent.winfo_height() - h, (widget, parent)
        return [w, h]

    try:
        if root.winfo_screenwidth() < 1024 or root.winfo_screenheight() < 768:
            pytest.skip("Compact lab needs a 1024 × 768 display.")
        root.tk.call("tk", "scaling", dpi / 72)
        scale = float(root.tk.call("tk", "scaling"))
        assert scale * 72 == pytest.approx(dpi, abs=1)
        lab = DynamicsLab(root)
        lab.window.geometry("984x666+12+8")
        root.update()
        assert (lab.window.winfo_width(), lab.window.winfo_height()) == (984, 666)
        assert lab.compact_layout
        for control in (lab.run_button, lab.history_button, lab.native_record_button,
                        lab.native_note, lab.component_study_button, lab.control_study_button):
            fits(control)

        assert lab.save_draft_button is not None
        fits(lab.save_draft_button)
        lab.save_draft_button.invoke()
        root.update()
        fits(lab.draft_notice_label)
        assert lab.draft_notice.get().startswith("Saved ") and lab._comparison is None
        assert lab.settings is None and not directory.exists()
        lab.open_draft = lambda _snapshot: pytest.fail("Preview must not create a lab")
        lab.drafts_button.invoke()
        root.update()
        dialog = lab.draft_dialog
        assert dialog is not None
        dialog.geometry("520x390+12+8")
        root.update()
        assert lab.resume_button.cget("state") == "disabled"
        lab.draft_list.selection_set(0)
        lab.draft_list.event_generate("<<ListboxSelect>>")
        root.update()
        for button in (lab.resume_button, lab.cancel_draft_button):
            fits(button)
        fits(lab.draft_list, natural=False)
        fits(lab.draft_preview, natural=False)
        assert lab.resume_button.cget("state") == "normal"
        assert lab.draft_preview.cget("state") == "disabled"
        assert len(lab.draft_preview.get("1.0", "end-1c").splitlines()) == 35
        lab.draft_preview.yview_moveto(1)
        root.update()
        assert lab.draft_preview.yview()[1] == 1
        lab.cancel_draft_button.invoke()
        root.update()
        assert not dialog.winfo_exists() and not errors
        lab.open_draft = None

        def finish_worker():
            job = lab._comparison
            assert job is not None and job.worker is not None
            deadline = time.monotonic() + 25
            while lab._comparison is job and not errors and time.monotonic() < deadline:
                root.update()
                time.sleep(0.01)
            root.update()
            assert not errors and lab._comparison is None and not job.worker.is_alive(), errors

        lab.maneuver_vars["duration_s"].set("0.2")
        lab.config_vars["mass_kg"].set("320")
        lab.patch_enabled.set(True)
        lab.run_button.invoke()
        finish_worker()
        path, = directory.glob("*.json")
        before = path.read_bytes(), path.stat().st_mtime_ns
        assert lab.settings is not None and lab.settings.config.mass_kg == 320
        lab.config_vars["mass_kg"].set("325")
        root.update()
        fits(lab.status_label)
        fits(lab.view_notice)
        assert lab.view_note.get()
        assert lab.canvas is not None
        lab.canvas.draw()
        chart = fits(lab.canvas.get_tk_widget(), natural=False)
        renderer = lab.canvas.get_renderer()
        for ax in (lab.ax_path, lab.ax_yaw, lab.ax_slip, lab.ax_car):
            outer = ax.get_tightbbox(renderer)
            assert 0 <= outer.x0 < outer.x1 <= renderer.width
            assert 0 <= outer.y0 < outer.y1 <= renderer.height
        assert lab.history_button is not None
        lab.history_button.invoke()
        root.update()
        view = lab._history
        assert view is not None
        view.window.geometry("920x640+16+12")
        root.update()
        assert (view.window.winfo_width(), view.window.winfo_height()) == (920, 640)
        view.latest_button.invoke()
        root.update()
        assert view.entry.get() == path.stem
        id_px = font.Font(root=root, font=view.entry.cget("font")).measure(path.stem)
        assert view.entry.winfo_width() > id_px, (view.entry.winfo_width(), id_px)
        view.recent_button.invoke()
        root.update()
        picker = view.picker
        assert picker is not None
        fits(picker.listbox, natural=False)
        fits(picker.cancel_button)
        fits(picker.use_button)
        picker.use_button.invoke()
        root.update()
        assert not view.choosing and view.entry.get() == path.stem
        view.verify_button.invoke()
        finish_worker()
        cursor = view.cursor
        assert cursor is not None and path.stem[:12] in view.report_title.get()
        cursor.tabs.select(2)
        cursor.scale.set(14)
        root.update()
        for control in (view.verify_button, view.copy_button, view.latest_button,
                        view.recent_button, view.browse_button, view.status_label,
                        view.title_label, view.legend_label, view.canvas,
                        cursor.previous_change_button, cursor.previous_button, cursor.next_button,
                        cursor.next_change_button, cursor.change_label, cursor.clock_label):
            fits(control)
        assert "Sample 14 / 20" in cursor.clock.get()
        grip = fits(cursor.grip.canvas)
        assert grip == [384, 154]
        cursor.tabs.select(1)
        root.update()
        table = fits(cursor.details, natural=False)
        cursor.details.xview_moveto(1)
        root.update()
        assert cursor.details.xview()[1] == 1
        assert view.cursor is cursor and cursor.scale.get() == 14
        assert before == (path.read_bytes(), path.stat().st_mtime_ns)
        assert lab.config_vars["mass_kg"].get() == "325"
        fits(lab.drafts_button)
        for choice in ("cancel", "discard"):
            deadline = time.monotonic() + 5

            def answer(action=choice):
                dialog = lab.close_dialog
                try:
                    if (
                        dialog is None or not dialog.winfo_viewable()
                        or dialog.grab_current() != dialog
                        or not all(lab.close_buttons[key].winfo_viewable()
                                   for key in ("save", "discard", "cancel"))
                    ):
                        assert time.monotonic() < deadline, "Draft prompt did not become ready"
                        root.after(30, answer)
                        return
                    for button in lab.close_buttons.values():
                        fits(button)
                    lab.close_buttons[action].invoke()
                except Exception:
                    if dialog is not None and dialog.winfo_exists():
                        dialog.destroy()
                    raise

            root.after(30, answer)
            lab.close()
            root.update()
            if choice == "cancel":
                assert not lab._closed and lab.config_vars["mass_kg"].get() == "325"
                assert before == (path.read_bytes(), path.stat().st_mtime_ns)
        assert not errors and lab._closed, errors
        record_testsuite_property(f"lab_layout_{dpi}", json.dumps(dict(
            pixels_per_point=scale, chart=chart, grip=grip, table=table, id_px=id_px,
        )))
    finally:
        root.tk.call("tk", "scaling", original)
        root.destroy()
