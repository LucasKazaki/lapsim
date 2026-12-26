"""A verified comparison can seed a fresh run only without changing its inputs."""

from copy import deepcopy
from dataclasses import replace
from math import degrees, inf, nextafter, radians

import pytest

from lapsim.dynamics import (
    PlanarEnvironment, PlanarRoad, PlanarVehicleConfig, RectangularGripPatch, RoadDomain,
)
from lapsim.experiments.dynamics_record import (
    DynamicsComparisonRecord, _canonical_json, _content_id, default_dynamics_run_directory,
)
from lapsim.ui.dynamics_lab import (
    DynamicsLab, ManeuverSettings, SYNTHETIC_CONFIG, run_maneuver_pair,
)
from lapsim.ui.lab_draft import draft_settings, steering_degrees
from lapsim.ui.lab_replay import verify_lab_record


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    patch = RectangularGripPatch(
        -1.0, nextafter(0.8, 0.0), -1.0, 0.0, 0.61, "assumed_low_grip",
    )
    return ManeuverSettings(
        PlanarVehicleConfig(**{**SYNTHETIC_CONFIG, "mass_kg": nextafter(320.0, inf)}),
        12.5, radians(0.21), 0.02, 0.01, (-0.0, 1.0, 120.0, 120.0),
        (0.0, 0.0, 110.0, nextafter(130.0, inf)), equal_total_required=False,
        environment=PlanarEnvironment(
            -2.25, 1.5, 1.275, 0.8, PlanarRoad(base_friction_multiplier=1.1, patches=(patch,)),
        ),
    )


def _save(settings):
    _, runs, run_id, error = DynamicsLab._compare_and_save(settings)
    assert error is None and runs is not None and run_id is not None
    return runs, run_id


def test_editable_setup_reproduces_both_saved_runs(setup):
    runs, run_id = _save(setup)
    path = default_dynamics_run_directory() / f"{run_id}.json"
    before = path.read_bytes(), path.stat().st_mtime_ns
    _, data = verify_lab_record(run_id)
    original = deepcopy(data)
    draft = draft_settings(data)
    assert draft == setup
    assert run_maneuver_pair(draft) == runs
    assert data == original
    assert before == (path.read_bytes(), path.stat().st_mtime_ns)
    data["inputs"]["controls"]["B"][0]["drive_torques_nm"][3] = 0.0
    assert draft.torque_b_nm == setup.torque_b_nm
    path.write_bytes(before[0][:-10])
    with pytest.raises(ValueError, match="missing or damaged"):
        verify_lab_record(run_id)


@pytest.mark.parametrize("angle", [0.21, -0.21, 30.0, -0.0, 1.2345678901234567])
def test_exact_steering_through_degree_entry(angle):
    saved = radians(angle)
    if abs(angle) == 0.21:
        assert radians(degrees(saved)) != saved
    assert radians(float(repr(steering_degrees(saved)))).hex() == saved.hex()


@pytest.mark.parametrize("other", [
    "gravity", "domain", "base material", "patch material", "steering",
])
def test_legitimate_replay_can_be_read_only(setup, other):
    road = setup.environment.road
    if other == "gravity":
        setup = replace(setup, config=replace(setup.config, gravity_mps2=9.81))
    elif other == "domain":
        road = replace(road, valid_domain=RoadDomain(-5, 5, -5, 5))
    elif other == "base material":
        road = replace(road, base_material_id="test_surface")
    elif other == "patch material":
        road = replace(road, patches=(replace(road.patches[0], material_id="grip_patch"),))
    else:
        setup = replace(setup, steering_angle_rad=0.0009)
    _, run_id = _save(replace(setup, environment=replace(setup.environment, road=road)))
    _, data = verify_lab_record(run_id)
    with pytest.raises(ValueError):
        draft_settings(data)


def test_verified_legacy_uses_implicit_common_radius_without_editing_source(setup):
    setup = replace(setup, equal_total_required=True, torque_b_nm=setup.torque_a_nm,
                    environment=PlanarEnvironment())
    _, run_id = _save(setup)
    _, payload = verify_lab_record(run_id)
    del payload["run_id"]
    for side in ("A", "B"):
        for command in payload["inputs"]["controls"][side]:
            del command["wheel_radii_m"]
        for evaluation in payload["runs"][side]["evaluations"]:
            del evaluation["axle_constraint_reactions_nm"]
    legacy = DynamicsComparisonRecord(_content_id(payload), _canonical_json(payload))
    legacy.save(default_dynamics_run_directory() / f"{legacy.run_id}.json")
    report, data = verify_lab_record(legacy.run_id)
    assert "Legacy v1" in report
    assert draft_settings(data) == setup
    assert data == legacy.to_dict()


def test_draft_clock_projection_preserves_every_interval_at_ten_seconds(setup):
    # Exercise just the input projection. The verifier's actual ten-second
    # replay is covered separately in test_dynamics_record.
    _, run_id = _save(setup)
    _, data = verify_lab_record(run_id)
    inputs = data["inputs"]
    dt = 10.0 / 147
    assert 147 * dt > 10.0
    inputs["output_step_s"] = dt
    for side in ("A", "B"):
        inputs["controls"][side] = inputs["controls"][side][:1] * 147
    draft = draft_settings(data)
    assert draft.duration_s == 10.0 and draft.step_count == 147
    assert draft.output_step_s == dt
    inputs["output_step_s"] = 10.0 / 146
    with pytest.raises(ValueError):
        draft_settings(data)


def test_no_silent_projection_of_noneditable_fields(setup):
    _, run_id = _save(setup)
    _, data = verify_lab_record(run_id)
    with pytest.raises(ValueError):
        draft_settings({**data, "schema_version": True})
    for path, value in (
        (("vehicle_config", "mass_kg"), 2**53 + 1),
        (("vehicle_config", "low_speed_regularization_mps"), 0.51),
        (("vehicle_config", "maximum_integration_step_s"), 0.001),
        (("environment", "drag_area_m2"), True),
        (("initial_state", "v_mps"), 0.1),
        (("controls", "A", 1, "external_force_y_n"), 10.0),
        (("controls", "B", 1, "drive_torques_nm", 1), 10.0),
        (("controls", "B", 0, "brake_torques_nm", 3), 1.0),
        (("controls", "B", 0, "wheel_radii_m"), [0.2] * 4),
        (("equal_total_required",), 0),
    ):
        changed = deepcopy(data)
        target = changed["inputs"]
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value
        with pytest.raises(ValueError):
            draft_settings(changed)


@pytest.mark.parametrize("key", ["mass", "steering"])
def test_integer_api_inputs_verified_but_not_silently_retyped(setup, key):
    if key == "mass":
        setup = replace(setup, config=replace(setup.config, mass_kg=320))
    else:
        setup = replace(setup, steering_angle_rad=0)
    _, run_id = _save(setup)
    _, data = verify_lab_record(run_id)
    values = data["inputs"]
    raw = (values["vehicle_config"]["mass_kg"] if key == "mass"
           else values["controls"]["A"][0]["steering_angles_rad"][0])
    assert type(raw) is int
    with pytest.raises(ValueError):
        draft_settings(data)


@pytest.fixture
def edits(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    return {
        "config.mass_kg": " 310.000 ", "maneuver.duration_s": "1e-",
        "environment.x_min_m": "", "torque.A.0": "-0.0", "torque.B.3": "−",
        "patch_enabled": False, "equal_total": True,
    }


def test_drafts_keep_raw_edits_separate_from_results(edits, monkeypatch):
    import json
    from lapsim.ui import lab_draft as store

    runs = default_dynamics_run_directory()
    folder = store.default_draft_directory()
    assert folder == runs.with_name("dynamics_drafts")
    assert store.list_drafts() == [] and not runs.exists() and not folder.exists()
    old = edits.copy()
    names = iter(["Draft-2026-12-25_130000.000001Z-ffffffffffff.json",
                  "Draft-2026-12-25_130000.000002Z-000000000000.json"])
    monkeypatch.setattr(store, "_draft_name", lambda: next(names))
    first = store.save_draft(edits, None)
    before = first.read_bytes(), first.stat().st_mtime_ns
    document = json.loads(before[0])
    assert document["record_type"] == "four_wheel_settings_draft"
    assert document["fields"] == old and "runs" not in document and "run_id" not in document
    edits["config.mass_kg"] = "not a number"
    second = store.save_draft(edits, "d" * 64)
    assert first.parent == second.parent == folder and not runs.exists()
    assert store.list_drafts() == [second, first]
    assert store.load_draft(first, edits) == (old, None)
    restored, source = store.load_draft(second, old)
    assert restored == edits and source == "d" * 64
    restored.clear()
    assert store.load_draft(second, old) == (edits, source)
    assert (first.read_bytes(), first.stat().st_mtime_ns) == before


@pytest.mark.parametrize("change", [
    {"equal_total": 1}, {"patch_enabled": "false"}, {"config.mass_kg": 300.0},
    {"torque.B.3": None}, {"torque.A.0": ["1"]}, {"config.mass_kg": "x" * 513},
    {"": "0"}, {"config.mass_kg": "\x00"}, {"config.mass_kg": "\ud800"},
    {str(i): "" for i in range(129)}, {str(i): "±" * 512 for i in range(100)},
], ids=["integer", "flag", "number", "null", "list", "long", "empty key",
        "nul", "surrogate", "many", "oversize"])
def test_draft_refuses_unrepresentable_edits(edits, change):
    from lapsim.ui import lab_draft as store

    with pytest.raises(ValueError):
        store.save_draft(edits | change, None)
    assert store.list_drafts() == []


@pytest.mark.parametrize("source", ["", "f" * 63, "A" * 64, "../other", 1, False])
def test_draft_refuses_ambiguous_source(edits, source):
    from lapsim.ui import lab_draft as store

    with pytest.raises(ValueError):
        store.save_draft(edits, source)
    assert store.list_drafts() == []


def test_draft_rejects_changed_template_corruption_and_foreign_name(edits, tmp_path):
    from lapsim.ui import lab_draft as store

    path = store.save_draft(edits, None)
    raw = path.read_bytes()
    for template in (edits | {"extra": ""}, {"equal_total": False}, edits | {"equal_total": ""}):
        with pytest.raises(ValueError):
            store.load_draft(path, template)
    other = tmp_path / path.name
    other.write_bytes(raw)
    alias = path.with_name("Draft-2026-12-26_120000.123456Z-abcdef123456.json")
    alias.write_bytes(raw)
    for foreign in (other, alias, path.parent / ".." / path.parent.name / path.name):
        with pytest.raises(ValueError):
            store.load_draft(foreign, edits)
    for changed in (raw[:-10], raw.replace(b"310.000", b"311.000"),
                    b'{"fields":{},' + raw[1:], b"\xff", b"[" * 2000, b"0" * 65537):
        path.write_bytes(changed)
        with pytest.raises(ValueError):
            store.load_draft(path, edits)
    assert edits["config.mass_kg"] == " 310.000 "


def test_draft_rejects_aliased_entries_and_directory(edits, tmp_path):
    from lapsim.ui import lab_draft as store

    path = store.save_draft(edits, None)
    hidden = tmp_path / "original"
    hidden.hardlink_to(path)
    assert store.list_drafts() == []
    with pytest.raises(ValueError):
        store.load_draft(path, edits)
    path.unlink()
    try:
        path.symlink_to(hidden)
    except OSError:
        return  # Windows can deny creation of symbolic links.
    assert store.list_drafts() == []
    with pytest.raises(ValueError):
        store.load_draft(path, edits)
    path.unlink()
    path.parent.rmdir()
    path.parent.symlink_to(tmp_path, target_is_directory=True)
    for action in (store.list_drafts, lambda: store.save_draft(edits, None),
                   lambda: store.load_draft(path, edits)):
        with pytest.raises(ValueError):
            action()
    assert hidden.is_file()


def test_draft_publish_never_clobbers_prior_file(edits, monkeypatch):
    from lapsim.ui import lab_draft as store

    path = store.save_draft(edits, None)
    prior = path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_ino
    monkeypatch.setattr(store, "_draft_name", lambda: path.name)
    with pytest.raises(FileExistsError):
        store.save_draft(edits | {"config.mass_kg": "500"}, "a" * 64)
    assert list(path.parent.iterdir()) == [path]
    assert (path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_ino) == prior


def test_draft_refuses_staging_error_without_publication(edits, monkeypatch):
    from lapsim.ui import lab_draft as store

    prior = store.save_draft(edits, None)
    before = prior.read_bytes()

    def fail(_fd):
        raise OSError("flush failed")

    monkeypatch.setattr(store.os, "fsync", fail)
    with pytest.raises(OSError, match="flush failed"):
        store.save_draft(edits, None)
    assert list(prior.parent.iterdir()) == [prior] and prior.read_bytes() == before


def test_draft_stage_substitution_retains_the_foreign_entry(edits, tmp_path, monkeypatch):
    from lapsim.ui import lab_draft as store

    replacement = tmp_path / "untouched"
    replacement.write_bytes(b"someone else's file")
    snapshot = store._snapshot

    def swap(stage):
        data = snapshot(stage)
        replacement.replace(stage)
        return data

    monkeypatch.setattr(store, "_snapshot", swap)
    with pytest.raises(OSError, match="verify the draft"):
        store.save_draft(edits, None)
    foreign, = store.default_draft_directory().iterdir()
    assert foreign.read_bytes() == b"someone else's file" and not store.list_drafts()


def test_draft_publication_failure_reports_committed_file(edits, monkeypatch):
    from lapsim.ui import lab_draft as store

    prior = store.save_draft(edits, None)
    before = prior.read_bytes()
    snapshot = store._snapshot

    def reject_published(path):
        if path.suffix == ".json":
            raise PermissionError("final read denied")
        return snapshot(path)

    with monkeypatch.context() as patch:
        patch.setattr(store, "_snapshot", reject_published)
        with pytest.raises(OSError, match="Draft written, but access could not be verified"):
            store.save_draft(edits, None)
    written, = [p for p in store.list_drafts() if p != prior]
    assert store.load_draft(written, edits) == (edits, None)
    assert prior.read_bytes() == before


def test_draft_stage_cleanup_distinguishes_readable_from_unusable_save(edits, monkeypatch):
    import warnings
    from lapsim.ui import lab_draft as store

    def failed_removal(stage, owner):
        raise OSError("could not remove staging name")

    cleanup = store._remove_stage
    monkeypatch.setattr(store, "_remove_stage", failed_removal)
    if store.os.name == "nt":
        # Windows no-replace rename consumes the stage without a second link.
        saved = store.save_draft(edits, None)
        assert list(saved.parent.iterdir()) == [saved]
        assert store.load_draft(saved, edits) == (edits, None)
        return

    with pytest.raises(OSError, match="Draft written, but access could not be verified"):
        store.save_draft(edits, None)
    assert store.list_drafts() == []
    folder = store.default_draft_directory()
    remaining, = folder.glob("*.json")
    assert remaining.stat().st_nlink == 2

    def failed_after_removal(stage, owner):
        cleanup(stage, owner)
        raise OSError("removed but reported failure")

    monkeypatch.setattr(store, "_remove_stage", failed_after_removal)
    with pytest.warns(store.DraftCleanupWarning):
        saved = store.save_draft(edits, None)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        second = store.save_draft(edits, None)
    assert set(store.list_drafts()) == {saved, second}
    for draft in (saved, second):
        assert store.load_draft(draft, edits) == (edits, None)


def test_preview_matches_form_order_units_and_wheel_columns():
    import json
    from lapsim.ui.lab_draft import preview_rows

    # The stored object sorts its keys. It must still read like the form,
    # including neighboring A and B requests for each physical wheel.
    keys = [
        "maneuver.initial_speed_mps", "maneuver.steering_angle_deg",
        "maneuver.duration_s", "maneuver.output_step_s",
        *(f"torque.{side}.{i}" for i in range(4) for side in "AB"),
        "equal_total", "environment.wind_world_x_mps", "environment.wind_world_y_mps",
        "environment.air_density_kgpm3", "environment.drag_area_m2",
        "environment.base_friction_multiplier", "patch_enabled",
        "environment.x_min_m", "environment.x_max_m", "environment.y_min_m",
        "environment.y_max_m", "environment.patch_friction_multiplier",
        *(f"config.{key}" for key in SYNTHETIC_CONFIG),
    ]
    fields: dict[str, str | bool] = {key: key for key in sorted(keys)}
    fields.update(equal_total=True, patch_enabled=False)
    rows = preview_rows(fields)
    assert len(rows) == len(fields) == 35
    assert [name for name, _ in rows] == [
        "Starting speed (m/s)", "Front steer (deg)", "Duration (s)", "Output step (s)",
        "A FL torque (N·m)", "B FL torque (N·m)", "A FR torque (N·m)", "B FR torque (N·m)",
        "A RL torque (N·m)", "B RL torque (N·m)", "A RR torque (N·m)", "B RR torque (N·m)",
        "Require equal total torque", "Wind world X (m/s)", "Wind world Y (m/s)",
        "Air density (kg/m³)", "Drag area CdA (m²)", "Base grip scale (×)",
        "Enable low-grip rectangle", "Patch X min (m)", "Patch X max (m)",
        "Patch Y min (m)", "Patch Y max (m)", "Patch grip scale (×)", "Mass (kg)",
        "Yaw inertia (kg·m²)", "CG to front axle (m)", "CG to rear axle (m)",
        "Front track (m)", "Rear track (m)", "Wheel radius (m)", "Wheel inertia (kg·m²)",
        "Tire μ (unitless)", "Longitudinal stiffness (N/slip)", "Cornering stiffness (N/rad)",
    ]
    for key, (_, value) in zip(keys, rows, strict=True):
        if key in ("equal_total", "patch_enabled"):
            assert value == ("On" if fields[key] else "Off")
        else:
            assert json.loads(value) == key


def test_preview_keeps_unfinished_edits_unambiguous_and_restorable(edits):
    import json
    from lapsim.ui.lab_draft import load_draft, preview_rows, save_draft

    tricky = 'Off\t"\\\r\n\u202e\u2028\x7f'
    edits.update({"torque.B.3": tricky, "maneuver.output_step_s": "  "})
    path = save_draft(edits, "a" * 64)
    raw = path.read_bytes()
    restored, _ = load_draft(path, edits)
    rows = preview_rows(restored)
    assert rows == [
        ("Duration (s)", '"1e-"'), ("Output step (s)", '"  "'),
        ("A FL torque (N·m)", '"-0.0"'), ("B RR torque (N·m)", json.dumps(tricky)),
        ("Require equal total torque", "On"), ("Enable low-grip rectangle", "Off"),
        ("Patch X min (m)", '""'), ("Mass (kg)", '" 310.000 "'),
    ]
    assert all(value.isprintable() for _, value in rows)
    assert restored == edits and path.read_bytes() == raw
    assert load_draft(path, edits) == (edits, "a" * 64)
