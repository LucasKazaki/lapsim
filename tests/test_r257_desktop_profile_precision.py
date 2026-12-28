"""R257 desktop source regression. No Tk root, real worker, lap or run file."""
from dataclasses import asdict, replace
import json
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from lapsim.profiles import adapter, snapshot_vehicle_config
from lapsim.ui import app as ui
from lapsim.ui.garage import CAR_INPUT_KEYS, ProfileStore
from lapsim.ui.presets import VehicleSetup, make_prius_benchmark


PRIUS = "prius_2026_le"
BASE = "repository_baseline"
DEFAULT = VehicleSetup(torque_request_fraction=0.8)
PRECISE = VehicleSetup(
    mass_kg=1404.77556989123, peak_power_kw=153.1234567890123,
    wheelbase_m=2.75081234567891, tire_radius_m=0.332912345678901,
    tire_mu=0.956789123456789, drag_area_m2=0.591234567890123,
    top_speed_kph=180.1234567890123, torque_request_fraction=0.8,
)


class Var:
    def __init__(self, value=""):
        self.set(value)

    def set(self, value):
        self.value = str(value)

    def get(self):
        return self.value

    def trace_add(self, *_):
        pass


class AtRecordBoundary(Exception):
    """Stop before constructing a run record."""


def fields(d):
    return {key: float(d.inputs[key].get()) for key in CAR_INPUT_KEYS}


def car(setup):
    return {key: getattr(setup, key) for key in CAR_INPUT_KEYS}


@pytest.fixture
def desktop(monkeypatch, tmp_path):
    store = ProfileStore(tmp_path / "profiles.json")
    spec = next(c for c in ui.COURSE_OPTIONS if c.course_id == ui.SYNTHETIC_DEMO_COURSE_ID)
    monkeypatch.setattr(ui, "COURSE_OPTIONS", (spec,))
    monkeypatch.setattr(ui, "default_run_directory", lambda: tmp_path / "runs")
    monkeypatch.setattr(ui, "load_imported_course_catalog", lambda _: ({}, ()))
    monkeypatch.setattr(ui, "ProfileStore", lambda: store)
    monkeypatch.setattr(adapter, "default_bundle_dir", lambda: None)
    monkeypatch.setattr(adapter, "_code_identity", lambda: (None, None))

    def widgets(d):
        d.initial = fields(d)
        d.car_entries = {key: Mock() for key in CAR_INPUT_KEYS}
        d.status_text = Var()
        for name in ("profile_menu", "compare_a_menu", "compare_b_menu"):
            setattr(d, name, {"menu": Mock()})

    monkeypatch.setattr(ui, "tk", NS(StringVar=Var, BooleanVar=Var, DoubleVar=Var))
    monkeypatch.setattr(ui, "messagebox", NS(showerror=Mock(), showinfo=Mock()))
    monkeypatch.setattr(ui, "simpledialog", NS(askstring=Mock()))
    monkeypatch.setattr(ui.LapSimDesktop, "_build_window", widgets)
    monkeypatch.setattr(ui.LapSimDesktop, "_apply_theme", lambda self: None)
    monkeypatch.setattr(ui, "threading", NS(Thread=Mock()))
    monkeypatch.setattr(ui, "prepare_one_lap_constraints",
                        Mock(return_value=NS(braking_speed_ceiling_mps=(10.0,))))
    monkeypatch.setattr(ui, "run_one_lap", Mock(return_value=NS(completed=False)))
    monkeypatch.setattr(ui, "capture_lap_run", Mock(side_effect=AtRecordBoundary))
    d = ui.LapSimDesktop(Mock())
    d._set_busy = Mock()
    d._begin_live_calculation = Mock()
    d.inputs["torque_request_percent"].set("80")
    return d


def observe(d, profile, *, compare):
    """Inspect the selected car at dispatch, solver entry and record handoff."""
    thread = ui.threading.Thread
    for spy in (thread, ui.run_one_lap, ui.capture_lap_run):
        spy.reset_mock()
    if compare:
        d.compare_a_var.set(d.profile_id_to_display[profile])
        d.compare_b_var.set(d.profile_id_to_display[PRIUS if profile == BASE else BASE])
        d._start_comparison()
    else:
        d._start_run()
    thread.assert_called_once()
    thread.return_value.start.assert_called_once_with()
    worker = thread.call_args.kwargs
    assert worker["target"] == (d._calculate_comparison if compare else d._calculate_single)
    args = worker["args"]
    selected, _, setup = args[0][0] if compare else args[:3]
    assert selected == profile
    assert args[-3:] == (1.0, 0.8, 1.0)

    # Drive the real handler synchronously up to the first capture call.
    worker["target"](*args)
    kind, payload, error = d.result_queue.get_nowait()
    assert kind == ("comparison" if compare else "single")
    assert payload is None and isinstance(error, AtRecordBoundary), error
    ui.run_one_lap.assert_called_once()
    ui.capture_lap_run.assert_called_once()
    solver = ui.run_one_lap.call_args
    call = ui.capture_lap_run.call_args
    vehicle = call.kwargs["actual_vehicle"]
    assert solver.args[0] is vehicle
    assert solver.kwargs["torque_request_fraction"] == 0.8
    settings = call.args[2].to_dict()
    assert settings["profile_id"] == profile
    assert settings["driver"]["torque_request_fraction"] == 0.8
    assert settings["conditions"]["road_grip_multiplier"] == 1.0
    assert settings["solver"]["requested_maximum_cell_length_m"] == 1.0
    return setup, snapshot_vehicle_config(vehicle), call.kwargs["user_overrides"]


def expected(setup, override):
    vehicle = make_prius_benchmark(setup)
    ui.apply_uniform_road_grip(vehicle, 1.0)
    return setup, snapshot_vehicle_config(vehicle), override


def both(d, profile, wanted):
    assert observe(d, profile, compare=False) == wanted
    assert observe(d, profile, compare=True) == wanted


def save(d, name, setup):
    ui.simpledialog.askstring.return_value = name
    d._save_profile()
    stored = ProfileStore(d.profile_store.path).list_profiles()
    saved, = (p for p in stored if p.name == name)
    assert saved.profile_id.startswith("user:")
    assert saved.inputs == car(setup)
    assert saved.setup(0.8) == setup
    assert d.profile_display_to_id[d.profile_var.get()] == saved.profile_id
    assert fields(d) == car(setup)
    return saved.profile_id


def test_untouched_prius_80(desktop):
    d = desktop
    assert d.compare_a_var.get() == d.profile_id_to_display[PRIUS]
    assert d.compare_b_var.get() == d.profile_id_to_display[BASE]
    assert len(CAR_INPUT_KEYS) == 7
    assert d.initial == fields(d) == car(DEFAULT)
    assert DEFAULT.peak_power_kw == 144.665775168
    assert d._read_run_inputs() == (DEFAULT, 1.0, 0.8)
    both(d, PRIUS, expected(DEFAULT, None))


def test_precise_saved_reselection(desktop):
    d = desktop
    for key, value in car(PRECISE).items():
        d.inputs[key].set(repr(value))
    profile = save(d, "Precise", PRECISE)
    previous = d.profile_store.path.read_bytes()
    d._select_profile(PRIUS)
    d._refresh_profile_menus()
    d._select_profile(profile)
    assert fields(d) == car(PRECISE)
    both(d, profile, expected(PRECISE, asdict(PRECISE)))
    assert d.profile_store.path.read_bytes() == previous


def test_explicit_power_edit(desktop):
    d = desktop
    edited = replace(DEFAULT, peak_power_kw=144.7)
    d.inputs["peak_power_kw"].set("144.7")
    assert fields(d) == car(edited)
    assert observe(d, PRIUS, compare=False) == expected(edited, asdict(edited))
    assert observe(d, PRIUS, compare=True) == expected(DEFAULT, None)
    profile = save(d, "Edited", edited)
    both(d, profile, expected(edited, asdict(edited)))


def test_switch_and_default_clone_provenance(desktop):
    d = desktop
    clone = save(d, "Exact clone", DEFAULT)
    d.inputs["mass_kg"].set("1500")
    d._select_profile(BASE)
    d._select_profile(clone)
    assert fields(d) == car(DEFAULT)
    both(d, clone, expected(DEFAULT, asdict(DEFAULT)))
    d._select_profile(PRIUS)
    both(d, PRIUS, expected(DEFAULT, None))


def test_existing_profile_keeps_its_stored_values(desktop):
    d = desktop
    historical = replace(DEFAULT, mass_kg=1404.776, peak_power_kw=144.7, wheelbase_m=2.7508)
    item = {"profile_id": "user:legacy", "name": "Legacy", "inputs": car(historical)}
    original = json.dumps({"schema_version": 1, "profiles": [item]}).encode()
    d.profile_store.path.write_bytes(original)
    d._refresh_profile_menus()
    d._select_profile("user:legacy")
    both(d, "user:legacy", expected(historical, asdict(historical)))
    assert d.profile_store.path.read_bytes() == original


def test_read_only_baseline(desktop):
    d = desktop
    d._select_profile(BASE)
    for entry in d.car_entries.values():
        entry.configure.assert_called_with(state="disabled")
    assert d._read_run_inputs() == (None, 1.0, 0.8)
    vehicle, _ = ui.build_vehicle(BASE)
    ui.apply_uniform_road_grip(vehicle, 1.0)
    both(d, BASE, (None, snapshot_vehicle_config(vehicle), None))
    d._save_profile()
    ui.messagebox.showinfo.assert_called_once()
    ui.simpledialog.askstring.assert_not_called()
    assert not d.profile_store.path.exists()
    d._select_profile(PRIUS)
    for entry in d.car_entries.values():
        entry.configure.assert_called_with(state="normal")


@pytest.mark.parametrize(("key", "value", "reason"), [
    pytest.param("torque_request_percent", "101", "Driver request", id="request"),
    pytest.param("road_grip_percent", "1e-322", "road grip", id="grip-underflow"),
    pytest.param("road_grip_percent", "nan", "road grip", id="grip"),
    pytest.param("solver_step_m", "0", "Cell size", id="grid"),
    pytest.param("solver_step_m", "0.01", "5000-cell", id="cap"),
])
def test_invalid_settings_block_both(desktop, key, value, reason):
    desktop.inputs[key].set(value)
    for action in (desktop._start_run, desktop._step_lap, desktop._start_comparison):
        ui.messagebox.showerror.reset_mock()
        action()
        if key in ("torque_request_percent", "solver_step_m"):
            _spy(ui.messagebox.showerror).assert_not_called()
            assert reason in desktop.status_text.get()
        else:
            ui.messagebox.showerror.assert_called_once()
            assert reason in ui.messagebox.showerror.call_args.args[1]
        ui.threading.Thread.assert_not_called()


@pytest.mark.parametrize("key", CAR_INPUT_KEYS)
def test_switch_only_prompts_for_different_car_and_changed_text(desktop, key):
    d = desktop
    d._confirm_profile_switch = Mock()
    original = d.inputs[key].get()
    d.inputs[key].set("1e-")
    d._request_profile_switch(PRIUS)
    d._confirm_profile_switch.assert_not_called()
    d._request_profile_switch(BASE)
    d._confirm_profile_switch.assert_called_once_with(BASE, d.profile_var.get(), d._car_text())
    assert d.inputs[key].get() == "1e-" and not d._switching_profile
    d.inputs[key].set(original)
    d._request_profile_switch(BASE)
    d._confirm_profile_switch.assert_called_once()
    assert d.profile_var.get() == d.profile_id_to_display[BASE]


def test_switch_save_uses_only_car_fields_and_keeps_requested_destination(desktop):
    d = desktop
    target = d.profile_store.save("Target", PRECISE)
    d._refresh_profile_menus()
    d.inputs["solver_step_m"].set("1e-")
    d.inputs["torque_request_percent"].set("200")
    d.inputs["peak_power_kw"].set("144.7000")
    d._confirm_profile_switch = lambda *args: d._finish_profile_switch(*args, " New vehicle ")
    d._request_profile_switch(target.profile_id)
    saved, copy = d.profile_store.list_profiles()
    assert saved == target and copy.name == "New vehicle" and copy.profile_id != target.profile_id
    assert copy.inputs == car(replace(DEFAULT, peak_power_kw=144.7))
    assert d.profile_var.get() == d.profile_id_to_display[target.profile_id]
    assert fields(d) == car(PRECISE)
    assert d.inputs["solver_step_m"].get() == "1e-" and d.inputs["torque_request_percent"].get() == "200"


def test_missing_destination_and_late_edit_keep_draft(desktop):
    d = desktop
    target = d.profile_store.save("Removed", PRECISE)
    d._refresh_profile_menus()
    d.profile_store.delete(target.profile_id)
    prior = d.profile_var.get(), d._car_text()
    d._request_profile_switch(target.profile_id)
    assert (d.profile_var.get(), d._car_text()) == prior
    assert "changed" in d.status_text.get()
    d.inputs["mass_kg"].set("1800")

    def late_change(*args):
        d._request_profile_switch(PRIUS)
        d.inputs["mass_kg"].set("1900")
        d._finish_profile_switch(*args, "Stale")

    d._confirm_profile_switch = late_change
    d._request_profile_switch(BASE)
    assert d.profile_var.get() == prior[0] and d.inputs["mass_kg"].get() == "1900"
    assert "Inputs changed" in d.status_text.get() and not d._switching_profile
    assert not d.profile_store.list_profiles()


def test_switch_unavailable_source_car_fails_before_saving(desktop, monkeypatch):
    d = desktop
    d.inputs["mass_kg"].set("1510")
    prior = d.profile_var.get(), d._car_text()
    monkeypatch.setattr(ui, "build_vehicle", Mock(side_effect=ValueError("car unavailable")))
    d._confirm_profile_switch = lambda *args: d._finish_profile_switch(*args, "No copy")
    d._request_profile_switch(BASE)
    assert "car unavailable" in d.status_text.get()
    assert (d.profile_var.get(), d._car_text()) == prior and not d._switching_profile
    assert not d.profile_store.list_profiles()


@pytest.fixture
def deletion(desktop):
    """Real temporary Garage, scripted answers at the two modal boundaries."""
    d = desktop
    original = d.profile_store.save("Original", DEFAULT)
    sibling = d.profile_store.save("Sibling", replace(PRECISE, mass_kg=1700.0))
    d._refresh_profile_menus()
    d._select_profile(original.profile_id)
    d.compare_a_var.set(d.profile_var.get())
    d.compare_b_var.set(d.profile_id_to_display[sibling.profile_id])
    d._confirm_profile_switch = Mock(return_value=("save", "Revised"))
    d._confirm_delete = Mock(side_effect=lambda name, copy_name, commit: commit())
    return d, original, sibling


def _edit_car(d):
    for key, value in car(PRECISE).items():
        d.inputs[key].set(repr(value))
    d.inputs["solver_step_m"].set("1e-")  # Neither setting belongs to a saved car.
    d.inputs["torque_request_percent"].set("200")


def _selection(d):
    return d.profile_var.get(), d._car_text(), d._car_baseline


@pytest.mark.parametrize("decision", ["clean", "discard", "save"])
def test_delete_single_checked_replacement_and_selection(deletion, monkeypatch, decision):
    d, original, sibling = deletion
    if decision != "clean":
        _edit_car(d)
    if decision == "discard":
        d.inputs["mass_kg"].set("1e-")  # Discard must not parse an unfinished edit.
        d._confirm_profile_switch.return_value = ("discard", "")
    label, raw, _ = _selection(d)
    store = d.profile_store
    write = Mock(wraps=store._write)
    monkeypatch.setattr(store, "_write", write)

    def approve(name, copy_name, commit):
        assert name == original.name and copy_name == ("Revised" if decision == "save" else None)
        assert store.list_profiles() == (original, sibling)
        write.assert_not_called()
        assert d._switching_profile
        d._delete_profile()
        d._save_profile()
        d._request_profile_switch(PRIUS)
        d._request_close()
        assert (d.profile_var.get(), d._car_text()) == (label, raw)
        d.root.destroy.assert_not_called()
        ui.simpledialog.askstring.assert_not_called()
        commit()

    d._confirm_delete.side_effect = approve
    d._delete_profile()
    if decision == "clean":
        d._confirm_profile_switch.assert_not_called()
    else:
        d._confirm_profile_switch.assert_called_once_with(None, label, raw, deleting=True)
        assert d.inputs["solver_step_m"].get() == "1e-"
        assert d.inputs["torque_request_percent"].get() == "200"
    d._confirm_delete.assert_called_once()
    write.assert_called_once()
    remaining = ProfileStore(store.path).list_profiles()
    assert d.saved_profiles == {p.profile_id: p for p in remaining}
    assert original.profile_id not in d.profile_id_to_display
    assert d.compare_a_var.get() == "Choose car again"
    assert d.compare_a_var.get() not in d.profile_display_to_id
    assert d.compare_b_var.get() == d.profile_id_to_display[sibling.profile_id]
    assert not d._switching_profile and d._car_baseline == d._car_text()
    if decision == "save":
        assert sibling in remaining and len(remaining) == 2
        copied, = (p for p in remaining if p != sibling)
        assert copied.name == "Revised" and copied.inputs == car(PRECISE)
        assert copied.setup(0.8) == PRECISE and fields(d) == car(PRECISE)
        assert d.profile_var.get() == d.profile_id_to_display[copied.profile_id]
    else:
        assert remaining == (sibling,) and fields(d) == car(DEFAULT)
        assert d.profile_var.get() == d.profile_id_to_display[PRIUS]


@pytest.mark.parametrize("removed", ["A", "B", "AB", "neither"])
def test_delete_comparison_needs_explicit_reselection(deletion, removed):
    d, original, sibling = deletion
    old = d.profile_var.get()
    other = d.profile_id_to_display[sibling.profile_id]
    d.compare_a_var.set(old if "A" in removed else other)
    d.compare_b_var.set(old if "B" in removed else (
        d.profile_id_to_display[BASE] if removed == "neither" else other
    ))
    d.inputs["solver_step_m"].set(" 0.5 ")
    d.inputs["road_grip_percent"].set(" 85 ")
    d._delete_profile()
    assert d.inputs["solver_step_m"].get() == " 0.5 "
    assert d.inputs["road_grip_percent"].get() == " 85 "
    thread, error = _spy(ui.threading.Thread), _spy(ui.messagebox.showerror)

    def blocked(slots):
        error.reset_mock()
        d._start_comparison()
        thread.assert_not_called()
        assert d._lap_job is None and not d.run_in_progress
        error.assert_called_once_with(
            "Check comparison", f"Choose {slots} again after the Garage change.", parent=d.root,
        )
        error.reset_mock()

    def choose(menu, profile_id):
        label = d.profile_id_to_display[profile_id]
        action, = (call.kwargs["command"] for call in menu["menu"].add_command.call_args_list
                   if call.kwargs["label"] == label)
        action()

    if removed == "neither":
        wanted = (sibling.profile_id, BASE)
    else:
        slots = "cars A and B" if removed == "AB" else f"car {removed}"
        blocked(slots)
        labels = tuple("Choose car again" if side in removed else other for side in "AB")
        assert (d.compare_a_var.get(), d.compare_b_var.get()) == labels

        # Even an identical new profile with the same name needs an explicit choice.
        for menu in (d.compare_a_menu, d.compare_b_menu):
            menu["menu"].add_command.reset_mock()
        new = save(d, original.name, DEFAULT)
        assert new != original.profile_id and d.profile_id_to_display[new] == old
        assert (d.compare_a_var.get(), d.compare_b_var.get()) == labels
        blocked(slots)
        if "A" in removed:
            choose(d.compare_a_menu, new)
            if removed == "AB":
                blocked("car B")
                choose(d.compare_b_menu, sibling.profile_id)
            wanted = (new, sibling.profile_id)
        else:
            choose(d.compare_b_menu, new)
            wanted = (sibling.profile_id, new)

    d._start_comparison()
    error.assert_not_called()
    thread.assert_called_once()
    thread.return_value.start.assert_called_once_with()
    assert thread.call_args.kwargs["target"] == d._calculate_comparison
    plans, step, request, grip = thread.call_args.kwargs["args"]
    assert tuple(plan[0] for plan in plans) == wanted
    assert (step, request, grip) == (0.5, 0.8, 0.85)


@pytest.mark.parametrize("stage", ["edits", "final-save", "final-discard", "final-clean"])
def test_delete_veto_preserves_selected_draft_and_original_bytes(deletion, stage):
    d, _, _ = deletion
    if stage != "final-clean":
        _edit_car(d)
    if stage == "edits":
        d._confirm_profile_switch.return_value = None
    if stage == "final-discard":
        d._confirm_profile_switch.return_value = ("discard", "")
    d._confirm_delete.side_effect = None
    before = _current_view(d)
    path = d.profile_store.path
    stamp = path.read_bytes(), path.stat().st_mtime_ns
    d._delete_profile()
    assert d._confirm_delete.call_count == int(stage != "edits")
    assert before == _current_view(d) and not d._switching_profile
    assert (path.read_bytes(), path.stat().st_mtime_ns) == stamp


@pytest.mark.parametrize("blocked", ["running", "closing", "disabled", "builtin"])
def test_delete_unavailable_cannot_prompt_or_write(deletion, blocked):
    d, _, _ = deletion
    _edit_car(d)
    if blocked == "builtin":
        d._select_profile(BASE)
    elif blocked == "running":
        d.run_in_progress = True
    elif blocked == "closing":
        d._root_close = "waiting"
    else:
        d._profile_store_blocked = True
    before = _current_view(d), d.profile_store.path.read_bytes()
    d._delete_profile()
    d._confirm_profile_switch.assert_not_called()
    d._confirm_delete.assert_not_called()
    assert before == (_current_view(d), d.profile_store.path.read_bytes())


def test_delete_changed_selection_during_edit_review_aborts(deletion):
    d, original, sibling = deletion
    _edit_car(d)

    def switch(*args, **kwargs):
        d._select_profile(sibling.profile_id)
        return "discard", ""

    d._confirm_profile_switch.side_effect = switch
    d._delete_profile()
    d._confirm_delete.assert_not_called()
    assert "changed" in d.status_text.get().lower() and not d._switching_profile
    assert d.profile_var.get() == d.profile_id_to_display[sibling.profile_id]
    assert d.profile_store.list_profiles() == (original, sibling)


@pytest.mark.parametrize("change", ["source", "sibling", "damaged", "missing", "edits"])
def test_delete_rechecks_disk_and_selection_at_final_commit(deletion, change):
    d, _, _ = deletion
    _edit_car(d)
    path = d.profile_store.path

    def stale(name, copy_name, commit):
        if change == "edits":
            d.inputs["mass_kg"].set("1600.25")
        elif change == "missing":
            path.rename(path.with_suffix(".backup"))
        elif change == "damaged":
            path.write_bytes(b"{")
        else:
            document = json.loads(path.read_bytes())
            document["profiles"][int(change == "sibling")]["inputs"]["mass_kg"] = 1666.5
            path.write_text(json.dumps(document), encoding="utf-8")
        before = _current_view(d), path.read_bytes() if path.exists() else None
        with pytest.raises((OSError, ValueError)):
            commit()
        assert before == (_current_view(d), path.read_bytes() if path.exists() else None)

    d._confirm_delete.side_effect = stale
    d._delete_profile()
    d._confirm_delete.assert_called_once()
    assert not d._switching_profile


@pytest.mark.parametrize("bad", ["number", "duplicate", "original-name"])
def test_delete_invalid_copy_never_removes_source(deletion, bad):
    d, _, _ = deletion
    _edit_car(d)
    if bad == "number":
        d.inputs["tire_radius_m"].set("nan")
    else:
        name = " SiBLing " if bad == "duplicate" else " original "
        d._confirm_profile_switch.return_value = ("save", name)
    before = _current_view(d), d.profile_store.path.read_bytes()
    d._delete_profile()
    assert before == (_current_view(d), d.profile_store.path.read_bytes())
    assert not d._switching_profile


def test_delete_failed_replacement_leaves_no_copy_or_stage(deletion, monkeypatch):
    d, original, sibling = deletion
    _edit_car(d)
    path = d.profile_store.path
    before = _current_view(d), path.read_bytes()
    attempts = []

    def refuse(stage, target):
        assert target == path and stage.parent == path.parent
        attempts.append(stage)
        raise OSError("replace failed")

    def approve(name, copy_name, commit):
        with pytest.raises(OSError):
            commit()

    d._confirm_delete.side_effect = approve
    with monkeypatch.context() as fault:
        fault.setattr(type(path), "replace", refuse)
        d._delete_profile()
    assert len(attempts) == 1 and not attempts[0].exists()
    assert before == (_current_view(d), path.read_bytes()) and not d._switching_profile
    assert d.profile_store.list_profiles() == (original, sibling)


@pytest.fixture
def current_car(desktop):
    """Editable saved source with an unrelated sibling and a prior result."""
    d = desktop
    source = d.profile_store.save("Source", DEFAULT)
    sibling = d.profile_store.save("Sibling", replace(DEFAULT, mass_kg=1700.0))
    d._refresh_profile_menus()
    d._select_profile(source.profile_id)
    d.compare_a_var.set(d.profile_var.get())
    d.compare_b_var.set(d.profile_id_to_display[sibling.profile_id])
    for key, value in car(PRECISE).items():
        d.inputs[key].set(repr(value))
    d._last_result = object()
    receipt = ui.RunSaveReceipt("a" * 64, "b" * 64, 12, d.profile_store.path.with_name("lap.json"))
    d._set_displayed_run_records((("Lap result", receipt.run_id),), receipt=receipt)
    ui.simpledialog.askstring.return_value = "  Revised  "
    return d


def _current_view(d):
    return (
        _selection(d), d.compare_a_var.get(), d.compare_b_var.get(),
        d._last_result, d._displayed_run_records, d._displayed_save_receipt,
    )


@pytest.mark.parametrize("setting", ["solver_step_m", "torque_request_percent", "road_grip_percent"])
def test_save_current_only_needs_the_seven_car_inputs(current_car, setting):
    d = current_car
    d.inputs[setting].set("1e-")
    prior = d.profile_store.list_profiles()
    compare = d.compare_a_var.get(), d.compare_b_var.get()
    d._save_profile()
    ui.simpledialog.askstring.assert_called_once()
    ui.messagebox.showerror.assert_not_called()
    profiles = ProfileStore(d.profile_store.path).list_profiles()
    assert len(profiles) == 3 and all(p in profiles for p in prior)
    saved, = (p for p in profiles if p not in prior)
    assert d.status_text.get() == "Saved a new car profile."
    assert saved.name == "Revised" and saved.inputs == car(PRECISE)
    assert d.saved_profiles[saved.profile_id] == saved
    assert d.profile_var.get() == d.profile_id_to_display[saved.profile_id]
    assert fields(d) == car(PRECISE) and d._car_baseline == d._car_text()
    assert d.inputs[setting].get() == "1e-" and not d._switching_profile
    assert (d.compare_a_var.get(), d.compare_b_var.get()) == compare
    ui.run_one_lap.assert_not_called()


@pytest.mark.parametrize("reason", ["invalid", "duplicate", "cancel", "busy"])
def test_save_current_refusal_preserves_result_inputs_and_file(current_car, reason):
    d = current_car
    if reason == "invalid":
        d.inputs["tire_radius_m"].set("1e-")
    elif reason == "duplicate":
        ui.simpledialog.askstring.return_value = " SiBLing "
    elif reason == "cancel":
        ui.simpledialog.askstring.return_value = None
    else:
        d.run_in_progress = True
    path = d.profile_store.path
    d.status_text.set("Prior status")
    before = _current_view(d), path.read_bytes(), path.stat().st_mtime_ns
    d._save_profile()
    assert before == (_current_view(d), path.read_bytes(), path.stat().st_mtime_ns)
    assert ui.simpledialog.askstring.call_count == int(reason in ("duplicate", "cancel"))
    if reason in ("invalid", "duplicate"):
        assert d.status_text.get().startswith("Garage save: ")
        assert ("radius" if reason == "invalid" else "already") in d.status_text.get().lower()
    elif reason == "cancel":
        assert d.status_text.get() == "Prior status"
    ui.messagebox.showerror.assert_not_called()
    assert not d._switching_profile


@pytest.mark.parametrize("change", ["source", "sibling", "added", "damaged", "missing"])
def test_save_current_refuses_external_change_during_name_prompt(current_car, change):
    d = current_car
    path = d.profile_store.path
    before = _current_view(d)
    observed = []

    def name(*args, **kwargs):
        if change == "added":
            ProfileStore(path).save("Other window", DEFAULT)
        elif change == "damaged":
            path.write_bytes(b"{")
        elif change == "missing":
            path.rename(path.with_suffix(".backup"))
        else:
            doc = json.loads(path.read_bytes())
            doc["profiles"][int(change == "sibling")]["inputs"]["mass_kg"] = 1666.5
            path.write_text(json.dumps(doc), encoding="utf-8")
        observed.append(path.read_bytes() if path.exists() else None)
        return "Revised"

    ui.simpledialog.askstring.side_effect = name
    d._save_profile()
    assert observed == [path.read_bytes() if path.exists() else None]
    assert _current_view(d) == before and not d._switching_profile
    assert d.status_text.get().startswith("Garage save: ")
    reason = "Cannot read the saved profiles" if change == "damaged" else "changed on disk"
    assert reason in d.status_text.get()
    ui.messagebox.showerror.assert_not_called()


def test_save_current_preserves_another_editor_between_read_and_write(current_car, monkeypatch):
    d = current_car
    store = d.profile_store
    before = _current_view(d)
    write = store._write
    observed = []

    def intervening_save(*args, **kwargs):
        other = ProfileStore(store.path).save("Another editor", DEFAULT)
        assert other in ProfileStore(store.path).list_profiles()
        observed.append(store.path.read_bytes())
        return write(*args, **kwargs)

    monkeypatch.setattr(store, "_write", intervening_save)
    d._save_profile()
    assert observed == [store.path.read_bytes()]
    assert not list(store.path.parent.glob(".car_profiles_*.tmp"))
    assert _current_view(d) == before and not d._switching_profile
    assert d.status_text.get().startswith("Garage save: ")
    assert "changed on disk" in d.status_text.get()
    ui.messagebox.showerror.assert_not_called()


@pytest.mark.parametrize("change", ["raw", "selection"])
def test_save_current_rechecks_name_prompt_source(current_car, change):
    d = current_car
    before = d.profile_store.path.read_bytes()
    latest = []

    def name(*args, **kwargs):
        if change == "raw":
            d.inputs["mass_kg"].set("1550.000")
        else:
            # Same raw values, different selected profile.
            d.profile_var.set(d.profile_id_to_display[PRIUS])
        latest.append(_selection(d))
        return "Revised"

    ui.simpledialog.askstring.side_effect = name
    d._save_profile()
    assert latest == [_selection(d)] and not d._switching_profile
    assert d.profile_store.path.read_bytes() == before
    assert d.status_text.get().startswith("Garage save: ")
    assert "changed" in d.status_text.get()
    ui.messagebox.showerror.assert_not_called()


def test_save_current_blocks_reentry_during_name_prompt(current_car):
    d = current_car
    before = _current_view(d)
    d._confirm_profile_switch = Mock()
    d._confirm_delete = Mock()

    def name(*args, **kwargs):
        assert d._switching_profile and ui.simpledialog.askstring.call_count == 1
        d._save_profile()
        d._delete_profile()
        d._request_profile_switch(PRIUS)
        d._request_close()
        d._start_run()
        return None

    ui.simpledialog.askstring.side_effect = name
    d._save_profile()
    assert before == _current_view(d) and not d._switching_profile
    ui.simpledialog.askstring.assert_called_once()
    d._confirm_profile_switch.assert_not_called()
    d._confirm_delete.assert_not_called()
    d.root.destroy.assert_not_called()
    ui.threading.Thread.assert_not_called()


@pytest.fixture
def reload_car(current_car):
    d = current_car
    d._confirm_profile_reload = Mock(return_value=True)
    return d


def _spy(callback: object) -> Mock:
    assert isinstance(callback, Mock)
    return callback


def _garage_snapshot(d):
    return (
        _current_view(d), dict(d.saved_profiles), dict(d.profile_display_to_id),
        dict(d.profile_id_to_display), d._profile_store_blocked,
    )


def _file_snapshot(path):
    return path.read_bytes(), path.stat().st_mtime_ns


def _refuse_stale_comparison(d, message):
    before = _garage_snapshot(d), d._run_input_signature(), d.status_text.get()
    error = _spy(ui.messagebox.showerror)
    error.reset_mock()
    d._start_comparison()
    _spy(ui.threading.Thread).assert_not_called()
    d._set_busy.assert_not_called()
    d._begin_live_calculation.assert_not_called()
    assert d._lap_job is None and not d.run_in_progress
    assert before == (_garage_snapshot(d), d._run_input_signature(), d.status_text.get())
    error.assert_called_once_with("Check comparison", message, parent=d.root)
    error.reset_mock()


@pytest.mark.parametrize("side", ["A", "B"])
@pytest.mark.parametrize("change", ["removed", "recreated", "mass", "name"])
def test_stale_comparison_after_refused_delete(reload_car, side, change):
    d = reload_car
    other = ProfileStore(d.profile_store.path)
    source, sibling = other.list_profiles()
    if side == "B":
        d.compare_a_var.set(d.profile_id_to_display[sibling.profile_id])
        d.compare_b_var.set(d.profile_var.get())
    slot, kept = ((d.compare_a_var, d.compare_b_var) if side == "A"
                  else (d.compare_b_var, d.compare_a_var))
    d.inputs["mass_kg"].set("1e-")
    d.inputs["solver_step_m"].set(" 0.5 ")
    d.inputs["road_grip_percent"].set(" 85 ")
    before = _garage_snapshot(d)
    d._confirm_profile_switch = Mock(return_value=("discard", ""))

    def stale(name, copy_name, commit):
        if change in ("removed", "recreated"):
            other.delete(source.profile_id)
            if change == "recreated":
                new = other.save(name, DEFAULT)
                assert new.profile_id != source.profile_id and new.inputs == source.inputs
        else:
            data = json.loads(other.path.read_bytes())
            if change == "mass":
                data["profiles"][0]["inputs"]["mass_kg"] = 1666.5
            else:
                data["profiles"][0]["name"] = "Renamed"
            other.path.write_text(json.dumps(data), encoding="utf-8")
        with pytest.raises(ValueError, match="changed on disk"):
            commit()

    d._confirm_delete = Mock(side_effect=stale)
    d._delete_profile()
    d._confirm_delete.assert_called_once()
    disk = _file_snapshot(other.path)
    reason = (f"Saved car {side} changed or is missing. Choose Review saved cars, "
              f"then select car {side} again.")
    _refuse_stale_comparison(d, reason)
    d._confirm_profile_reload.return_value = False
    d._reload_profiles()
    d._confirm_profile_reload.assert_called_once()
    _refuse_stale_comparison(d, reason)
    assert _garage_snapshot(d) == before

    d._confirm_profile_reload.return_value = True
    d._reload_profiles()
    assert slot.get() == "Choose car again" and kept.get() == d.profile_id_to_display[sibling.profile_id]
    assert d._car_text() == before[0][0][1]
    _refuse_stale_comparison(d, f"Choose car {side} again after the Garage change.")
    choice = next((p for p in other.list_profiles() if p != sibling), None)
    selected = choice.profile_id if choice else PRIUS
    slot.set(d.profile_id_to_display[selected])
    d._start_comparison()
    _spy(ui.messagebox.showerror).assert_not_called()
    thread = _spy(ui.threading.Thread)
    thread.return_value.start.assert_called_once_with()
    plans, step, request, grip = thread.call_args.kwargs["args"]
    assert (step, request, grip) == (0.5, 0.8, 0.85)
    primary, other_plan = plans if side == "A" else reversed(plans)
    assert primary == (selected, slot.get(), choice.setup(request) if choice else DEFAULT)
    assert other_plan == (sibling.profile_id, kept.get(), sibling.setup(request))
    assert _file_snapshot(other.path) == disk


@pytest.mark.parametrize("fault", ["missing", "damaged", "unreadable"])
def test_stale_comparison_store_failure(reload_car, monkeypatch, fault):
    d = reload_car
    path = d.profile_store.path
    read = Mock(wraps=d.profile_store.list_profiles)
    monkeypatch.setattr(d.profile_store, "list_profiles", read)
    reason = "Cannot read saved cars. Repair the Garage file, then choose Review saved cars."
    if fault == "missing":
        path.unlink()
        reason = ("Saved cars A and B changed or are missing. Choose Review saved cars, "
                  "then select both cars again.")
    elif fault == "damaged":
        path.write_bytes(b"{")
    else:
        read.side_effect = OSError("temporarily unavailable")
    _refuse_stale_comparison(d, reason)
    read.assert_called_once_with()
    d.compare_a_var.set(d.profile_id_to_display[PRIUS])
    d.compare_b_var.set(d.profile_id_to_display[BASE])
    d._start_comparison()
    _spy(ui.threading.Thread).return_value.start.assert_called_once_with()
    read.assert_called_once_with()


def test_stale_comparison_ignores_unrelated_addition(reload_car, monkeypatch):
    d = reload_car
    extra = ProfileStore(d.profile_store.path).save("Extra", DEFAULT)
    read = Mock(wraps=d.profile_store.list_profiles)
    monkeypatch.setattr(d.profile_store, "list_profiles", read)
    d._start_comparison()
    thread = _spy(ui.threading.Thread)
    thread.return_value.start.assert_called_once_with()
    assert tuple(p[0] for p in thread.call_args.kwargs["args"][0]) == tuple(d.saved_profiles)
    assert extra.profile_id not in d.saved_profiles
    read.assert_called_once_with()


def _interrupted_copy(d, monkeypatch, phase, action=None):
    """Inject one I/O fault around the real, single-editor Garage replacement."""
    from contextlib import contextmanager
    from pathlib import Path

    store = d.profile_store
    replace_file, read, load, guard = Path.replace, Path.read_bytes, store.list_profiles, store._writer_guard
    events = []

    def replace_once(path, target):
        if target == store.path:
            if phase == "before":
                events.append(phase)
                raise OSError("interrupted before commit")
            result = replace_file(path, target)
            events.append("replaced")
            return result
        return replace_file(path, target)

    def interrupt(point):
        if point == phase and events == ["replaced"]:
            events.append(point)
            raise OSError("lost save acknowledgment")

    def read_bytes(path):
        if path == store.path:
            interrupt("readback")
        return read(path)

    @contextmanager
    def guarded():
        with guard():
            yield
        interrupt("unlock")

    def reload():
        interrupt("reload")
        return load()

    with monkeypatch.context() as fault:
        fault.setattr(Path, "replace", replace_once)
        fault.setattr(Path, "read_bytes", read_bytes)
        fault.setattr(store, "_writer_guard", guarded)
        fault.setattr(store, "list_profiles", reload)
        (action or d._save_profile)()
    assert events == ([phase] if phase == "before" else ["replaced", phase])
    assert not list(store.path.parent.glob(".car_profiles_*.tmp"))


@pytest.mark.parametrize("phase", ["readback", "unlock", "reload"])
def test_save_current_recovers_only_the_verified_copy(reload_car, monkeypatch, phase):
    from lapsim.ui import centerline_setup

    d = reload_car
    d.inputs["mass_kg"].set("1550.2500")
    original = centerline_setup.capture(d)
    accepted = centerline_setup.publish(d, _setup_folder(d), "Original setup", original)
    kept = _file_snapshot(accepted)
    d.inputs["solver_step_m"].set("1e-")
    before = _garage_snapshot(d)
    inputs = {key: var.get() for key, var in d.inputs.items()}
    baseline = d._setup_baseline
    prior = d.profile_store.list_profiles()
    _interrupted_copy(d, monkeypatch, phase)
    assert before == _garage_snapshot(d)
    disk = _file_snapshot(d.profile_store.path)
    *others, saved = d.profile_store.list_profiles()
    assert tuple(others) == prior and saved.name == "Revised" and saved.inputs == fields(d)
    notice = d.status_text.get()
    assert notice == "Garage save: Copy unconfirmed. Choose Review saved cars."
    d._save_profile()
    _spy(ui.simpledialog.askstring).assert_called_once()
    d._confirm_profile_reload.return_value = False
    d._reload_profiles()
    assert d.status_text.get() == notice and _garage_snapshot(d) == before
    d._confirm_profile_reload.return_value = True
    d._reload_profiles()
    summary, = d._confirm_profile_reload.call_args.args
    assert summary.startswith("Recover saved copy: 'Revised'")
    assert d.status_text.get() == "Garage reloaded. Saved copy selected."
    assert d.profile_var.get() == d.profile_id_to_display[saved.profile_id]
    assert d._car_baseline == d._car_text() and d._setup_baseline == baseline
    assert {key: var.get() for key, var in d.inputs.items()} == inputs
    assert (d.compare_a_var.get(), d.compare_b_var.get()) == before[0][1:3]
    assert _file_snapshot(d.profile_store.path) == disk and _file_snapshot(accepted) == kept
    assert centerline_setup.read(d, accepted) == ("Original setup", original)
    d._confirm_profile_switch = Mock()
    with monkeypatch.context() as dialog:
        prompt = Mock(return_value=None)
        dialog.setattr(centerline_setup, "ask_exit", prompt)
        d._request_close()
    d._confirm_profile_switch.assert_not_called()
    prompt.assert_called_once()
    assert prompt.call_args.args[1] is None and "Cell size" in prompt.call_args.args[2]
    assert not d._closed and _file_snapshot(d.profile_store.path) == disk


def test_switch_unconfirmed_copy_never_replays_the_switch(reload_car, monkeypatch):
    d = reload_car
    d.inputs["solver_step_m"].set("1e-")
    prior, raw = _garage_snapshot(d), d._car_text()
    d._confirm_profile_switch = lambda *args: d._finish_profile_switch(*args, "Changed")
    _interrupted_copy(d, monkeypatch, "readback", lambda: d._request_profile_switch(PRIUS))
    assert _garage_snapshot(d) == prior
    assert d.status_text.get() == ui.UNCONFIRMED_NOTICE
    path = d.profile_store.path
    disk = _file_snapshot(path)
    saved = d.profile_store.list_profiles()[-1]
    assert saved.name == "Changed" and saved.inputs == fields(d)
    assert d._pending_profile_copy.candidate == saved
    d._confirm_profile_switch = lambda *args: d._finish_profile_switch(*args, "Retry")
    d._request_profile_switch(PRIUS)
    assert _garage_snapshot(d) == prior and _file_snapshot(path) == disk
    d._reload_profiles()
    assert d.profile_var.get() == d.profile_id_to_display[saved.profile_id]
    assert d._car_text() == d._car_baseline == raw and d._pending_profile_copy is None
    assert d.inputs["solver_step_m"].get() == "1e-" and _file_snapshot(path) == disk
    d._request_profile_switch(PRIUS)
    assert d.profile_var.get() == d.profile_id_to_display[PRIUS] and _file_snapshot(path) == disk


def test_switch_unconfirmed_copy_allows_explicit_discard_even_if_damaged(reload_car, monkeypatch):
    d = reload_car
    d._confirm_profile_switch = lambda *args: d._finish_profile_switch(*args, "Changed")
    _interrupted_copy(d, monkeypatch, "unlock", lambda: d._request_profile_switch(PRIUS))
    assert d._pending_profile_copy is not None
    d.profile_store.path.write_bytes(b"{")
    d._confirm_profile_switch = Mock(return_value=None)
    before = _garage_snapshot(d)
    d._request_profile_switch(PRIUS)
    assert _garage_snapshot(d) == before
    d._confirm_profile_switch = lambda *args: d._finish_profile_switch(*args)
    d._request_profile_switch(PRIUS)
    assert d.profile_var.get() == d.profile_id_to_display[PRIUS]
    assert d.profile_store.path.read_bytes() == b"{"


@pytest.mark.parametrize("changed", ["original", "recovered"])
def test_close_rechecks_both_profiles_before_reusing_acknowledged_setup(reload_car, monkeypatch, changed):
    from tkinter import TclError
    from lapsim.ui import centerline_setup

    monkeypatch.setattr(ui.tk, "TclError", TclError, raising=False)
    d = reload_car
    source = d.profile_display_to_id[d.profile_var.get()]
    d.inputs["solver_step_m"].set("0.25")
    d._confirm_profile_switch = Mock(return_value=("save", "Recovery"))
    prompt = Mock(return_value=("save", "Before interruption"))
    monkeypatch.setattr(centerline_setup, "ask_exit", prompt)
    _interrupted_copy(d, monkeypatch, "readback", d._request_close)
    path, = _setup_folder(d).iterdir()
    before = _file_snapshot(path)
    d._reload_profiles()
    selected = d.profile_display_to_id[d.profile_var.get()]
    assert selected != source and centerline_setup.read(d, path)[1]["profile_id"] == source
    store = d.profile_store.path
    document = json.loads(store.read_bytes())
    replaced = source if changed == "original" else selected
    row, = (p for p in document["profiles"] if p["profile_id"] == replaced)
    row["inputs"]["mass_kg"] += 1
    store.write_text(json.dumps(document), encoding="utf-8")
    written = _file_snapshot(store)
    prompt.return_value = None
    d._request_close()
    d.root.destroy.assert_not_called()
    assert prompt.call_count == 2 and _file_snapshot(path) == before
    assert _file_snapshot(store) == written and not d._closed


def test_save_current_before_replace_allows_ordinary_retry(reload_car, monkeypatch):
    d = reload_car
    before = _garage_snapshot(d), _file_snapshot(d.profile_store.path)
    _interrupted_copy(d, monkeypatch, "before")
    assert before == (_garage_snapshot(d), _file_snapshot(d.profile_store.path))
    assert "before commit" in d.status_text.get()
    d._save_profile()
    assert d.status_text.get() == ui.SAVE_NOTICE
    assert len(d.profile_store.list_profiles()) == 3 and d._car_baseline == d._car_text()


@pytest.mark.parametrize("change", ["id", "name", "value", "sibling", "draft", "missing", "damaged"])
def test_save_current_does_not_adopt_an_unverified_match(reload_car, monkeypatch, change):
    d = reload_car
    path = d.profile_store.path
    old = path.read_bytes()
    _interrupted_copy(d, monkeypatch, "readback")
    data = json.loads(path.read_bytes())
    rows = data["profiles"]
    if change == "draft":
        # Even a numerically equivalent reformat is a new draft.
        d.inputs["mass_kg"].set(d.inputs["mass_kg"].get() + "0")
    elif change == "missing":
        path.write_bytes(old)
    elif change == "damaged":
        path.write_bytes(b"{")
    else:
        if change == "id":
            rows[-1]["profile_id"] = "user:other"
        elif change == "name":
            rows[-1]["name"] = "Substitution"
        else:
            rows[1 if change == "sibling" else -1]["inputs"]["mass_kg"] = 1550.125
        path.write_text(json.dumps(data), encoding="utf-8")
    draft, disk = _selection(d), _file_snapshot(path)
    d._reload_profiles()
    assert _selection(d) == draft and _file_snapshot(path) == disk
    assert d._car_baseline != d._car_text()
    if change in ("missing", "damaged"):
        d._confirm_profile_reload.assert_not_called()
        if change == "damaged":
            assert d.status_text.get().startswith("Garage reload:")
            path.write_bytes(old)  # The user restored their pre-save backup.
            d._reload_profiles()
        assert "missing" in d.status_text.get().lower()
        d._save_profile()
        assert d.status_text.get() == ui.SAVE_NOTICE
    else:
        summary, = d._confirm_profile_reload.call_args.args
        assert "Recover saved copy" not in summary
        assert "unconfirmed" in summary.lower()
        assert d.status_text.get().startswith("Garage reloaded")


@pytest.mark.parametrize("change", ["disk", "draft", "source", "store", "run"])
def test_save_current_rechecks_recovery_after_consent(reload_car, monkeypatch, change):
    d = reload_car
    _interrupted_copy(d, monkeypatch, "reload")
    path = d.profile_store.path
    observed = []

    def approve(summary):
        assert summary.startswith("Recover saved copy:")
        if change == "disk":
            ProfileStore(path).save("Later", DEFAULT)
        elif change == "draft":
            d.inputs["mass_kg"].set("1e-")
        elif change == "source":
            d.profile_var.set(d.profile_id_to_display[PRIUS])
        elif change == "store":
            d.profile_store = ProfileStore(path)
        else:
            d.inputs["road_grip_percent"].set("8e-")
        observed.append((_setup_view(d), _file_snapshot(path)))
        return True

    d._confirm_profile_reload.side_effect = approve
    d._reload_profiles()
    assert observed == [(_setup_view(d), _file_snapshot(path))]
    assert d.status_text.get().startswith("Garage reload:") and "changed" in d.status_text.get()
    assert not d._switching_profile


def test_reload_unchanged_or_added_car_preserves_edits_and_receipt(reload_car):
    d = reload_car
    d.inputs["mass_kg"].set("1e-")
    before = _current_view(d)
    d._reload_profiles()
    d._confirm_profile_reload.assert_not_called()
    extra = ProfileStore(d.profile_store.path).save("Extra", DEFAULT)
    disk = _file_snapshot(d.profile_store.path)
    d._reload_profiles()
    d._confirm_profile_reload.assert_called_once()
    summary, = d._confirm_profile_reload.call_args.args
    assert "Added" in summary and extra.name in summary
    assert d.saved_profiles[extra.profile_id] == extra
    assert _current_view(d) == before and _file_snapshot(d.profile_store.path) == disk


def test_reload_changed_source_reviews_numbers_then_saves_protected_copy(reload_car):
    d = reload_car
    path = d.profile_store.path
    d.inputs["solver_step_m"].set("1e-")
    raw, sibling = d._car_text(), d.compare_b_var.get()
    data = json.loads(path.read_bytes())
    data["profiles"][0]["inputs"]["mass_kg"] = 1666.5
    path.write_text(json.dumps(data), encoding="utf-8")
    disk = _file_snapshot(path)
    latest = ProfileStore(path).list_profiles()
    d._reload_profiles()
    summary, = d._confirm_profile_reload.call_args.args
    assert all(text in summary for text in ("Changed", "Source", "kg", "1666.5"))
    assert d.status_text.get().startswith("Garage reloaded")
    assert _selection(d) == (d.profile_id_to_display[PRIUS], raw, ())
    assert d.compare_a_var.get() == "Choose car again" and d.compare_b_var.get() == sibling
    assert _file_snapshot(path) == disk and tuple(d.saved_profiles.values()) == latest

    saved_id = save(d, "Protected", PRECISE)
    assert d.inputs["solver_step_m"].get() == "1e-"
    assert d.compare_a_var.get() == "Choose car again" and d.compare_b_var.get() == sibling
    stored = d.profile_store.list_profiles()
    assert len(stored) == len(latest) + 1 and all(p in stored for p in latest)
    d.inputs["solver_step_m"].set("1")
    d._start_comparison()
    _spy(ui.threading.Thread).assert_not_called()
    both(d, saved_id, expected(PRECISE, asdict(PRECISE)))


@pytest.mark.parametrize("replacement", [False, True])
def test_reload_removed_id_never_rebinds_by_name(reload_car, replacement):
    d = reload_car
    other = ProfileStore(d.profile_store.path)
    source, sibling = other.list_profiles()
    other.delete(source.profile_id)
    new = None
    if replacement:
        new = other.save(source.name, DEFAULT)
        assert new.profile_id != source.profile_id
    else:
        other.delete(sibling.profile_id)
    d.inputs["tire_radius_m"].set(" . ")
    raw, disk = d._car_text(), _file_snapshot(other.path)
    d._reload_profiles()
    summary, = d._confirm_profile_reload.call_args.args
    assert "Removed" in summary and source.name in summary
    assert _selection(d) == (d.profile_id_to_display[PRIUS], raw, ())
    assert d.compare_a_var.get() == "Choose car again"
    assert source.profile_id not in d.saved_profiles
    if replacement:
        assert new is not None
        assert "Added" in summary and d.profile_display_to_id["Saved: Source"] == new.profile_id
        assert d.compare_b_var.get() == "Saved: Sibling"
    else:
        assert not d.saved_profiles and d.compare_b_var.get() == "Choose car again"
    assert _file_snapshot(other.path) == disk


@pytest.mark.parametrize("changed", ["current", "sibling"])
def test_reload_renamed_profile_only_retires_affected_choices(reload_car, changed):
    d = reload_car
    source, sibling = d.profile_store.list_profiles()
    d._select_profile(source.profile_id)  # Clean, but still tied to the old identity.
    original = _selection(d)
    path = d.profile_store.path
    data = json.loads(path.read_bytes())
    data["profiles"][int(changed == "sibling")]["name"] = "Renamed"
    path.write_text(json.dumps(data), encoding="utf-8")
    disk = _file_snapshot(path)
    d._reload_profiles()
    if changed == "current":
        assert _selection(d) == (d.profile_id_to_display[PRIUS], original[1], ())
        assert d.compare_a_var.get() == "Choose car again"
        assert d.compare_b_var.get() == d.profile_id_to_display[sibling.profile_id]
    else:
        assert _selection(d) == original and d.compare_a_var.get() == original[0]
        assert d.compare_b_var.get() == "Choose car again"
    assert _file_snapshot(path) == disk


@pytest.mark.parametrize("case", ["cancel", "busy", "closing", "damaged"])
def test_reload_refusal_does_not_replace_view_or_storage(reload_car, case):
    d = reload_car
    path = d.profile_store.path
    ProfileStore(path).save("Extra", DEFAULT)
    if case == "cancel":
        d._confirm_profile_reload.return_value = False
    elif case == "busy":
        d.run_in_progress = True
    elif case == "closing":
        d._root_close = "waiting"
    else:
        path.write_bytes(b"{")
    before = _garage_snapshot(d), _file_snapshot(path)
    d._reload_profiles()
    assert d._confirm_profile_reload.call_count == int(case == "cancel")
    assert before == (_garage_snapshot(d), _file_snapshot(path))
    assert not d._switching_profile
    if case == "damaged":
        assert d.status_text.get().startswith("Garage reload:")


@pytest.mark.parametrize("change", ["disk", "current", "draft", "compare_a", "compare_b"])
def test_reload_rechecks_review_before_accepting(reload_car, change):
    d = reload_car
    other = ProfileStore(d.profile_store.path)
    other.save("Extra", DEFAULT)
    observed = []

    def review(summary):
        if change == "disk":
            other.save("Late addition", PRECISE)
        elif change == "draft":
            d.inputs["mass_kg"].set("17.")
        else:
            variables = {
                "current": d.profile_var, "compare_a": d.compare_a_var,
                "compare_b": d.compare_b_var,
            }
            variables[change].set(d.profile_id_to_display[BASE])
        observed.append((_garage_snapshot(d), _file_snapshot(other.path)))
        return True

    d._confirm_profile_reload.side_effect = review
    d._reload_profiles()
    assert observed == [(_garage_snapshot(d), _file_snapshot(other.path))]
    assert d.status_text.get().startswith("Garage reload:")
    assert "changed" in d.status_text.get().lower()
    assert not d._switching_profile


def test_reload_prevents_nested_operations(reload_car):
    d = reload_car
    ProfileStore(d.profile_store.path).save("Extra", DEFAULT)
    before = _garage_snapshot(d), _file_snapshot(d.profile_store.path)

    def review(summary):
        assert d._switching_profile and d._confirm_profile_reload.call_count == 1
        d._reload_profiles()
        d._request_close()
        d._start_run()
        d._save_profile()
        d._delete_profile()
        d._request_profile_switch(PRIUS)
        return False

    d._confirm_profile_reload.side_effect = review
    d._reload_profiles()
    d._confirm_profile_reload.assert_called_once()
    d.root.destroy.assert_not_called()
    _spy(ui.threading.Thread).assert_not_called()
    _spy(ui.simpledialog.askstring).assert_not_called()
    assert before == (_garage_snapshot(d), _file_snapshot(d.profile_store.path))
    assert not d._switching_profile


@pytest.mark.parametrize("empty", [False, True])
def test_reload_repaired_garage_requires_approval_to_unblock(desktop, empty):
    d = desktop
    d.profile_warning_label, d.save_profile_button, d.delete_profile_button = Mock(), Mock(), Mock()
    path = d.profile_store.path
    original = d.profile_store.save("Original", DEFAULT)
    if empty:
        d.profile_store.delete(original.profile_id)
    repaired = path.read_bytes()
    path.write_bytes(b"{")
    d._refresh_profile_menus()
    d._select_profile(PRIUS)
    assert d._profile_store_blocked and not d.saved_profiles
    d.inputs["mass_kg"].set("1500.")
    before = _selection(d)

    path.write_bytes(repaired)
    disk = _file_snapshot(path)
    d._confirm_profile_reload = Mock(side_effect=[False, True])
    d._reload_profiles()
    assert d._profile_store_blocked and not d.saved_profiles
    d._reload_profiles()
    assert d._confirm_profile_reload.call_count == 2 and not d._profile_store_blocked
    assert tuple(d.saved_profiles.values()) == (() if empty else (original,))
    assert before == _selection(d) and disk == _file_snapshot(path)
    d.profile_warning_label.pack_forget.assert_called_once()
    for button in (d.save_profile_button, d.delete_profile_button):
        button.configure.assert_called_with(state="normal")


def _setup_folder(d):
    return d.profile_store.path.parent / "centerline_setups"


def _setup_view(d):
    return _garage_snapshot(d), d._run_input_signature(), d.course_source_json


def test_centerline_setup_round_trip_keeps_edits_separate_from_saved_car(desktop, monkeypatch):
    from lapsim.ui import centerline_setup

    d = desktop
    profile_id = save(d, "Controlled copy", DEFAULT)
    prior_car = _file_snapshot(d.profile_store.path)
    baseline = d._car_baseline
    d.inputs["mass_kg"].set("1550.2500")
    d.inputs["torque_request_percent"].set("75")
    d.inputs["road_grip_percent"].set("85")
    d.inputs["solver_step_m"].set("0.25")
    snapshot = centerline_setup.capture(d)
    assert snapshot["profile_id"] == profile_id
    assert snapshot["course_id"] == ui.SYNTHETIC_DEMO_COURSE_ID
    assert snapshot["cells"] == 785
    assert snapshot["inputs"] == {key: var.get() for key, var in d.inputs.items()}

    before = _setup_view(d)
    prompt = Mock(return_value="Short cell")
    monkeypatch.setattr(centerline_setup, "ask_save", prompt)
    d._save_setup()
    prompt.assert_called_once_with(d, snapshot)
    assert d.status_text.get().startswith("Setup saved") and _setup_view(d) == before
    path, = _setup_folder(d).glob("*.json")
    prior_setup = _file_snapshot(path)
    d._select_profile(BASE)
    d.inputs["solver_step_m"].set("1.0")
    d.inputs["torque_request_percent"].set("80")
    d.inputs["road_grip_percent"].set("100")

    def choose(app, folder):
        assert folder == path.parent
        return path, *centerline_setup.read(app, path)

    monkeypatch.setattr(centerline_setup, "ask_restore", choose)
    d._restore_setup()
    assert d.status_text.get().startswith("Setup restored")
    assert centerline_setup.capture(d) == snapshot
    assert d._car_baseline == baseline and d._car_text() != baseline
    assert d._read_run_inputs() == (replace(DEFAULT, mass_kg=1550.25, torque_request_fraction=0.75), 0.25, 0.75)
    assert d._read_road_grip_multiplier() == 0.85
    assert _file_snapshot(d.profile_store.path) == prior_car and _file_snapshot(path) == prior_setup
    _spy(ui.threading.Thread).assert_not_called()


def test_centerline_setup_read_only_car_uses_only_run_settings(desktop, monkeypatch):
    from lapsim.ui import centerline_setup

    d = desktop
    d._select_profile(BASE)
    snapshot = centerline_setup.capture(d)
    assert snapshot["profile_id"] == BASE
    assert snapshot["inputs"] == {
        "solver_step_m": "1.0", "torque_request_percent": "80", "road_grip_percent": "100",
    }
    path = centerline_setup.save(_setup_folder(d), "Baseline", snapshot)
    d._select_profile(PRIUS)
    monkeypatch.setattr(centerline_setup, "ask_restore",
                        lambda app, folder: (path, *centerline_setup.read(app, path)))
    d._restore_setup()
    assert d.status_text.get().startswith("Setup restored")
    assert centerline_setup.capture(d) == snapshot
    assert d._read_run_inputs() == (None, 1.0, 0.8) and d._car_baseline is None
    for entry in d.car_entries.values():
        entry.configure.assert_called_with(state="disabled")


# #240 public "Before readback" v1 files. The final digest pins every byte,
# including the built-in car, raw input strings and solver configuration.
_DEMO_SETUP_V1 = (
    (
        "b1e4d4224b01b2402ca2eee1aca3c90e723acdf714a180b55a91137c60a4c5c3",
        "a094b5c46cda594bf131c36d48b434cf35b7bf4c1198cd36bce5980d96569784",
        "25312db1f65954a2410785d77d025ae839b5f0d99663ecabc97454508e5f06d6",
    ),
    (
        "ab8cffb248dd2cfd83a4cc6bb911e84ddae58227c531a23481104b5a153da9f7",
        "4fccd2e3626db26e27c5c3e1ed0f4f7f6e43f0e87dcab3881b83973b1b5819bb",
        "8f186b4f3005dfc2fd26bc5c531f2dcd620595e6fa6f0b156d9f0c0654eb7a8e",
    ),
)


@pytest.mark.parametrize(("course", "grid", "setup_id"), _DEMO_SETUP_V1, ids=("windows", "ubuntu"))
def test_demo_setup_v1_reopens_released_bytes_without_rewriting(desktop, course, grid, setup_id):
    from hashlib import sha256

    d = desktop
    setup = ui.centerline_setup
    d.inputs["solver_step_m"].set("1")
    local = setup.capture(d)
    historical = dict(local, course_sha256=course, grid_sha256=grid)
    path = setup.save(_setup_folder(d), "Before readback", historical)
    before = _file_snapshot(path)
    assert path.stem == sha256(before[0]).hexdigest() == setup_id
    assert len(before[0]) == 1706
    current = local["course_sha256"], local["grid_sha256"]
    if current not in {row[:2] for row in _DEMO_SETUP_V1}:
        # A different math library may generate an unrecognized local grid.
        with pytest.raises(ValueError):
            setup.read(d, path)
        assert _file_snapshot(path) == before
        return
    d.inputs["torque_request_percent"].set("65")
    name, rebuilt = setup.read(d, path)
    assert name == "Before readback" and rebuilt == local
    d._restore_reviewed_setup(path.parent, (path, name, rebuilt))
    assert setup.capture(d) == local and d.inputs["torque_request_percent"].get() == "80"
    assert _file_snapshot(path) == before and list(path.parent.iterdir()) == [path]
    _spy(ui.threading.Thread).assert_not_called()


@pytest.mark.parametrize("change", [
    {"course_sha256": []}, {"grid_sha256": {}}, {"cells": 392.0},
    {"road_grip_multiplier": True}, {"effective_vehicle_sha256": "0" * 64},
    {"solver": {}}, {"course_label": "Other"},
    {"course_sha256": _DEMO_SETUP_V1[0][0], "grid_sha256": _DEMO_SETUP_V1[1][1]},
    {"course_sha256": _DEMO_SETUP_V1[1][0], "grid_sha256": _DEMO_SETUP_V1[0][1]},
], ids=("list", "object", "float-count", "bool-grip", "vehicle", "solver", "label", "mixed-a", "mixed-b"))
def test_demo_setup_v1_rejects_rehashed_changes(desktop, change):
    setup = ui.centerline_setup
    local = setup.capture(desktop)
    course, grid, _ = next(row for row in _DEMO_SETUP_V1 if row[1] != local["grid_sha256"])
    altered = dict(local, course_sha256=course, grid_sha256=grid)
    altered.update(change)
    path = setup.save(_setup_folder(desktop), "Changed", altered)
    before = _setup_view(desktop), _file_snapshot(path)
    with pytest.raises(ValueError):
        setup.read(desktop, path)
    assert before == (_setup_view(desktop), _file_snapshot(path))


def test_v1_synthetic_registry_matches_installed_observations():
    from hashlib import sha256

    # Independent digest of the two raw #241 logs. Flatten each SETUP_GRID_*
    # row to (course ID, cells, course metadata SHA, full geometry SHA).
    setup = ui.centerline_setup
    rows = sorted(
        (course, cells, source, grid)
        for course, columns in setup._SYNTHETIC_V1_GRIDS.items()
        for source, column in columns.items()
        for cells, grid in column.items()
    )
    observed = json.dumps(rows, separators=(",", ":")).encode()
    assert sha256(observed).hexdigest() == "05e44162387ba661d10957f8322b976da8bb3f67e003ead02a50b3d93386cdca"
    for course, columns in setup._SYNTHETIC_V1_GRIDS.items():
        left, right = columns.values()
        assert left.keys() == right.keys()
        for cells in left:
            a, b = (
                {"course_id": course, "cells": cells, "course_sha256": source, "grid_sha256": column[cells]}
                for source, column in columns.items()
            )
            for stored, local in ((a, b), (b, a)):
                assert setup._matches_synthetic_v1(stored, local)
                mixed = dict(stored, grid_sha256=local["grid_sha256"])
                assert not setup._matches_synthetic_v1(mixed, local)
                assert not setup._matches_synthetic_v1(local, mixed)
                assert not setup._matches_synthetic_v1(stored, dict(local, cells=0))


@pytest.mark.parametrize("target", ["wrong-step", "practice", "demo"])
def test_demo_setup_v1_refuses_valid_pair_for_different_grid_or_course(desktop, target):
    from lapsim.ui import course_catalog

    d = desktop
    setup = ui.centerline_setup
    d.course_options = course_catalog.COURSE_OPTIONS
    demo = course_catalog.SYNTHETIC_DEMO_COURSE_ID
    practice = course_catalog.SYNTHETIC_FSAE_COURSE_ID
    inputs = setup.capture(d)["inputs"]
    if target == "wrong-step":
        inputs["solver_step_m"] = "0.25"
    selected = practice if target == "practice" else demo
    other = practice if target == "demo" else demo
    local = setup._resolve(d, PRIUS, selected, inputs)
    assert local["cells"] == {"wrong-step": 785, "practice": 1640, "demo": 392}[target]
    for source, column in setup._SYNTHETIC_V1_GRIDS[other].items():
        altered = dict(local, course_sha256=source, grid_sha256=column[min(column)])
        path = setup.save(_setup_folder(d), "Mismatched", altered)
        before = _setup_view(d), _file_snapshot(path)
        with pytest.raises(ValueError, match="no longer match"):
            setup.read(d, path)
        assert before == (_setup_view(d), _file_snapshot(path))


def test_centerline_setup_exclusive_and_detects_valid_json_tampering(desktop):
    from lapsim.ui import centerline_setup

    d = desktop
    d.inputs["mass_kg"].set("1550.25")
    snapshot = centerline_setup.capture(d)
    path = centerline_setup.save(_setup_folder(d), "Reference", snapshot)
    assert centerline_setup.read(d, path) == ("Reference", snapshot)
    before = _file_snapshot(path)
    with pytest.raises(FileExistsError):
        centerline_setup.save(_setup_folder(d), "Reference", snapshot)
    assert before == _file_snapshot(path)
    edited = before[0].replace(b'"1550.25"', b'"1550.26"')
    assert edited != before[0] and json.loads(edited)
    path.write_bytes(edited)
    with pytest.raises(ValueError):
        centerline_setup.read(d, path)
    assert path.read_bytes() == edited


@pytest.mark.parametrize(("raw", "reason"), [
    ("0.5\u00a0", "printable"),
    ("0.5\t", "printable"),
    ("0.5\n", "printable"),
    ("", "printable"),
    pytest.param("0" * 510 + "0.5", "printable", id="513-characters"),
    ("1e-", "number"),
    ("NaN", "finite"),
    ("inf", "finite"),
    ("0", "above 0"),
    ("-1e-400", "above 0"),
    ("200", "within the course length"),
    ("0.0391", "5000-cell compute cap"),  # Ratio fits, but arc subdivision needs 5,096.
    ("0.01", "5000-cell compute cap"),
    ("5e-324", "5000-cell compute cap"),
])
def test_cell_size_refused_before_any_work_or_replacement(desktop, monkeypatch, raw, reason):
    d = desktop
    setup = ui.centerline_setup
    path = setup.save(_setup_folder(d), "Control", setup.capture(d))
    choice = (path, *setup.read(d, path))
    saved = _file_snapshot(path)
    ask_save, ask_exit = Mock(return_value=None), Mock(return_value=None)
    monkeypatch.setattr(setup, "ask_save", ask_save)
    monkeypatch.setattr(setup, "ask_restore", lambda *_: choice)
    monkeypatch.setattr(setup, "ask_exit", ask_exit)
    entry = d.entry_by_key["solver_step_m"] = Mock()
    d.inputs["solver_step_m"].set(raw)
    before = _setup_view(d)
    d._update_cell_count_hint()
    assert d.cell_count_text.get() == "Enter a valid size within the 5,000-cell limit"
    for action in (d._start_run, d._step_lap, d._start_comparison, d._save_setup, d._restore_setup):
        entry.reset_mock()
        d.status_text.set("Waiting")
        action()
        message = d.status_text.get()
        assert "Cell size (max)" in message and reason in message
        assert message.startswith("Setup: ") == (action in (d._save_setup, d._restore_setup))
        entry.focus_set.assert_called_once_with()
        assert _setup_view(d) == before and d._lap_job is None and not d.run_in_progress
    review = setup.ExitReview.start(d)
    assert not review.plan(d) and review.choice is None
    ask_exit.assert_called_once_with(d, None, d.status_text.get().removeprefix("Setup: "))
    ask_save.assert_not_called()
    _spy(ui.threading.Thread).assert_not_called()
    _spy(ui.messagebox.showerror).assert_not_called()
    assert list(path.parent.iterdir()) == [path] and _file_snapshot(path) == saved
    assert not d.profile_store.path.exists() and not ui.default_run_directory().exists()


@pytest.mark.parametrize(("raw", "cells"), [
    (" 0.25 ", 785),
    ("5e-1", 392),
    ("0.5_0", 392),
    pytest.param("0" * 509 + "0.5", 392, id="512-characters"),
    ("195.39822368615580001", 392),  # Same binary value as the course length.
])
def test_cell_size_preserves_grid_and_raw_setup_text(desktop, raw, cells):
    d = desktop
    setup = ui.centerline_setup
    d.inputs["solver_step_m"].set(raw)
    d._update_cell_count_hint()
    assert d.cell_count_text.get() == f"Centerline grid: {cells} cells"
    assert d._read_run_inputs() == (DEFAULT, float(raw), 0.8)
    setup.validate_current_run(d)
    result = setup.capture(d)
    assert result["cells"] == cells and result["inputs"]["solver_step_m"] == raw
    path = setup.save(_setup_folder(d), "Grid", result)
    assert setup.read(d, path) == ("Grid", result)


@pytest.mark.parametrize("raw", [
    "0.5\u00a0", "\t0.5", "0.5\n", pytest.param("0" * 510 + "0.5", id="513-characters"),
    "1e-", "inf", "0", "0.01",
])
def test_cell_size_rejected_on_both_pose_grids(desktop, raw):
    d = desktop
    d.inputs["solver_step_m"].set(raw)
    for source in (None, d.track):
        with pytest.raises(ValueError, match="Cell size"):
            d._read_pose_grid(source)
    assert d.inputs["solver_step_m"].get() == raw


def test_cell_size_pose_sources_keep_independent_limits(desktop):
    d = desktop
    d.inputs["solver_step_m"].set(" 200 ")
    with pytest.raises(ValueError, match="within the course length"):
        d._read_run_settings()
    # The sampled path refines actual distances independently of coherent arcs.
    for source, expected_track in ((None, d.track), (d.track, d.track.refine(ui.POSE_PREVIEW_MAX_CELL_M))):
        step, track = d._read_pose_grid(source)
        assert step == 200 and track == expected_track


@pytest.mark.parametrize("key", CAR_INPUT_KEYS)
@pytest.mark.parametrize("raw", [
    "1\u00a0", "\t1", "1\n", pytest.param("0" * 512 + "1", id="513-characters"),
])
def test_garage_entry_shape_matches_setup_before_launch_or_copy(desktop, key, raw):
    d = desktop
    d.inputs[key].set(raw)
    before = _setup_view(d)
    with pytest.raises(ValueError, match="printable"):
        d._read_run_inputs()
    with pytest.raises(ValueError, match="printable"):
        ui.centerline_setup.capture(d)
    d._save_profile()
    assert d.status_text.get().startswith("Garage save: ") and "printable" in d.status_text.get()
    for action in (d._start_run, d._step_lap):
        error = _spy(ui.messagebox.showerror)
        error.reset_mock()
        action()
        error.assert_called_once()
        assert "printable" in error.call_args.args[1]
    _spy(ui.simpledialog.askstring).assert_not_called()
    _spy(ui.threading.Thread).assert_not_called()
    assert _setup_view(d) == before and not d.profile_store.path.exists()


@pytest.mark.parametrize(("key", "raw"), [
    ("top_speed_kph", "5e-324"),  # Positive but becomes zero when converted to m/s.
    ("peak_power_kw", "1e308"),  # Finite but cannot be expressed in watts.
    ("mass_kg", "1e-"),
    ("tire_radius_m", "0"),
])
def test_garage_rejects_invalid_model_before_grid_or_copy(desktop, monkeypatch, key, raw):
    d = desktop
    setup = ui.centerline_setup
    grid = Mock(wraps=setup.solver_track_for_course)
    monkeypatch.setattr(setup, "solver_track_for_course", grid)
    d.inputs[key].set(raw)
    before = _setup_view(d)
    with pytest.raises(ValueError):
        setup.capture(d)
    assert grid.call_count == 0
    with pytest.raises(ValueError):
        d._read_run_inputs()
    d._save_profile()
    assert d.status_text.get().startswith("Garage save: ")
    _spy(ui.simpledialog.askstring).assert_not_called()
    _spy(ui.threading.Thread).assert_not_called()
    assert _setup_view(d) == before and not d.profile_store.path.exists()


@pytest.mark.parametrize("side", ["A", "B"])
@pytest.mark.parametrize("bad", [
    pytest.param(replace(DEFAULT, top_speed_kph=5e-324), id="speed-underflow"),
    pytest.param(replace(DEFAULT, peak_power_kw=1e308), id="power-overflow"),
])
def test_garage_compare_only_checks_selected_models(desktop, side, bad):
    d = desktop
    saved = d.profile_store.save("Old copy", bad)
    d._refresh_profile_menus()
    prior = _file_snapshot(d.profile_store.path)
    d.compare_a_var.set(d.profile_id_to_display[saved.profile_id if side == "A" else BASE])
    d.compare_b_var.set(d.profile_id_to_display[saved.profile_id if side == "B" else BASE])
    d._start_comparison()
    error = _spy(ui.messagebox.showerror)
    error.assert_called_once()
    assert "Old copy" in error.call_args.args[1] and "model" in error.call_args.args[1]
    _spy(ui.threading.Thread).assert_not_called()
    # An unusable copy does not poison unrelated comparisons or editable values.
    d.inputs["mass_kg"].set("1e-")
    assert observe(d, PRIUS, compare=True) == expected(DEFAULT, None)
    assert _file_snapshot(d.profile_store.path) == prior


@pytest.mark.parametrize("key", CAR_INPUT_KEYS)
def test_garage_preserves_valid_text_and_precise_values(desktop, key):
    d = desktop
    raw = ("  " + str(getattr(DEFAULT, key)) + " ").rjust(512)
    d.inputs[key].set(raw)
    assert d._read_run_inputs() == (DEFAULT, 1.0, 0.8)
    assert ui.centerline_setup.capture(d)["inputs"][key] == raw
    save(d, "Original", DEFAULT)


@pytest.mark.parametrize(("raw", "message"), [
    ("100.000000000000001", "Driver request must be representable from 0 to 100%."),
    ("-1e-400", "Driver request must be representable from 0 to 100%."),
    ("1e-323", "Driver request must be representable from 0 to 100%."),
    ("101", "Driver request must be representable from 0 to 100%."),
    ("1e-", "Finish the driver request entry."),
    ("0e999999999999999999999", "Finish the driver request entry."),
    ("NaN", "Enter a finite driver request."),
    pytest.param("0" * 513, "Use 1 to 512 printable characters for driver request.", id="long"),
    ("80\t", "Use 1 to 512 printable characters for driver request."),
])
@pytest.mark.parametrize("action", ["_start_run", "_step_lap", "_start_comparison", "_save_setup"])
def test_driver_request_refused_before_launch_or_save(desktop, monkeypatch, raw, message, action):
    d = desktop
    entry = d.entry_by_key["torque_request_percent"] = Mock()
    canvas = d.settings_canvas = Mock()
    canvas.bbox.return_value = (0, 0, 320, 1200)
    canvas.winfo_rooty.return_value = 100
    canvas.winfo_height.return_value = 300
    canvas.canvasy.side_effect = lambda y: y
    entry.winfo_rooty.return_value = 700
    entry.winfo_height.return_value = 20
    prompt = Mock(return_value=None)
    monkeypatch.setattr(ui.centerline_setup, "ask_save", prompt)
    d.inputs["torque_request_percent"].set(raw)
    before = _setup_view(d)

    getattr(d, action)()

    _spy(ui.threading.Thread).assert_not_called()
    _spy(ui.messagebox.showerror).assert_not_called()
    prompt.assert_not_called()
    assert d._lap_job is None and not d.run_in_progress
    assert d.status_text.get() == ("Setup: " if action == "_save_setup" else "") + message
    entry.focus_set.assert_called_once_with()
    canvas.yview_moveto.assert_called_once()
    top = canvas.yview_moveto.call_args.args[0] * 1200
    assert top <= 600 and top + 300 >= 620
    assert _setup_view(d) == before and not _setup_folder(d).exists()
    assert not d.profile_store.path.exists() and not ui.default_run_directory().exists()


@pytest.mark.parametrize("raw", ["100.000000000000001", "-1e-400", "1e-323", "101", "1e-"])
def test_driver_request_blocks_restore_and_exit_save(desktop, monkeypatch, raw):
    from lapsim.ui import centerline_setup

    d = desktop
    folder = _setup_folder(d)
    path = centerline_setup.save(folder, "Control", centerline_setup.capture(d))
    prior = _file_snapshot(path)
    monkeypatch.setattr(centerline_setup, "ask_restore",
                        lambda app, _: (path, *centerline_setup.read(app, path)))
    d.inputs["torque_request_percent"].set(raw)
    before = _setup_view(d)
    d._restore_setup()
    assert d.status_text.get().startswith("Setup: ")
    assert "driver request" in d.status_text.get().lower()
    prompt = Mock(return_value=None)
    monkeypatch.setattr(centerline_setup, "ask_exit", prompt)
    review = centerline_setup.ExitReview.start(d)
    assert not review.plan(d) and review.choice is None
    prompt.assert_called_once_with(d, None, d.status_text.get().removeprefix("Setup: "))
    assert _setup_view(d) == before and _file_snapshot(path) == prior
    assert list(folder.iterdir()) == [path]
    _spy(ui.threading.Thread).assert_not_called()


@pytest.mark.parametrize("raw", [
    "2.49e-322", "80\n", "\t80", pytest.param("0" * 511 + "80", id="513-characters"),
])
@pytest.mark.parametrize("field", ["torque_request_percent", "road_grip_percent"])
def test_percentage_invalid_in_launch_setup_and_restore_preflight(desktop, field, raw):
    from lapsim.ui import centerline_setup

    d = desktop
    d.inputs[field].set(raw)
    before = _setup_view(d)
    read = d._read_run_settings if field == "torque_request_percent" else d._read_road_grip_multiplier
    with pytest.raises(ValueError):
        read()
    with pytest.raises(ValueError):
        centerline_setup.capture(d)
    with pytest.raises(ValueError):
        centerline_setup.validate_current_run(d)
    assert _setup_view(d) == before and not _setup_folder(d).exists()


@pytest.mark.parametrize(("raw", "multiplier"), [
    ("2.5e-322", 5e-324), ("3e-322", 5e-324), ("0.7", 0.7 / 100),
    ("  8_0  ", 0.8), ("125", 1.25),
])
def test_representable_grip_preserves_scale(desktop, raw, multiplier):
    desktop.inputs["road_grip_percent"].set(raw)
    assert desktop._read_road_grip_multiplier() == multiplier
    assert ui.centerline_setup.capture(desktop)["road_grip_multiplier"] == multiplier


@pytest.mark.parametrize(("raw", "fraction"), [
    ("-0.0", -0.0),
    ("0", 0.0),
    ("5e-322", 5e-324),  # A positive request still representable after / 100.
    ("2.5e-322", 5e-324),
    ("3e-322", 5e-324),
    ("0.7", 0.7 / 100),
    ("  8_0  ", 0.8),
    ("99.999999999999999", 1.0),
    (" 1e2 ", 1.0),
    pytest.param("0" * 510 + "80", 0.8, id="512-characters"),
    ("100", 1.0),
])
def test_centerline_setup_preserves_representable_request(desktop, raw, fraction):
    from lapsim.ui import centerline_setup

    d = desktop
    d.inputs["torque_request_percent"].set(raw)
    snapshot = centerline_setup.capture(d)
    assert snapshot["torque_request_fraction"] == fraction == d._read_run_settings()[0]
    assert snapshot["torque_request_fraction"].hex() == d._read_run_settings()[0].hex() == fraction.hex()
    path = centerline_setup.save(_setup_folder(d), "Request limit", snapshot)
    _, restored = centerline_setup.read(d, path)
    assert restored == snapshot and restored["inputs"]["torque_request_percent"] == raw


@pytest.mark.parametrize(("key", "raw"), [
    ("torque_request_percent", "-1e-322"),  # Would become signed zero after / 100.
    ("torque_request_percent", "1e-322"),
    ("torque_request_percent", "-1e-999"),  # Underflow in float(), before / 100.
    ("torque_request_percent", "1e-999"),
    ("torque_request_percent", "100.00000000000001"),
    ("torque_request_percent", "100.000000000000001"),  # Rounds to 100.0 as a float.
    pytest.param("torque_request_percent", "9" * 400, id="request-overflow"),
    pytest.param("road_grip_percent", "9" * 400, id="grip-overflow"),
    ("solver_step_m", "5e-324"),  # The grid-length ratio overflows.
    ("road_grip_percent", "-0.0"),
    ("road_grip_percent", "1e-322"),
    ("solver_step_m", "0.01"),  # More than 5,000 cells.
    ("solver_step_m", "inf"),
    ("mass_kg", "nan"),
    ("mass_kg", "1e-"),
])
def test_centerline_setup_rejects_unusable_values(desktop, key, raw):
    from lapsim.ui import centerline_setup

    d = desktop
    d.inputs[key].set(raw)
    before = _setup_view(d)
    with pytest.raises(ValueError):
        centerline_setup.capture(d)
    assert _setup_view(d) == before and not _setup_folder(d).exists()


def test_centerline_setup_never_converts_ai_inputs_to_centerline(desktop):
    from lapsim.ui import centerline_setup

    desktop.driving_mode_var.set("AI racing line (experimental)")
    with pytest.raises(ValueError):
        centerline_setup.capture(desktop)


@pytest.mark.parametrize("change", ["mass", "new_id"])
def test_centerline_setup_refuses_changed_garage_source(desktop, change):
    from lapsim.ui import centerline_setup

    d = desktop
    original_id = save(d, "Reference car", DEFAULT)
    snapshot = centerline_setup.capture(d)
    path = centerline_setup.save(_setup_folder(d), "Reference", snapshot)
    store = ProfileStore(d.profile_store.path)
    if change == "new_id":
        store.delete(original_id)
        assert store.save("Reference car", DEFAULT).profile_id != original_id
    else:
        data = json.loads(store.path.read_bytes())
        data["profiles"][0]["inputs"]["mass_kg"] = 1550.25
        store.path.write_text(json.dumps(data), encoding="utf-8")
    before = _setup_view(d), _file_snapshot(path), _file_snapshot(store.path)
    with pytest.raises(ValueError):
        centerline_setup.capture(d)
    with pytest.raises(ValueError):
        centerline_setup.read(d, path)
    assert before == (_setup_view(d), _file_snapshot(path), _file_snapshot(store.path))


@pytest.mark.parametrize("pending", ["edit", "unfinished", "detached", "run", "invalid"])
def test_centerline_setup_preview_cannot_discard_pending_inputs(desktop, monkeypatch, pending):
    from lapsim.ui import centerline_setup

    d = desktop
    snapshot = centerline_setup.capture(d)
    path = centerline_setup.save(_setup_folder(d), "Reference", snapshot)
    if pending == "detached":
        d._car_baseline = ()
    elif pending in ("edit", "unfinished"):
        d.inputs["mass_kg"].set("1500" if pending == "edit" else "1e-")
    else:
        d.inputs["torque_request_percent"].set("1e-" if pending == "run" else "120")
    before = _setup_view(d), _file_snapshot(path)
    prompt = Mock(side_effect=lambda app, folder: (path, *centerline_setup.read(app, path)))
    monkeypatch.setattr(centerline_setup, "ask_restore", prompt)
    d._restore_setup()
    prompt.assert_called_once_with(d, path.parent)
    assert d.status_text.get().startswith("Setup: ")
    assert before == (_setup_view(d), _file_snapshot(path))


@pytest.mark.parametrize("action", ["save", "restore"])
def test_centerline_setup_cancel_blocks_nested_actions(current_car, monkeypatch, action):
    from lapsim.ui import centerline_setup

    d = current_car
    if action == "restore":
        d.inputs["solver_step_m"].set("1e-")
    path = d.profile_store.path
    before = _setup_view(d), _file_snapshot(path)
    calls = []

    def cancel(app, _):
        assert app is d and not calls
        calls.append(action)
        d._save_setup()
        d._restore_setup()
        d._save_profile()
        d._start_run()
        d._request_close()
        return None

    monkeypatch.setattr(centerline_setup, "ask_restore", cancel)
    monkeypatch.setattr(centerline_setup, "ask_save", cancel)
    (d._save_setup if action == "save" else d._restore_setup)()
    assert calls == [action] and not d._launch_or_close_blocked()
    assert before == (_setup_view(d), _file_snapshot(path))
    assert not list(_setup_folder(d).glob("*.json"))
    _spy(ui.simpledialog.askstring).assert_not_called()
    _spy(ui.threading.Thread).assert_not_called()
    d.root.destroy.assert_not_called()


def _delete_review_state(d):
    return _setup_view(d), _file_snapshot(d.profile_store.path), {
        p.name: _file_snapshot(p) for p in _setup_folder(d).glob("*.json")
    }


@pytest.mark.parametrize("case", ["clean", "dirty", "source-drift"])
def test_delete_setup_protects_all_references_before_any_edit_dialog(deletion, case):
    from lapsim.ui import centerline_setup

    d, original, sibling = deletion
    folder = _setup_folder(d)
    d._select_profile(sibling.profile_id)
    centerline_setup.save(folder, "Wet", centerline_setup.capture(d))
    d._select_profile(original.profile_id)
    first = centerline_setup.save(folder, "Wet", centerline_setup.capture(d))
    d.inputs["solver_step_m"].set("0.25")
    d.inputs["road_grip_percent"].set("85")
    second = centerline_setup.save(folder, "Wet", centerline_setup.capture(d))
    assert centerline_setup.read(d, second)[1]["cells"] == 785
    if case == "dirty":
        _edit_car(d)
        d.inputs["mass_kg"].set("1e-")
    elif case == "source-drift":
        # A changed Garage car can fail Restore but still owns this stable ID.
        path = d.profile_store.path
        car_data = json.loads(path.read_bytes())
        car_data["profiles"][0]["inputs"]["mass_kg"] = 1550.25
        path.write_text(json.dumps(car_data), encoding="utf-8")
        d._refresh_profile_menus()
        d._select_profile(original.profile_id)
        with pytest.raises(ValueError):
            centerline_setup.read(d, second)

    def review(name, report):
        assert name == original.name and report.blocked and report.unreadable == ()
        assert sorted(report.matches) == sorted(("Wet", p.stem[:12]) for p in (first, second))
        assert d._switching_profile
        d._delete_profile()  # Nested Tk events cannot authorize another deletion.
        d._request_close()

    d._show_delete_dependencies = Mock(side_effect=review)
    before = _delete_review_state(d)
    d._delete_profile()
    d._show_delete_dependencies.assert_called_once()
    d._confirm_profile_switch.assert_not_called()
    d._confirm_delete.assert_not_called()
    d.root.destroy.assert_not_called()
    assert not d._switching_profile and _delete_review_state(d) == before


@pytest.mark.parametrize("damage", [
    "truncated", "renamed", "missing-id", "empty-inputs", "built-in-with-garage-digest",
])
def test_delete_setup_unreadable_dependency_blocks_without_trusting_its_name(deletion, damage):
    from lapsim.ui import centerline_setup

    d, original, _ = deletion
    snapshot = centerline_setup.capture(d)
    # Save with a fresh document digest. The dependency scan still needs an
    # unambiguous source reference and the right fields, without a lap replay.
    if damage == "missing-id":
        del snapshot["profile_id"]
    elif damage == "empty-inputs":
        snapshot["inputs"] = {}
    elif damage == "built-in-with-garage-digest":
        snapshot["profile_id"] = PRIUS
        assert snapshot["saved_car_sha256"]
    path = centerline_setup.save(_setup_folder(d), "Wet", snapshot)
    if damage == "truncated":
        path.write_bytes(b"{")
    elif damage == "renamed":
        path = path.rename(path.with_name("unknown.json"))
    _edit_car(d)
    d._show_delete_dependencies = Mock()
    before = _delete_review_state(d)
    d._delete_profile()
    d._show_delete_dependencies.assert_called_once()
    name, report = d._show_delete_dependencies.call_args.args
    assert name == original.name and report.blocked
    assert report.unreadable == (path.name,) and report.matches == ()
    d._confirm_profile_switch.assert_not_called()
    d._confirm_delete.assert_not_called()
    assert not d._switching_profile and _delete_review_state(d) == before


@pytest.mark.parametrize("late", ["linked", "damaged", "unrelated", "removed"])
def test_delete_setup_rechecks_after_final_confirmation(deletion, late):
    from lapsim.ui import centerline_setup

    d, original, sibling = deletion
    d._select_profile(sibling.profile_id)
    other = centerline_setup.capture(d)
    if late == "removed":
        centerline_setup.save(_setup_folder(d), "Earlier", other)
    d._select_profile(original.profile_id)
    snapshot = centerline_setup.capture(d)
    _edit_car(d)

    def confirm(name, copy_name, commit):
        assert (name, copy_name) == (original.name, "Revised")
        folder = _setup_folder(d)
        if late == "removed":
            path, = folder.glob("*.json")
            path.rename(path.with_suffix(".backup"))
        else:
            path = centerline_setup.save(folder, "New setup", other if late == "unrelated" else snapshot)
            if late == "damaged":
                path.write_bytes(b"{")
        before = _delete_review_state(d)
        with pytest.raises(ValueError):
            commit()
        assert _delete_review_state(d) == before

    d._confirm_delete.side_effect = confirm
    d._delete_profile()
    d._confirm_delete.assert_called_once()
    assert not d._switching_profile


@pytest.mark.parametrize("other", ["absent", "empty", "sibling", "new-id"])
def test_delete_setup_does_not_block_unreferenced_car(deletion, other):
    from lapsim.ui import centerline_setup

    d, original, sibling = deletion
    folder = _setup_folder(d)
    target = original
    if other == "empty":
        folder.mkdir()
    elif other == "sibling":
        d._select_profile(sibling.profile_id)
        centerline_setup.save(folder, "Sibling", centerline_setup.capture(d))
        d._select_profile(original.profile_id)
    elif other == "new-id":
        # Simulate external replacement with exactly the same name and seven values.
        centerline_setup.save(folder, "Older car", centerline_setup.capture(d))
        d.profile_store.delete(original.profile_id)
        target = d.profile_store.save(original.name, DEFAULT)
        assert target.profile_id != original.profile_id and target.inputs == original.inputs
        d._refresh_profile_menus()
        d._select_profile(target.profile_id)
    before = {p: _file_snapshot(p) for p in folder.glob("*.json")}
    d._show_delete_dependencies = Mock()
    d._delete_profile()
    d._show_delete_dependencies.assert_not_called()
    d._confirm_delete.assert_called_once()
    assert d._confirm_delete.call_args.args[:2] == (target.name, None)
    assert d.profile_store.list_profiles() == (sibling,) and not d._switching_profile
    assert {p: _file_snapshot(p) for p in folder.glob("*.json")} == before
    if other == "absent":
        assert not folder.exists()
    elif other == "sibling":
        path, = before
        assert centerline_setup.read(d, path)[1]["profile_id"] == sibling.profile_id


@pytest.mark.parametrize("route", ["save", "exit"])
def test_delete_setup_writer_contention_preserves_form_until_retry(deletion, monkeypatch, route):
    from lapsim.ui import centerline_setup

    d, _, _ = deletion
    d.inputs["road_grip_percent"].set("85")
    snapshot = centerline_setup.capture(d)
    before = _delete_review_state(d)
    monkeypatch.setattr(centerline_setup, "ask_save", lambda *_: "Wet")
    monkeypatch.setattr(centerline_setup, "ask_exit", lambda *_: ("save", "Wet"))
    plan = centerline_setup.ExitReview.start(d)
    if route == "exit":
        assert plan.plan(d) and plan.choice is not None
    with ProfileStore(d.profile_store.path)._writer_guard():
        if route == "save":
            d._save_setup()
            assert "Garage is busy" in d.status_text.get()
        else:
            with pytest.raises(OSError, match="Garage is busy"):
                plan.commit(d)
    assert not d._switching_profile and _delete_review_state(d) == before
    if route == "save":
        d._save_setup()
    else:
        plan.commit(d)
    path, = _setup_folder(d).iterdir()
    assert centerline_setup.read(d, path) == ("Wet", snapshot)
    assert _file_snapshot(d.profile_store.path) == before[1]


def test_delete_setup_source_removed_between_capture_and_publication(deletion, monkeypatch):
    from lapsim.ui import centerline_setup

    d, original, sibling = deletion
    store = d.profile_store
    before = _setup_view(d)
    capture = centerline_setup.capture
    captures = []

    def interleave(app):
        snapshot = capture(app)
        captures.append(snapshot)
        if len(captures) == 2:  # Commit-time recapture completed, file not yet published.
            ProfileStore(store.path).delete(original.profile_id)
        return snapshot

    monkeypatch.setattr(centerline_setup, "capture", interleave)
    monkeypatch.setattr(centerline_setup, "ask_save", lambda *_: "Wet")
    d._save_setup()
    assert len(captures) == 2 and captures[0] == captures[1]
    assert store.list_profiles() == (sibling,)
    assert "source car changed" in d.status_text.get()
    assert _setup_view(d) == before and not d._switching_profile
    assert not _setup_folder(d).exists()


def test_delete_setup_new_reference_after_garage_staging_prevents_replacement(deletion, monkeypatch):
    from contextlib import contextmanager

    from lapsim.ui import centerline_setup

    d, original, sibling = deletion
    setup = centerline_setup.capture(d)
    store = d.profile_store
    guard = store._writer_guard
    before = _setup_view(d), _file_snapshot(store.path)

    @contextmanager
    def setup_first():
        stage, = store.path.parent.glob(".car_profiles_*.tmp")
        assert json.loads(stage.read_bytes())["profiles"] == [asdict(sibling)]
        centerline_setup.save(_setup_folder(d), "Wet", setup)
        with guard():
            yield

    def confirm(name, copy_name, commit):
        with pytest.raises(ValueError, match="setups changed"):
            commit()

    monkeypatch.setattr(store, "_writer_guard", setup_first)
    d._confirm_delete.side_effect = confirm
    d._delete_profile()
    d._confirm_delete.assert_called_once()
    assert before == (_setup_view(d), _file_snapshot(store.path))
    assert store.list_profiles() == (original, sibling)
    assert not list(store.path.parent.glob(".car_profiles_*.tmp"))
    path, = _setup_folder(d).iterdir()
    assert centerline_setup.read(d, path) == ("Wet", setup)


def _restore_picker(d, monkeypatch, exercise):
    """Exercise the real Restore list and selection handlers without a Tk root."""
    from lapsim.ui import centerline_setup

    menu, confirm, view = Mock(), Mock(), Mock()
    rows = []
    menu.insert.side_effect = lambda _, text: rows.append(text)
    menu.curselection.return_value = ()
    monkeypatch.setattr(centerline_setup, "tk", NS(
        Listbox=Mock(return_value=menu), Frame=Mock(), Label=Mock(), Scrollbar=Mock(),
    ))
    monkeypatch.setattr(centerline_setup, "_preview", lambda _: view)

    def modal(app, title, action, build):
        assert app is d and title == "Restore Centerline setup" and action == "Restore"
        choose = build(Mock(), confirm)
        event, changed = menu.bind.call_args.args
        assert event == "<<ListboxSelect>>"

        def select(row):
            menu.curselection.return_value = (rows.index(row),) if row else ()
            changed(None)
            assert view.configure.call_args.kwargs["state"] == "disabled"
            return confirm.configure.call_args.kwargs["state"], view.insert.call_args.args[1]

        return exercise(rows, select, choose)

    dialog = Mock(side_effect=modal)
    monkeypatch.setattr(centerline_setup, "_modal", dialog)
    d._restore_setup()
    dialog.assert_called_once()


def _unavailable_preview(result, filename):
    state, body = result
    assert state == "disabled"
    assert body.startswith(f"Cannot restore this setup.\nUnavailable · {filename}\n")
    assert "centerline_setups" in body and "backup" in body.lower()
    assert "/" not in body and "\\" not in body.split("\n", 2)[2]


@pytest.mark.parametrize("filename", ["unknown.json", "Other plan.JsOn", "UPPER.JSON"])
def test_restore_only_renamed_file_matches_garage_without_opening_it(deletion, monkeypatch, filename):
    from lapsim.ui import centerline_setup

    d, source, _ = deletion
    folder = _setup_folder(d)
    path = centerline_setup.save(folder, "Wet", centerline_setup.capture(d))
    path.rename(folder / filename)
    (folder / "notes.txt").write_bytes(b"ignore")
    before = _setup_view(d), {p: _file_snapshot(p) for p in folder.iterdir()}
    reader = Mock(side_effect=AssertionError("Do not open unrecognized filenames"))
    monkeypatch.setattr(centerline_setup.desktop, "_retained_bytes", reader)

    def visit(rows, select, choose):
        assert rows == [f"Unavailable · {filename}"]
        _unavailable_preview(select(rows[0]), filename)
        assert choose() is None

    _restore_picker(d, monkeypatch, visit)
    assert centerline_setup.review_deletion(folder, source.profile_id).unreadable == (filename,)
    assert before == (_setup_view(d), {p: _file_snapshot(p) for p in folder.iterdir()})
    reader.assert_not_called()


@pytest.mark.parametrize("case", ["renamed", "damage", "missing-id", "directory"])
def test_restore_valid_sibling_then_unavailable_revokes_preview(deletion, monkeypatch, case):
    from lapsim.ui import centerline_setup

    d, source, _ = deletion
    folder = _setup_folder(d)
    snapshot = centerline_setup.capture(d)
    good = centerline_setup.save(folder, "Dry", snapshot)
    if case == "directory":
        bad = folder / ("f" * 64 + ".json")
        bad.mkdir()
    else:
        other = snapshot.copy()
        if case == "missing-id":
            del other["profile_id"]
        bad = centerline_setup.save(folder, "Wet", other)
        if case == "renamed":
            bad = bad.rename(folder / "Wet.JSON")
        elif case == "damage":
            bad.write_bytes(b"{")
    before = _setup_view(d), _file_snapshot(good)
    report = centerline_setup.review_deletion(folder, source.profile_id)
    assert report.unreadable == (bad.name,) and report.matches == (("Dry", good.stem[:12]),)

    def visit(rows, select, choose):
        valid = f"{good.stem[:12]} · Dry"
        blocked = f"Unavailable · {bad.name}"
        assert sorted(rows) == sorted([valid, blocked])
        assert select(valid)[0] == "normal" and choose() == (good, "Dry", snapshot)
        _unavailable_preview(select(blocked), bad.name)
        assert choose() is None
        assert select(valid)[0] == "normal" and choose() == (good, "Dry", snapshot)
        assert select(None)[0] == "disabled" and choose() is None

    _restore_picker(d, monkeypatch, visit)
    assert before == (_setup_view(d), _file_snapshot(good))


@pytest.mark.parametrize("change", ["removed", "damaged", "source"])
@pytest.mark.parametrize("commit", [False, True], ids=["reselect", "commit"])
def test_restore_rechecks_open_choice_after_invalidation(deletion, monkeypatch, change, commit):
    from lapsim.ui import centerline_setup

    d, source, _ = deletion
    folder = _setup_folder(d)
    path = centerline_setup.save(folder, "Dry", centerline_setup.capture(d))
    before = _setup_view(d)

    def visit(rows, select, choose):
        row, = rows
        assert select(row)[0] == "normal"
        if change == "removed":
            path.rename(path.with_suffix(".backup"))
        elif change == "damaged":
            path.write_bytes(b"{")
        else:
            ProfileStore(d.profile_store.path).delete(source.profile_id)
        if commit:
            # Without a new selection event the desktop must reject the stale
            # choice after the dialog closes, before replacing any inputs.
            return choose()
        _unavailable_preview(select(row), path.name)
        assert choose() is None

    _restore_picker(d, monkeypatch, visit)
    assert _setup_view(d) == before
    if commit:
        assert d.status_text.get().startswith("Setup: ")
        expected = {"removed": "missing", "damaged": "damaged", "source": "source car"}
        assert expected[change] in d.status_text.get().lower()


def test_restore_nonprinting_filename_never_reaches_widgets_verbatim(desktop, monkeypatch):
    folder = _setup_folder(desktop)
    folder.mkdir()
    name = "name\u202eabc.json"
    (folder / name).write_bytes(b"{}")

    def visit(rows, select, choose):
        assert rows == [f"Unavailable · {name!a}"]
        _unavailable_preview(select(rows[0]), ascii(name))
        assert choose() is None

    _restore_picker(desktop, monkeypatch, visit)
