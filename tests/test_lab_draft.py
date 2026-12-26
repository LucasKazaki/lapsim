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
