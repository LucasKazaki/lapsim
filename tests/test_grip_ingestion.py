"""Regression checks for the grip values consumed by each simulation path."""

from collections import Counter
from dataclasses import replace
from hashlib import sha256
import json
from math import hypot, isfinite

import pytest

from lapsim.courses.course_bundle import CourseBundle
from lapsim.dynamics import (
    PlanarControls, PlanarEnvironment, PlanarRoad, PlanarState,
    RectangularGripPatch, run_planar_dynamics,
)
from lapsim.experiments import LapRunSettings, RunRecord, capture_lap_run
from lapsim.experiments.dynamics_record import (
    DynamicsComparisonRecord, capture_dynamics_comparison,
)
from lapsim.optimization.pose_driver import synthetic_pose_vehicle
from lapsim.optimization.road_grip_schedule import world_patch_grip_schedule
from lapsim.profiles import build_vehicle
from lapsim.ui.course_catalog import SYNTHETIC_DEMO_COURSE_ID, load_course
from lapsim.ui.garage import CAR_INPUT_KEYS, ProfileStore
from lapsim.ui.presets import VehicleSetup, make_prius_benchmark
from lapsim.ui.simulation import (
    apply_uniform_road_grip, endurance_run_config, path_solver_settings, run_one_lap,
)

from test_course_bundle import _manifest


def _write_profile(path, tire_mu_token):
    setup = VehicleSetup()
    inputs = {key: getattr(setup, key) for key in CAR_INPUT_KEYS}
    inputs["tire_mu"] = "TEST_GRIP_VALUE"
    payload = {
        "schema_version": 1,
        "profiles": [{"profile_id": "user:grip-check", "name": "Grip check", "inputs": inputs}],
    }
    path.write_text(
        json.dumps(payload).replace('"TEST_GRIP_VALUE"', tire_mu_token),
        encoding="utf-8",
    )


@pytest.mark.parametrize("token", ["NaN", "Infinity", "-Infinity", "1e309"])
def test_profile_reader_blocks_nonfinite_tire_mu(tmp_path, token):
    path = tmp_path / "profile.json"
    _write_profile(path, token)
    with pytest.raises(ValueError, match="finite"):
        ProfileStore(path).list_profiles()


@pytest.mark.parametrize("token", ["true", "false", '"0.9"', "null", "1" + "0" * 400])
def test_profile_reader_rejects_malformed_tire_mu(tmp_path, token):
    path = tmp_path / "profile.json"
    _write_profile(path, token)
    with pytest.raises(ValueError, match="tire_mu"):
        ProfileStore(path).list_profiles()


@pytest.mark.parametrize("token", ["0.9", "NaN", "1e309"])
def test_geometry_course_bundle_rejects_added_grip_metadata(tmp_path, token):
    path = tmp_path / "course.json"
    payload = _manifest()
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert CourseBundle.load(path).track.closed
    payload["road_grip_multiplier"] = "TEST_GRIP_VALUE"
    path.write_text(json.dumps(payload).replace('"TEST_GRIP_VALUE"', token), encoding="utf-8")
    with pytest.raises(ValueError, match="course.bundle.*(?:exactly|nonfinite)|nonfinite course-bundle"):
        CourseBundle.load(path)


def _planar_record(road, *, config=None):
    config = config if config is not None else synthetic_pose_vehicle()
    initial = PlanarState(u_mps=8.0, v_mps=0.9, wheel_speeds_rad_s=(34.0,) * 4)
    controls = (PlanarControls(brake_torques_nm=(130.0,) * 4),) * 12
    environment = PlanarEnvironment(road=road)
    run = run_planar_dynamics(config, initial, controls, 0.01, environment=environment)
    record = capture_dynamics_comparison(
        config=config, environment=environment, initial_state=initial,
        controls_a=controls, controls_b=controls, output_step_s=0.01,
        run_a=run, run_b=run, equal_total_required=True,
    )
    return run, record


def _write_record(path, payload):
    payload.pop("run_id")
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    payload["run_id"] = sha256(canonical.encode("utf-8")).hexdigest()
    path.write_text(json.dumps(payload), encoding="utf-8")


@pytest.mark.parametrize("token", ["NaN", "Infinity", "-Infinity", "1e309"])
@pytest.mark.parametrize("target", ["base", "patch", "tire"])
def test_dynamics_record_rejects_nonfinite_grip_before_replay(tmp_path, monkeypatch, token, target):
    _, record = _planar_record(PlanarRoad(patches=(
        RectangularGripPatch(-2, 4, -1, -0.3, 0.6, "assumed_rough"),
    )))
    payload = record.to_dict()
    inputs = payload["inputs"]
    if target == "tire":
        holder, field = inputs["vehicle_config"], "tire_mu"
    elif target == "base":
        holder, field = inputs["environment"]["road"], "base_friction_multiplier"
    else:
        holder, field = inputs["environment"]["road"]["patches"][0], "friction_multiplier"
    holder[field] = "TEST_GRIP_VALUE"
    path = tmp_path / "dynamics.json"
    _write_record(path, payload)
    path.write_text(
        path.read_text(encoding="utf-8").replace('"TEST_GRIP_VALUE"', token), encoding="utf-8",
    )
    monkeypatch.setattr(
        "lapsim.experiments.dynamics_record.run_planar_dynamics",
        lambda *_args, **_kwargs: pytest.fail("Malformed metadata reached replay"),
    )
    with pytest.raises(ValueError, match="nonfinite|Out of range"):
        DynamicsComparisonRecord.load(path)


@pytest.mark.parametrize("target", ["base", "patch", "tire"])
def test_consistent_record_rejects_boolean_grip_before_replay(tmp_path, monkeypatch, target):
    # Use numeric 1.0 for the base and patch so substituting true would leave
    # the same force calculations. A matching hash is insufficient validation.
    _, record = _planar_record(PlanarRoad(patches=(
        RectangularGripPatch(-2, 4, -1, -0.3, 1.0, "test_patch"),
    )), config=replace(synthetic_pose_vehicle(), tire_mu=1.0))
    payload = record.to_dict()
    inputs = payload["inputs"]
    road = inputs["environment"]["road"]
    if target == "tire":
        inputs["vehicle_config"]["tire_mu"] = True
        invalid_field, changed_material = "tire_mu", None
    elif target == "base":
        road["base_friction_multiplier"] = True
        invalid_field, changed_material = "base_friction_multiplier", "reference_pavement"
    else:
        road["patches"][0]["friction_multiplier"] = True
        invalid_field, changed_material = "friction_multiplier", "test_patch"
    for run in payload["runs"].values():
        for evaluation in run["evaluations"]:
            for wheel in evaluation["wheels"]:
                if wheel["road_material_id"] == changed_material:
                    wheel["road_friction_multiplier"] = True
    path = tmp_path / "dynamics.json"
    _write_record(path, payload)
    monkeypatch.setattr(
        "lapsim.experiments.dynamics_record.run_planar_dynamics",
        lambda *_args, **_kwargs: pytest.fail("Boolean metadata reached replay"),
    )
    with pytest.raises(ValueError, match=invalid_field):
        DynamicsComparisonRecord.load(path)


def test_valid_planar_split_grip_round_trips_with_finite_contact_forces(tmp_path):
    dry_run, _ = _planar_record(PlanarRoad())
    split = PlanarRoad(patches=(
        RectangularGripPatch(-2, 4, -1, -0.3, 0.6, "assumed_rough"),
    ))
    split_run, record = _planar_record(split)
    restored = DynamicsComparisonRecord.load(record.save(tmp_path / "split.json"))
    assert restored.to_dict() == record.to_dict()
    dry_first = dry_run.evaluations[0].wheels
    split_first = split_run.evaluations[0].wheels
    for index, (dry, rough) in enumerate(zip(dry_first, split_first, strict=True)):
        factor = 1.0 if index % 2 == 0 else 0.6
        assert rough.road_friction_multiplier == factor
        assert rough.local_force_x_n == pytest.approx(factor * dry.local_force_x_n)
        assert rough.local_force_y_n == pytest.approx(factor * dry.local_force_y_n)
    for run in (dry_run, split_run):
        assert run.road_valid and run.invalid_road_queries == 0
        for sample in run.evaluations:
            assert isfinite(sample.energy_balance_residual_w)
            assert abs(sample.energy_balance_residual_w) < 1e-8
            for wheel in sample.wheels:
                assert isfinite(wheel.force_magnitude_n) and isfinite(wheel.friction_limit_n)
                assert wheel.force_magnitude_n <= wheel.friction_limit_n + 1e-9
    print("planar_first_caps_N", [wheel.friction_limit_n for wheel in dry_first],
          [wheel.friction_limit_n for wheel in split_first])
    print("planar_accepted_wheel_samples", 4 * len(dry_run.evaluations),
          4 * len(split_run.evaluations))


def test_profile_to_lap_applies_absolute_grip_once_and_keeps_forces_finite(tmp_path):
    path = tmp_path / "profile.json"
    _write_profile(path, "0.9")
    profile = ProfileStore(path).list_profiles()[0]
    track = load_course(SYNTHETIC_DEMO_COURSE_ID)
    dry = PlanarRoad()
    rough = PlanarRoad(patches=(
        RectangularGripPatch(43, 50, -1, 7, 0.75, "assumed_rough"),
    ))
    for road in (dry, rough):
        vehicle = make_prius_benchmark(profile.setup())
        apply_uniform_road_grip(vehicle, 0.8)
        for invalid in (float("nan"), float("inf"), True):
            with pytest.raises(ValueError, match="road_grip_multiplier"):
                apply_uniform_road_grip(vehicle, invalid)
            assert vehicle.tire.road_grip_multiplier == 0.8
        schedule = world_patch_grip_schedule(track, vehicle, road)
        source_factors = {0.8, 0.8 * 0.75} if road.patches else {0.8}
        assert set(schedule) == source_factors
        invalid_schedule = (float("nan"), *schedule[1:])
        with pytest.raises(ValueError, match="cell road grip"):
            run_one_lap(vehicle, track, torque_request_fraction=0.6,
                        cell_road_grip_multiplier=invalid_schedule)
        assert vehicle.tire.road_grip_multiplier == 0.8
        result = run_one_lap(vehicle, track, torque_request_fraction=0.6,
                             cell_road_grip_multiplier=schedule)
        assert result.completed, result.failure_reason
        assert result.telemetry["tire.road_grip_multiplier"] == schedule
        assert vehicle.tire.road_grip_multiplier == 0.8
        max_utilization = 0.0
        for corner in ("front_left", "front_right", "rear_left", "rear_right"):
            prefix = f"tire.{corner}."
            channels = [result.telemetry[prefix + suffix] for suffix in (
                "normal_load_n", "longitudinal_force_n", "lateral_force_n",
            )]
            for factor, load, fx, fy in zip(schedule, *channels, strict=True):
                assert all(isfinite(value) for value in (load, fx, fy))
                force = hypot(fx, fy)
                capacity = 0.9 * factor * load
                assert force <= capacity + 1e-8
                if capacity > 0:
                    max_utilization = max(max_utilization, force / capacity)
        print("lap", "rough" if road.patches else "dry", dict(Counter(schedule)),
              result.driving_time_s, max_utilization)
        if not road.patches:
            continue
        _, manifest = build_vehicle("prius_2026_le")
        settings = LapRunSettings.from_track(
            track, track_id=SYNTHETIC_DEMO_COURSE_ID, solver_step_m=0.5,
            solver_settings=path_solver_settings(vehicle), torque_request_fraction=0.6,
            road_grip_multiplier=0.8, cell_road_grip_multiplier=schedule,
            endurance_config=endurance_run_config(vehicle), profile_id=profile.profile_id,
        )
        record = capture_lap_run(
            result, manifest, settings, actual_vehicle=vehicle, user_overrides=profile.inputs,
        )
        record_path = record.save(tmp_path / "accepted-lap.json")
        assert RunRecord.load(record_path).run_id == record.run_id

        payload = record.to_dict()
        payload["settings"]["conditions"]["cell_road_grip_multiplier"][0] = "TEST_GRIP_VALUE"
        bad_record = tmp_path / "malformed-lap.json"
        _write_record(bad_record, payload)
        encoded = bad_record.read_text(encoding="utf-8")
        for token in ("NaN", "Infinity", "1e309"):
            bad_record.write_text(encoded.replace('"TEST_GRIP_VALUE"', token), encoding="utf-8")
            with pytest.raises(ValueError, match="Nonfinite|Out of range"):
                RunRecord.load(bad_record)
