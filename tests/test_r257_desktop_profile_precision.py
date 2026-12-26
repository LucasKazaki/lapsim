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
    pytest.param("road_grip_percent", "nan", "road grip", id="grip"),
    pytest.param("solver_step_m", "0", "Cell size", id="grid"),
    pytest.param("solver_step_m", "0.01", "5000-cell", id="cap"),
])
def test_invalid_settings_block_both(desktop, key, value, reason):
    desktop.inputs[key].set(value)
    for action in (desktop._start_run, desktop._start_comparison):
        ui.messagebox.showerror.reset_mock()
        action()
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
    assert d.compare_a_var.get() in d.profile_display_to_id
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
    before = _selection(d)
    path = d.profile_store.path
    stamp = path.read_bytes(), path.stat().st_mtime_ns
    d._delete_profile()
    assert d._confirm_delete.call_count == int(stage != "edits")
    assert before == _selection(d) and not d._switching_profile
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
    before = _selection(d), d.profile_store.path.read_bytes()
    d._delete_profile()
    d._confirm_profile_switch.assert_not_called()
    d._confirm_delete.assert_not_called()
    assert before == (_selection(d), d.profile_store.path.read_bytes())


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
        before = _selection(d), path.read_bytes() if path.exists() else None
        with pytest.raises((OSError, ValueError)):
            commit()
        assert before == (_selection(d), path.read_bytes() if path.exists() else None)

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
    before = _selection(d), d.profile_store.path.read_bytes()
    d._delete_profile()
    assert before == (_selection(d), d.profile_store.path.read_bytes())
    assert not d._switching_profile


def test_delete_failed_replacement_leaves_no_copy_or_stage(deletion, monkeypatch):
    d, original, sibling = deletion
    _edit_car(d)
    path = d.profile_store.path
    before = _selection(d), path.read_bytes()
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
    assert before == (_selection(d), path.read_bytes()) and not d._switching_profile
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
