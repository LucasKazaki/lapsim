"""Saved lap commands can be checked against the distance-domain model."""

from __future__ import annotations

from dataclasses import asdict, replace
from hashlib import sha256
import json
from math import pi
from pathlib import Path

import pytest

from lapsim.courses.spatial_track import SpatialTrack
from lapsim.courses.track import Curve, Track
from lapsim.dynamics.conditions import PlanarRoad, RectangularGripPatch
from lapsim.experiments import (
    LapRunSettings, RunRecord, capture_lap_run, replay_lap_record,
)
from lapsim.profiles import build_vehicle
from lapsim.solvers.path_constraints import PathConstraintSolver
from lapsim.optimization.road_grip_schedule import (
    ROAD_GRIP_SCHEDULE_MAPPING_VERSION, world_patch_grip_schedule,
)
from lapsim.ui.simulation import (
    apply_uniform_road_grip, endurance_run_config, path_solver_settings, run_one_lap,
    run_speed_periodic_lap,
)


@pytest.fixture(scope="module")
def saved_laps(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    directory = tmp_path_factory.mktemp("lap_replay")
    track = SpatialTrack.from_track(
        Track.from_segments([Curve(25.0, 2.0 * pi)]),
        maximum_cell_length_m=5.0,
    )
    paths: dict[str, Path] = {}
    for profile_id in ("prius_2026_le", "repository_baseline"):
        vehicle, manifest = build_vehicle(profile_id)
        if profile_id == "prius_2026_le":
            periodic = run_speed_periodic_lap(
                vehicle, track, torque_request_fraction=0.8,
            )
            assert periodic.converged
            result = periodic.run
            config = replace(
                endurance_run_config(vehicle),
                starting_speed_mps=result.starting_speed_mps,
            )
            planning = {
                "mode": "experimental_racing_line",
                "lap_start_policy": "speed_only_periodic_fixed_initial_vehicle_state",
                "speed_seam_tolerance_mps": 0.005,
            }
        else:
            result = run_one_lap(vehicle, track, torque_request_fraction=0.8)
            config = endurance_run_config(vehicle)
            planning = None
        assert result.completed
        settings = LapRunSettings.from_track(
            track, track_id="short_closed_circle", solver_step_m=5.0,
            solver_settings=path_solver_settings(vehicle),
            torque_request_fraction=0.8,
            endurance_config=config,
            profile_id=profile_id, profile_label=profile_id,
            path_planning=planning,
        )
        record = capture_lap_run(result, manifest, settings, actual_vehicle=vehicle)
        paths[profile_id] = record.save(directory / f"{profile_id}.json")
    return paths


def _mutated_record(source: Path, target: Path, mutate) -> Path:
    payload = RunRecord.load(source).to_dict()
    mutate(payload)
    payload.pop("run_id")
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    payload["run_id"] = sha256(canonical.encode("utf-8")).hexdigest()
    target.write_text(json.dumps(payload, allow_nan=False), encoding="utf-8")
    return target


def test_periodic_prius_record_replays_saved_cell_commands(saved_laps: dict[str, Path]) -> None:
    path = saved_laps["prius_2026_le"]
    record = RunRecord.load(path).to_dict()
    assert record["settings"]["endurance_config"]["starting_speed_mps"] == pytest.approx(
        record["result"]["starting_speed_mps"]
    )
    report = replay_lap_record(path)
    assert report.model_agreement
    assert report.replay_completed
    assert report.recorded_sample_count == report.replayed_sample_count
    assert report.recorded_sample_count == record["settings"]["track"]["cell_count"]
    assert all(metric.passed for metric in report.metrics)
    assert max(metric.maximum_absolute_error for metric in report.metrics) < 1e-9
    assert report.to_dict()["run_id"] == record["run_id"]


def test_plain_centerline_record_replays_without_explicit_start_speed(saved_laps: dict[str, Path]) -> None:
    path = saved_laps["repository_baseline"]
    record = RunRecord.load(path).to_dict()
    assert record["settings"]["endurance_config"]["starting_speed_mps"] is None
    report = replay_lap_record(path)
    assert report.model_agreement
    assert report.replayed_sample_count == report.recorded_sample_count


def test_assumed_grip_record_replays_with_same_profile_and_condition(tmp_path: Path) -> None:
    track = SpatialTrack.from_track(
        Track.from_segments([Curve(25.0, 2.0 * pi)]),
        maximum_cell_length_m=5.0,
    )
    vehicle, manifest = build_vehicle("repository_baseline")
    apply_uniform_road_grip(vehicle, 0.7)
    run = run_one_lap(vehicle, track, torque_request_fraction=0.8)
    assert run.completed, run.failure_reason
    settings = LapRunSettings.from_track(
        track, track_id="grip_sensitivity_circle", solver_step_m=5.0,
        solver_settings=path_solver_settings(vehicle),
        torque_request_fraction=0.8,
        endurance_config=endurance_run_config(vehicle),
        road_grip_multiplier=0.7,
        profile_id="repository_baseline",
    )
    path = capture_lap_run(
        run, manifest, settings, actual_vehicle=vehicle,
    ).save(tmp_path / "grip.json")
    payload = RunRecord.load(path).to_dict()
    assert payload["settings"]["conditions"]["road_grip_multiplier"] == 0.7
    assert payload["configuration"]["base_profile_manifest"]["model_config"]["fields"]["tire"]["fields"]["road_grip_multiplier"] == 1.0
    assert replay_lap_record(path).model_agreement


def test_world_patch_record_checks_geometry_and_grip_after_rehash(
    tmp_path: Path,
) -> None:
    track = SpatialTrack.from_track(
        Track.from_segments([Curve(25.0, 2.0 * pi)]),
        maximum_cell_length_m=5.0,
    )
    vehicle, manifest = build_vehicle("repository_baseline")
    road = PlanarRoad(patches=(RectangularGripPatch(
        -100.0, 100.0, -100.0, 100.0, 0.7,
    ),))
    schedule = world_patch_grip_schedule(track, vehicle, road)
    assert set(schedule) == {0.7}
    run = run_one_lap(
        vehicle, track, torque_request_fraction=0.8,
        cell_road_grip_multiplier=schedule,
    )
    assert run.completed, run.failure_reason
    settings = LapRunSettings.from_track(
        track, track_id="assumed_patch_circle", solver_step_m=5.0,
        solver_settings=path_solver_settings(vehicle),
        torque_request_fraction=0.8,
        endurance_config=endurance_run_config(vehicle),
        cell_road_grip_multiplier=schedule,
        path_planning={"road_condition": {
            "mode": "assumed_world_fixed_low_grip_rectangle",
            "mapping_version": ROAD_GRIP_SCHEDULE_MAPPING_VERSION,
            "base_material_id": road.base_material_id,
            "base_friction_multiplier": road.base_friction_multiplier,
            "patches": [asdict(patch) for patch in road.patches],
            "policy": "minimum_nominal_wheel_contact_grip_for_whole_cell",
            "contact_resolution_m": 0.01,
            "measured": False,
        }},
    )
    path = capture_lap_run(
        run, manifest, settings, actual_vehicle=vehicle,
    ).save(tmp_path / "world_patch.json")
    assert replay_lap_record(path).model_agreement

    changed_rectangle = _mutated_record(
        path, tmp_path / "changed_rectangle.json",
        lambda payload: payload["settings"]["path_planning"]["road_condition"]
        ["patches"][0].update(friction_multiplier=0.8),
    )
    with pytest.raises(ValueError, match="does not reproduce cell grip schedule"):
        replay_lap_record(changed_rectangle)

    overlapping_rectangle = _mutated_record(
        path, tmp_path / "overlapping_rectangle.json",
        lambda payload: payload["settings"]["path_planning"]["road_condition"]
        ["patches"].append(dict(
            payload["settings"]["path_planning"]["road_condition"]["patches"][0],
            friction_multiplier=0.3,
        )),
    )
    with pytest.raises(ValueError, match="overlapping patches"):
        replay_lap_record(overlapping_rectangle)

    claimed_uniform = _mutated_record(
        path, tmp_path / "claimed_uniform.json",
        lambda payload: (
            payload["settings"].update(conditions={
                "road_grip_multiplier": 1.0,
                "source": "assumed_uniform_surface_sensitivity",
            }),
            payload["settings"]["path_planning"].update(
                road_condition={"mode": "assumed_uniform_surface"},
            ),
        ),
    )
    with pytest.raises(ValueError, match="saved tire grip telemetry disagrees"):
        replay_lap_record(claimed_uniform)


@pytest.mark.parametrize("periodic", [False, True])
def test_cell_grip_record_replays_exact_saved_schedule(
    tmp_path: Path, periodic: bool,
) -> None:
    track = SpatialTrack.from_track(
        Track.from_segments([Curve(25.0, 2.0 * pi)]),
        maximum_cell_length_m=5.0,
    )
    schedule = tuple(0.7 if 8 <= i < 12 else 1.0 for i in range(track.cell_count))
    vehicle, manifest = build_vehicle("repository_baseline")
    if periodic:
        periodic_result = run_speed_periodic_lap(
            vehicle, track, torque_request_fraction=0.8,
            cell_road_grip_multiplier=schedule,
        )
        assert periodic_result.converged, periodic_result.failure_reason
        run = periodic_result.run
        actual_vehicle = periodic_result.vehicle
        config = replace(
            endurance_run_config(actual_vehicle),
            starting_speed_mps=run.starting_speed_mps,
        )
        planning = {
            "mode": "experimental_racing_line",
            "lap_start_policy": "speed_only_periodic_fixed_initial_vehicle_state",
        }
    else:
        run = run_one_lap(
            vehicle, track, torque_request_fraction=0.8,
            cell_road_grip_multiplier=schedule,
        )
        actual_vehicle = vehicle
        config = endurance_run_config(vehicle)
        planning = None
    assert run.completed, run.failure_reason
    assert run.telemetry is not None
    assert run.telemetry["tire.road_grip_multiplier"] == schedule
    assert actual_vehicle.tire.road_grip_multiplier == 1.0
    settings = LapRunSettings.from_track(
        track, track_id="cell_grip_circle", solver_step_m=5.0,
        solver_settings=path_solver_settings(actual_vehicle),
        torque_request_fraction=0.8, endurance_config=config,
        cell_road_grip_multiplier=schedule,
        path_planning=planning,
    )
    path = capture_lap_run(
        run, manifest, settings, actual_vehicle=actual_vehicle,
    ).save(tmp_path / "cell_grip.json")
    payload = RunRecord.load(path).to_dict()
    assert payload["schema_version"] == 2
    assert payload["settings"]["conditions"] == {
        "road_grip_multiplier": 1.0,
        "source": "assumed_cellwise_surface_sensitivity",
        "cell_road_grip_multiplier": list(schedule),
    }
    report = replay_lap_record(path)
    assert report.model_agreement, report.mismatch_reasons
    assert report.replay_completed
    assert any(
        metric.name == "tire.road_grip_multiplier"
        and metric.passed and metric.maximum_absolute_error == 0.0
        for metric in report.metrics
    )


def test_cell_grip_capture_rejects_settings_that_differ_from_run() -> None:
    track = SpatialTrack.from_track(
        Track.from_segments([Curve(25.0, 2.0 * pi)]),
        maximum_cell_length_m=5.0,
    )
    vehicle, manifest = build_vehicle("repository_baseline")
    run = run_one_lap(vehicle, track, torque_request_fraction=0.8)
    assert run.completed
    schedule = tuple(0.7 if i == 8 else 1.0 for i in range(track.cell_count))
    settings = LapRunSettings.from_track(
        track, track_id="cell_grip_circle", solver_step_m=5.0,
        solver_settings=path_solver_settings(vehicle),
        torque_request_fraction=0.8,
        endurance_config=endurance_run_config(vehicle),
        cell_road_grip_multiplier=schedule,
    )
    with pytest.raises(ValueError, match="saved tire grip telemetry disagrees"):
        capture_lap_run(run, manifest, settings, actual_vehicle=vehicle)


@pytest.mark.parametrize("mutation", [
    lambda conditions: conditions["cell_road_grip_multiplier"].pop(),
    lambda conditions: conditions["cell_road_grip_multiplier"].__setitem__(0, False),
    lambda conditions: conditions["cell_road_grip_multiplier"].__setitem__(0, 0.0),
    lambda conditions: conditions.__setitem__("source", "unknown"),
    lambda conditions: conditions.__setitem__("cell_road_grip_multiplier", None),
])
def test_rehashed_malformed_cell_grip_is_rejected_on_load(
    saved_laps: dict[str, Path], tmp_path: Path, mutation,
) -> None:
    def alter(payload: dict) -> None:
        count = payload["settings"]["track"]["cell_count"]
        conditions = payload["settings"]["conditions"]
        conditions["source"] = "assumed_cellwise_surface_sensitivity"
        conditions["cell_road_grip_multiplier"] = [1.0] * count
        mutation(conditions)

    path = _mutated_record(
        saved_laps["repository_baseline"], tmp_path / "bad_cell_grip.json", alter,
    )
    with pytest.raises(ValueError, match="cell road grip|saved run conditions"):
        RunRecord.load(path)


def test_rehashed_valid_cell_grip_conflicting_with_trace_is_rejected_before_replay(
    saved_laps: dict[str, Path], tmp_path: Path,
) -> None:
    def add_schedule(payload: dict) -> None:
        count = payload["settings"]["track"]["cell_count"]
        conditions = payload["settings"]["conditions"]
        conditions["source"] = "assumed_cellwise_surface_sensitivity"
        conditions["cell_road_grip_multiplier"] = [1.0] * count
        conditions["cell_road_grip_multiplier"][8] = 0.7

    path = _mutated_record(
        saved_laps["repository_baseline"], tmp_path / "false_cell_grip.json", add_schedule,
    )
    assert RunRecord.load(path).to_dict()["settings"]["conditions"][
        "cell_road_grip_multiplier"
    ][8] == 0.7
    with pytest.raises(ValueError, match="saved tire grip telemetry disagrees"):
        replay_lap_record(path)


def test_old_v2_tire_snapshot_replays_with_original_default_grip(
    saved_laps: dict[str, Path], tmp_path: Path,
) -> None:
    def remove_new_field(payload: dict) -> None:
        configuration = payload["configuration"]
        configuration["effective_vehicle_config"]["fields"]["tire"]["fields"].pop(
            "road_grip_multiplier"
        )
        configuration["base_profile_manifest"]["model_config"]["fields"]["tire"]["fields"].pop(
            "road_grip_multiplier"
        )
        payload["settings"].pop("conditions")
        snapshot = configuration["effective_vehicle_config"]
        configuration["effective_vehicle_config_sha256"] = sha256(
            json.dumps(snapshot, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        ).hexdigest()

    path = _mutated_record(
        saved_laps["prius_2026_le"], tmp_path / "prior_v2.json", remove_new_field,
    )
    assert replay_lap_record(path).model_agreement


def test_replay_rejects_condition_snapshot_mismatch(
    saved_laps: dict[str, Path], tmp_path: Path,
) -> None:
    path = _mutated_record(
        saved_laps["prius_2026_le"], tmp_path / "mismatch.json",
        lambda payload: payload["settings"]["conditions"].__setitem__(
            "road_grip_multiplier", 0.7,
        ),
    )
    with pytest.raises(ValueError, match="road-grip setting disagrees"):
        replay_lap_record(path)


def test_replay_rejects_explicit_null_conditions_in_new_record(
    saved_laps: dict[str, Path], tmp_path: Path,
) -> None:
    path = _mutated_record(
        saved_laps["prius_2026_le"], tmp_path / "null_conditions.json",
        lambda payload: payload["settings"].__setitem__("conditions", None),
    )
    with pytest.raises(ValueError, match="saved run conditions are invalid"):
        replay_lap_record(path)


@pytest.mark.parametrize("field", [
    "controls.steering_angle_rad", "controls.front_brake_pressure_psi",
    "controls.rear_brake_pressure_psi",
    "controls.motor_torque_request_nm",
    "controls.front_regenerative_brake_force_request_n",
    "controls.rear_regenerative_brake_force_request_n",
])
def test_missing_recorded_command_is_rejected(
    saved_laps: dict[str, Path], tmp_path: Path, field: str,
) -> None:
    path = _mutated_record(
        saved_laps["prius_2026_le"], tmp_path / "missing.json",
        lambda payload: payload["telemetry"]["channels"].pop(field),
    )
    with pytest.raises(ValueError, match="complete controls"):
        replay_lap_record(path)


def test_misaligned_cell_distance_is_rejected(saved_laps: dict[str, Path], tmp_path: Path) -> None:
    path = _mutated_record(
        saved_laps["prius_2026_le"], tmp_path / "misaligned.json",
        lambda payload: payload["telemetry"]["sample_distance_m"].__setitem__(1, 99.0),
    )
    with pytest.raises(ValueError, match="do not align with cells"):
        replay_lap_record(path)


def test_unknown_snapshot_class_is_rejected(saved_laps: dict[str, Path], tmp_path: Path) -> None:
    def mutate(payload: dict) -> None:
        snapshot = payload["configuration"]["effective_vehicle_config"]
        snapshot["fields"]["aero"]["class"] = "ExternalAero"
        canonical = json.dumps(snapshot, sort_keys=True, separators=(",", ":"), allow_nan=False)
        payload["configuration"]["effective_vehicle_config_sha256"] = sha256(
            canonical.encode("utf-8")
        ).hexdigest()

    path = _mutated_record(saved_laps["prius_2026_le"], tmp_path / "unknown.json", mutate)
    with pytest.raises(ValueError, match="unsupported model class"):
        replay_lap_record(path)


def test_failed_and_v1_records_are_not_command_replayable(
    saved_laps: dict[str, Path], tmp_path: Path,
) -> None:
    def make_failed(payload: dict) -> None:
        payload["result"]["status"] = "failed"
        payload["result"]["completed_laps"] = 0

    failed = _mutated_record(saved_laps["prius_2026_le"], tmp_path / "failed.json", make_failed)
    with pytest.raises(ValueError, match="only completed"):
        replay_lap_record(failed)

    def make_v1(payload: dict) -> None:
        payload["schema_version"] = 1
        payload["settings"]["track"].pop("geometry")

    legacy = _mutated_record(saved_laps["prius_2026_le"], tmp_path / "legacy.json", make_v1)
    with pytest.raises(ValueError, match="only v2"):
        replay_lap_record(legacy)


_ACCEPTED_FIELDS = (
    "accepted_time_s", "accepted_distance_m", "accepted_speed_mps",
    "accepted_state_of_charge",
)


def _file_snapshot(path: Path) -> tuple[bytes, int]:
    return path.read_bytes(), path.stat().st_mtime_ns


def _reject_before_model(saved_laps, tmp_path, monkeypatch, mutate, message):
    from lapsim.experiments import lap_replay

    source = saved_laps["repository_baseline"]
    original = _file_snapshot(source)
    path = _mutated_record(source, tmp_path / "endpoint.json", mutate)
    before = _file_snapshot(path)
    # The archival hash and grid are valid. Replay must reject the contents.
    assert RunRecord.load(path).run_id != RunRecord.load(source).run_id

    def forbidden(*args, **kwargs):
        pytest.fail("inconsistent saved endpoint reached model work")

    monkeypatch.setattr(lap_replay, "PathConstraintSolver", forbidden)
    monkeypatch.setattr(lap_replay, "EnduranceSimulator", forbidden)
    # Even deliberately loose replay tolerances cannot change capture bounds.
    loose = lap_replay.LapReplayTolerances(
        time_s=2.0, distance_m=2.0, speed_mps=2.0, state_of_charge=1.0,
    )
    with pytest.raises(ValueError, match=message):
        replay_lap_record(path, tolerances=loose)
    assert _file_snapshot(path) == before
    assert _file_snapshot(source) == original


@pytest.mark.parametrize(("field", "fallback"), [
    ("profile_id", "profile_id"), ("profile_label", "profile_name"),
])
@pytest.mark.parametrize("change", [
    "selected", "settings", "missing-selected", "missing-setting",
    "blank", "non-string", "wrong-fallback", "missing-fallback",
])
def test_replay_rejects_conflicting_profile_before_vehicle(
    saved_laps, tmp_path, monkeypatch, field, fallback, change,
):
    from lapsim.experiments import lap_replay

    def mutate(payload):
        config, settings = payload["configuration"], payload["settings"]
        selected = f"selected_{field}"
        if change == "selected":
            config[selected] = "another profile"
        elif change == "settings":
            settings[field] = "another profile"
        elif change == "missing-selected":
            del config[selected]
        elif change == "missing-setting":
            del settings[field]
        elif change in ("blank", "non-string"):
            settings[field] = config[selected] = "  " if change == "blank" else 7
        else:
            settings[field] = None
            if change == "missing-fallback":
                del config["base_profile_manifest"][fallback]
            else:
                config[selected] = "another profile"

    def forbidden(*args, **kwargs):
        pytest.fail("inconsistent saved profile reached vehicle restoration")

    monkeypatch.setattr(lap_replay, "_restore_config", forbidden)
    _reject_before_model(saved_laps, tmp_path, monkeypatch, mutate, field)


@pytest.mark.parametrize("profile_id", [None, "user:copy"])
@pytest.mark.parametrize("profile_label", [None, "Saved: edited Prius"])
def test_replay_resolves_profile_fields_independently(tmp_path, profile_id, profile_label):
    vehicle, manifest = build_vehicle("prius_2026_le")
    vehicle.mass_kg += 10.0
    track = SpatialTrack.from_track(
        Track.from_segments([Curve(25.0, 2.0 * pi)]), maximum_cell_length_m=5.0,
    )
    result = run_one_lap(vehicle, track, torque_request_fraction=0.8)
    settings = LapRunSettings.from_track(
        track, track_id="short_closed_circle", solver_step_m=5.0,
        solver_settings=path_solver_settings(vehicle), torque_request_fraction=0.8,
        endurance_config=endurance_run_config(vehicle),
        profile_id=profile_id, profile_label=profile_label,
    )
    path = capture_lap_run(
        result, manifest, settings, actual_vehicle=vehicle,
        user_overrides={"mass_kg": vehicle.mass_kg},
    ).save(tmp_path / "selected.json")
    before = _file_snapshot(path)
    config = RunRecord.load(path).to_dict()["configuration"]
    assert config["base_profile_manifest"]["profile_id"] == "prius_2026_le"
    assert config["selected_profile_id"] == (profile_id or manifest.profile_id)
    assert config["selected_profile_label"] == (profile_label or manifest.profile_name)
    report = replay_lap_record(path)
    assert report.replay_completed and report.model_agreement
    assert _file_snapshot(path) == before


@pytest.mark.parametrize(("changes", "message"), [
    ({"termination_reason": "vehicle stalled"}, "saved termination_reason must be 'completed'"),
    ({"termination_reason": None}, "saved termination_reason must be 'completed'"),
    ({
        "failed_lap_index": 0, "failed_cell_index": 1, "failed_cell_update_completed": True,
    }, "completed lap cannot contain failed_lap_index"),
    ({"failed_lap_index": 0}, "completed lap cannot contain failed_lap_index"),
    ({"failed_cell_index": 0}, "completed lap cannot contain failed_cell_index"),
    ({"failed_cell_update_completed": False},
     "completed lap cannot contain failed_cell_update_completed"),
    ({"failed_cell_index": None}, "completed lap cannot contain failed_cell_index"),
    ({"completed_laps": True}, "saved completed_laps must be the integer 1"),
    ({"completed_laps": 1.0}, "saved completed_laps must be the integer 1"),
    ({"completed_laps": 2}, "saved completed_laps must be the integer 1"),
    ({
        "status": "failed", "termination_reason": "vehicle stalled",
        "completed_laps": 0, "lap_times_s": [],
        "failed_lap_index": 0, "failed_cell_index": 1, "failed_cell_update_completed": True,
    }, "only completed one-lap records"),
], ids=(
    "reason-only", "null-reason", "full-location", "lap-zero", "cell-zero",
    "update-false", "cell-null", "bool-count", "float-count", "two-laps",
    "failed-with-location",
))
def test_rehashed_lap_completion_evidence(
    saved_laps, tmp_path, monkeypatch, changes, message,
):
    def mutate(payload):
        result = payload["result"]
        assert result["status"] == result["termination_reason"] == "completed"
        assert type(result["completed_laps"]) is int and result["completed_laps"] == 1
        assert all(name in result for name in _ACCEPTED_FIELDS)
        result.update(changes)

    _reject_before_model(saved_laps, tmp_path, monkeypatch, mutate, message)


@pytest.mark.parametrize("legacy", (False, True), ids=("current", "legacy"))
def test_rehashed_missing_termination_reason(saved_laps, tmp_path, monkeypatch, legacy):
    def mutate(payload):
        result = payload["result"]
        del result["termination_reason"]
        if legacy:
            for name in _ACCEPTED_FIELDS:
                del result[name]

    _reject_before_model(
        saved_laps, tmp_path, monkeypatch, mutate,
        "saved termination_reason must be 'completed'",
    )


@pytest.mark.parametrize(("field", "delta", "reason"), [
    ("accepted_time_s", -1e-4, "does not match driving_time_s"),
    ("accepted_time_s", 5e-9, "cannot exceed driving_time_s"),
    ("accepted_distance_m", 1.0, "does not match sample_distance_m"),
    ("accepted_distance_m", 2e-8, "does not match sample_distance_m"),
    ("accepted_speed_mps", 1e-4, "does not match ending_speed_mps"),
    ("accepted_state_of_charge", 1e-6, "does not match final_state_of_charge"),
], ids=("time", "time-ahead", "one-metre", "absolute-distance", "speed", "soc"))
def test_rehashed_accepted_value_mismatch(
    saved_laps, tmp_path, monkeypatch, field, delta, reason,
):
    def mutate(payload):
        result = payload["result"]
        down = field == "accepted_state_of_charge" and result[field] > 0.5
        result[field] += -delta if down else delta

    _reject_before_model(
        saved_laps, tmp_path, monkeypatch, mutate, f"saved {field} {reason}",
    )


@pytest.mark.parametrize("field", _ACCEPTED_FIELDS)
def test_rehashed_partial_accepted_group(saved_laps, tmp_path, monkeypatch, field):
    _reject_before_model(
        saved_laps, tmp_path, monkeypatch,
        lambda payload: payload["result"].pop(field), f"missing {field}",
    )


@pytest.mark.parametrize(("field", "value"), [
    ("accepted_time_s", False),
    ("accepted_distance_m", "157"),
    ("accepted_speed_mps", None),
    ("accepted_speed_mps", -1.0),
    ("accepted_state_of_charge", -0.1),
    ("accepted_state_of_charge", 1.01),
    ("accepted_distance_m", 10**400),
], ids=("bool", "text", "null", "negative", "low-soc", "high-soc", "huge-int"))
def test_rehashed_malformed_accepted_value(
    saved_laps, tmp_path, monkeypatch, field, value,
):
    _reject_before_model(
        saved_laps, tmp_path, monkeypatch,
        lambda payload: payload["result"].__setitem__(field, value), f"saved {field}",
    )


@pytest.mark.parametrize(("case", "message"), [
    ("all-null", "accepted_time_s must be a finite number"),
    ("time-axis", "accepted_time_s does not match sample_time_s"),
    ("speed-trace", "accepted_speed_mps does not match vehicle[.]speed_mps"),
    ("no-speed", "complete vehicle[.]speed_mps channel"),
    ("soc-trace", "accepted_state_of_charge does not match battery[.]state_of_charge"),
    ("short-soc", "accepted_state_of_charge needs aligned"),
    ("bad-soc", "accepted_state_of_charge needs aligned"),
    ("bool-soc", "accepted_state_of_charge source .* must be a finite number"),
    ("failed", "only completed one-lap records"),
], ids=(
    "all-null", "time-axis", "speed-trace", "no-speed", "soc-trace",
    "short-soc", "bad-soc", "bool-soc", "failed",
))
def test_rehashed_endpoint_evidence(saved_laps, tmp_path, monkeypatch, case, message):
    def mutate(payload):
        result = payload["result"]
        trace = payload["telemetry"]
        channels = trace["channels"]
        if case == "all-null":
            result.update(dict.fromkeys(_ACCEPTED_FIELDS))
        elif case == "time-axis":
            trace["sample_time_s"][-1] += 1e-4
            channels["vehicle.time_s"]["values"][-1] = trace["sample_time_s"][-1]
        elif case == "speed-trace":
            channels["vehicle.speed_mps"]["values"][-1] += 1e-4
        elif case == "no-speed":
            del channels["vehicle.speed_mps"]
        elif case == "bad-soc":
            channels["battery.state_of_charge"] = None
        elif case == "failed":
            result.update(
                status="failed", termination_reason="post-update refusal",
                completed_laps=0, lap_times_s=[],
            )
            result["driving_time_s"] += 0.1  # Attempt advanced beyond accepted prefix.
        else:
            channel = channels["battery.state_of_charge"]
            values = channel["values"]
            if case == "short-soc":
                values.pop()
            elif case == "bool-soc":
                values[-1] = True
            else:
                # An earlier gap must not hide a known last observation.
                values[0] = None
                channel["validity"] = "missing_samples"
                channel["valid_sample_count"] -= 1
                values[-1] = 0.0 if values[-1] > 0.5 else 1.0

    _reject_before_model(saved_laps, tmp_path, monkeypatch, mutate, message)


@pytest.mark.parametrize("case", ("current", "legacy", "no-soc", "null-soc", "near"))
def test_compatible_accepted_endpoint_replays(saved_laps, tmp_path, case):
    def mutate(payload):
        result = payload["result"]
        assert all(name in result for name in _ACCEPTED_FIELDS)
        channels = payload["telemetry"]["channels"]
        if case == "legacy":
            for name in _ACCEPTED_FIELDS:
                del result[name]
        elif case == "no-soc":
            del channels["battery.state_of_charge"]
        elif case == "null-soc":
            channel = channels["battery.state_of_charge"]
            channel["values"][-1] = None
            channel["validity"] = "missing_samples"
            channel["valid_sample_count"] -= 1
        elif case == "near":
            result["accepted_time_s"] += 5e-10
            result["accepted_distance_m"] += 5e-9
            result["accepted_speed_mps"] += 5e-9
            soc = result["accepted_state_of_charge"]
            result["accepted_state_of_charge"] += -5e-9 if soc > 0.5 else 5e-9

    source = saved_laps["repository_baseline"]
    original = _file_snapshot(source)
    path = _mutated_record(source, tmp_path / "compatible.json", mutate)
    before = _file_snapshot(path)
    report = replay_lap_record(path)
    assert report.run_id == RunRecord.load(path).run_id
    assert report.model_agreement and report.replay_completed
    assert _file_snapshot(path) == before and _file_snapshot(source) == original


def test_numerical_disagreement_is_reported_separately_from_provenance(
    saved_laps: dict[str, Path], tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lapsim.experiments import lap_replay

    monkeypatch.setattr(lap_replay, "_code_identity", lambda: ("1" * 40, False))

    def mutate(payload: dict) -> None:
        # Coherent saved clocks can still disagree with the replayed model.
        result = payload["result"]
        final = result["driving_time_s"] + 0.1
        result["driving_time_s"] = result["accepted_time_s"] = final
        result["lap_times_s"][0] = final
        trace = payload["telemetry"]
        trace["sample_time_s"][-1] = final
        trace["channels"]["vehicle.time_s"]["values"][-1] = final
        payload["configuration"]["base_profile_manifest"]["code_commit"] = "0" * 40

    path = _mutated_record(saved_laps["prius_2026_le"], tmp_path / "bad_result.json", mutate)
    before = _file_snapshot(path)
    report = replay_lap_record(path)
    assert not report.model_agreement
    assert report.replay_completed
    assert any(metric.name == "driving_time_s" and not metric.passed for metric in report.metrics)
    assert any("commit differs" in warning for warning in report.provenance_warnings)
    assert any(m.name == "sample_time_s" and not m.passed for m in report.metrics)
    if hasattr(lap_replay, "_compare_traces"):
        last = report.recorded_sample_count - 1
        prefix = f"Replay sample {last} (sample_time_s):"
        assert any(reason.startswith(prefix) for reason in report.mismatch_reasons)
    assert _file_snapshot(path) == before


def test_changed_recorded_commands_fail_numerical_agreement(
    saved_laps: dict[str, Path], tmp_path: Path,
) -> None:
    def mutate(payload: dict) -> None:
        channel = payload["telemetry"]["channels"]["controls.motor_torque_request_nm"]
        channel["values"] = [0.0] * len(channel["values"])

    path = _mutated_record(
        saved_laps["prius_2026_le"], tmp_path / "changed_controls.json", mutate,
    )
    report = replay_lap_record(path)
    assert not report.model_agreement
    assert report.mismatch_reasons


def test_off_path_recorded_steering_fails_model_replay(
    saved_laps: dict[str, Path], tmp_path: Path,
) -> None:
    def mutate(payload: dict) -> None:
        payload["telemetry"]["channels"]["controls.steering_angle_rad"]["values"][0] = 0.0

    path = _mutated_record(
        saved_laps["prius_2026_le"], tmp_path / "off_path_steering.json", mutate,
    )
    report = replay_lap_record(path)
    assert not report.model_agreement
    assert not report.replay_completed
    assert report.replayed_sample_count == 0
    assert any("did not complete" in reason for reason in report.mismatch_reasons)


def test_first_cell_model_failure_returns_a_structured_mismatch(
    saved_laps: dict[str, Path], tmp_path: Path,
) -> None:
    def mutate(payload: dict) -> None:
        channels = payload["telemetry"]["channels"]
        # The Prius model drives the front axle; a rear regen command makes
        # its first model step fail before any telemetry can be accepted.
        channels["controls.motor_torque_request_nm"]["values"][0] = 0.0
        channels["controls.rear_regenerative_brake_force_request_n"]["values"][0] = 1.0

    path = _mutated_record(
        saved_laps["prius_2026_le"], tmp_path / "first_cell_failure.json", mutate,
    )
    report = replay_lap_record(path)
    assert not report.model_agreement
    assert not report.replay_completed
    assert report.replayed_sample_count == 0
    assert any("did not complete" in reason for reason in report.mismatch_reasons)


def test_speed_periodic_record_requires_its_explicit_start(
    saved_laps: dict[str, Path], tmp_path: Path,
) -> None:
    path = _mutated_record(
        saved_laps["prius_2026_le"], tmp_path / "no_start.json",
        lambda payload: payload["settings"]["endurance_config"].__setitem__(
            "starting_speed_mps", None,
        ),
    )
    with pytest.raises(ValueError, match="explicit start speed"):
        replay_lap_record(path)


@pytest.mark.parametrize(("missing_path", "message"), [
    (("result",), "saved result must be an object"),
    (("configuration",), "saved configuration must be an object"),
    (("configuration", "effective_vehicle_config"), "effective vehicle configuration"),
    (("configuration", "base_profile_manifest"), "base profile manifest"),
    (("telemetry",), "saved telemetry must be an object"),
    (("settings", "solver"), "saved solver must be an object"),
    (("settings", "solver", "path_constraint_settings"), "path constraint settings"),
    (("settings", "endurance_config"), "endurance configuration"),
    (("runtime",), "saved runtime must be an object"),
    (("result", "driving_time_s"), "missing driving_time_s"),
    (("result", "pack_energy_kwh"), "missing pack_energy_kwh"),
    (("result", "final_state_of_charge"), "missing final_state_of_charge"),
])
def test_rehashed_record_with_missing_replay_field_has_clear_error(
    saved_laps: dict[str, Path], tmp_path: Path,
    missing_path: tuple[str, ...], message: str,
) -> None:
    def mutate(payload: dict) -> None:
        parent = payload
        for part in missing_path[:-1]:
            parent = parent[part]
        parent.pop(missing_path[-1])

    path = _mutated_record(
        saved_laps["prius_2026_le"], tmp_path / "missing_replay_field.json", mutate,
    )
    with pytest.raises(ValueError, match=message):
        replay_lap_record(path)


@pytest.mark.parametrize(("field_path", "replacement", "message"), [
    (("result", "lap_times_s"), [], "exactly one lap time"),
    (("result", "driving_time_s"), "invalid", "driving_time_s must be a finite number"),
    (("settings", "path_planning"), None, "path planning settings"),
    (("settings", "endurance_config"), None, "endurance configuration"),
    (("settings", "solver", "path_constraint_settings"), None, "path constraint settings"),
])
def test_rehashed_record_with_malformed_replay_field_has_clear_error(
    saved_laps: dict[str, Path], tmp_path: Path,
    field_path: tuple[str, ...], replacement: object, message: str,
) -> None:
    def mutate(payload: dict) -> None:
        parent = payload
        for part in field_path[:-1]:
            parent = parent[part]
        parent[field_path[-1]] = replacement

    path = _mutated_record(
        saved_laps["prius_2026_le"], tmp_path / "bad_replay_field.json", mutate,
    )
    with pytest.raises(ValueError, match=message):
        replay_lap_record(path)


@pytest.mark.parametrize(
    "field",
    [
        "maximum_passes",
        "maximum_entry_iterations",
        "steady_state_iterations",
    ],
)
@pytest.mark.parametrize("value", [True, 1.5], ids=["boolean", "fractional"])
def test_replay_reports_invalid_iteration_limit_before_solver_work(
    saved_laps: dict[str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    field: str,
    value: object,
) -> None:
    path = _mutated_record(
        saved_laps["repository_baseline"],
        tmp_path / "invalid_iteration_limit.json",
        lambda payload: payload["settings"]["solver"][
            "path_constraint_settings"
        ].__setitem__(
            field,
            value,
        ),
    )
    original_bytes = path.read_bytes()
    original_mtime_ns = path.stat().st_mtime_ns
    saved = RunRecord.load(path).to_dict()["settings"]["solver"][
        "path_constraint_settings"
    ][field]
    # Archival loading stays permissive; replay owns executable-setting validation.
    assert type(saved) is type(value) and saved == value

    def unexpected_solve(*args, **kwargs):
        pytest.fail("malformed iteration limit reached solver work")

    monkeypatch.setattr(PathConstraintSolver, "solve", unexpected_solve)
    with pytest.raises(
        ValueError,
        match=rf"^saved path constraint settings are invalid: {field} must be a positive integer$",
    ):
        replay_lap_record(path)
    assert path.read_bytes() == original_bytes
    assert path.stat().st_mtime_ns == original_mtime_ns


def _braking_work(action):
    """Observe the original method; replacing it must disable reuse."""
    import sys

    entry = PathConstraintSolver._maximum_entry_speed_mps.__code__
    solve = PathConstraintSolver._solve.__code__
    calls, results = [], []

    def observe(frame, event, result):
        if event == "call" and frame.f_code is entry:
            calls.append(frame.f_locals["next_speed_mps"])
        elif event == "return" and frame.f_code is solve and result is not None:
            vehicle = frame.f_locals["vehicle"]
            results.append((result, asdict(vehicle.suspension)))

    previous = sys.getprofile()
    sys.setprofile(observe)
    try:
        outcome = action()
    finally:
        sys.setprofile(previous)
    solved, = results
    return outcome, calls, solved


def test_only_fresh_replays_reuse_exact_braking_bounds(tmp_path):
    # On this loop, the first pass lowers cell 0, so its predecessor must
    # recompute. The second and third passes also have unchanged successors.
    track = SpatialTrack.from_cells(
        cell_length_m=(10.0,) * 4, curvature_per_m=(0.0, 0.1, 0.0, 0.0),
    )
    vehicle, manifest = build_vehicle("repository_baseline")
    config = path_solver_settings(vehicle)
    result, calls, reference = _braking_work(
        lambda: run_one_lap(vehicle, track, torque_request_fraction=0.8)
    )
    constraints, _ = reference
    assert result.completed and constraints.passes == 3
    assert len(calls) == 3 * track.cell_count + 1
    settings = LapRunSettings.from_track(
        track, track_id="braking_loop", solver_step_m=10.0, solver_settings=config,
        torque_request_fraction=0.8, endurance_config=endurance_run_config(vehicle),
    )
    path = capture_lap_run(result, manifest, settings, actual_vehicle=vehicle).save(
        tmp_path / "braking.json"
    )
    original = path.read_bytes(), path.stat().st_mtime_ns
    for _ in range(2):
        report, entries, solved = _braking_work(lambda: replay_lap_record(path))
        assert solved == reference  # includes all six pending suspension quantities
        assert entries == calls[:7] + calls[-1:]  # retain a fresh seam calculation
        assert report.model_agreement and report.replayed_sample_count == track.cell_count
        assert len(report.metrics) == 17 and all(m.maximum_absolute_error == 0 for m in report.metrics)
    assert (path.read_bytes(), path.stat().st_mtime_ns) == original

    # A loose pass tolerance cannot certify the stale initial seam speed.
    def limit(payload):
        payload["settings"]["solver"]["path_constraint_settings"].update(
            convergence_tolerance_mps=100.0, maximum_passes=1,
        )

    limited = _mutated_record(path, tmp_path / "limited.json", limit)
    failed = replay_lap_record(limited)
    assert not failed.replay_completed and not failed.model_agreement
    assert "did not converge" in failed.mismatch_reasons[0]


def test_replay_braking_keys_require_all_five_exact_floats():
    from lapsim.solvers.path_constraints import _braking_key

    class OtherFloat(float):
        pass

    key = _braking_key(0.0, 20.0, 0.0, 5.0, 1.0)
    assert key is not None
    assert key != _braking_key(-0.0, 20.0, 0.0, 5.0, 1.0)
    assert key != _braking_key(0.0, 20.0, -0.0, 5.0, 1.0)
    assert key != _braking_key(0.0, 20.0, 0.0, 5.0, 0.8)
    for invalid in (True, 1, OtherFloat(1.0), float("nan"), float("inf")):
        assert _braking_key(invalid, 20.0, 0.0, 5.0, 1.0) is None
        assert _braking_key(1.0, 20.0, 0.0, 5.0, invalid) is None


def test_replay_braking_requires_passive_builtins():
    from lapsim.experiments.lap_replay import _passive_braking_model
    from vehicle_model import ActiveAero, Aero, Tire, Vehicle

    class CustomAero(Aero):
        pass

    vehicle = Vehicle()
    assert _passive_braking_model(vehicle)
    assert isinstance(vehicle.tire, Tire)
    vehicle.tire.longitudinal_slip_relaxation_length_m = 0.01
    assert not _passive_braking_model(vehicle)
    assert not _passive_braking_model(Vehicle(aero=ActiveAero()))
    assert not _passive_braking_model(Vehicle(aero=CustomAero()))


def test_record_cannot_enable_braking_reuse_via_saved_settings(saved_laps, tmp_path):
    def inject(payload):
        payload["settings"]["solver"]["path_constraint_settings"]["_reuse_replay_bounds"] = True

    path = _mutated_record(saved_laps["repository_baseline"], tmp_path / "flag.json", inject)
    with pytest.raises(ValueError, match="saved path constraint settings are invalid"):
        replay_lap_record(path)
