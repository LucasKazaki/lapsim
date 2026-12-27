"""Check a saved one-lap model run against its recorded cell commands.

This is an explicit, potentially expensive engineering-model replay. It does
not verify the vehicle against measured data or implement a driving session.
"""

from __future__ import annotations

from bisect import bisect_right
from copy import deepcopy
from dataclasses import asdict, dataclass, fields
from hashlib import sha256
import json
from keyword import iskeyword
from math import isfinite
from pathlib import Path
import re
from typing import Any, Mapping

from lapsim.core.controls import Controls
from lapsim.courses.spatial_track import SpatialTrack
from lapsim.events.endurance import EnduranceRunConfig, EnduranceSimulator
from lapsim.profiles import snapshot_vehicle_config
from lapsim.profiles.adapter import _code_identity
from lapsim.solvers.path_constraints import PathConstraintSolver
from vehicle_model import (
    ActiveAero, Aero, Battery, Brakes, ChainDrive, Chassis, Drivetrain,
    FinalDrive, Inverter, Motor,
    OCVPackBattery, Pacejka52UpcR20LateralModel,
    Pacejka52UpcR20LongitudinalModel, Pacejka61LateralModel,
    RCTheveninBattery, Suspension, Tire, Vehicle,
)

from .run_record import (
    RUN_RECORD_SCHEMA_VERSION, RunRecord, _LapRefusal, _RUNTIME_DEPENDENCIES, _runtime_identity,
    _saved_cell_road_grip_multiplier, _saved_road_grip_multiplier,
    _validate_cell_grip_trace,
)


_MODEL_CLASSES = {
    cls.__name__: cls for cls in (
        Vehicle, Tire, Drivetrain, Motor, Inverter, ChainDrive, Battery, Aero,
        ActiveAero, OCVPackBattery, RCTheveninBattery, Brakes, Chassis,
        Suspension, Pacejka61LateralModel, Pacejka52UpcR20LateralModel,
        Pacejka52UpcR20LongitudinalModel,
    )
}
# FinalDrive is the legacy public alias of ChainDrive. Fresh snapshots identify
# it as ChainDrive; keeping the alias explicit makes unsupported names obvious.
_MODEL_CLASSES["FinalDrive"] = FinalDrive
_CONTROL_FIELDS = tuple(field.name for field in fields(Controls))


def _digest(value: Any) -> str:
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return sha256(canonical.encode("utf-8")).hexdigest()


def _finite_number(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value):
        raise ValueError(f"{label} must be a finite number")
    return float(value)


def _required_object(parent: Mapping[str, Any], key: str, label: str) -> dict[str, Any]:
    value = parent.get(key)
    if not isinstance(value, dict):
        raise ValueError(f"saved {label} must be an object")
    return value


def _verify_saved_world_road_schedule(
    planning: Mapping[str, Any], track: SpatialTrack, vehicle: Vehicle,
    cell_grip: tuple[float, ...] | None,
) -> None:
    """Check a desktop patch's claimed world geometry against its saved grid."""

    condition = planning.get("road_condition")
    if condition is None:
        return  # Old records and non-desktop scheduled API runs.
    if not isinstance(condition, dict):
        raise ValueError("saved AI road condition must be an object")
    mode = condition.get("mode")
    if mode == "assumed_uniform_surface":
        if set(condition) != {"mode"} or cell_grip is not None:
            raise ValueError("saved uniform AI road condition conflicts with grip schedule")
        return
    if mode != "assumed_world_fixed_low_grip_rectangle":
        raise ValueError("saved AI road condition mode is unsupported")
    if cell_grip is None:
        raise ValueError("saved world patch has no cell grip schedule")
    from lapsim.dynamics.conditions import PlanarRoad, RectangularGripPatch
    from lapsim.optimization.road_grip_schedule import (
        ROAD_GRIP_SCHEDULE_MAPPING_VERSION, world_patch_grip_schedule,
    )

    required = {
        "mode", "mapping_version", "base_material_id",
        "base_friction_multiplier", "patches", "policy",
        "contact_resolution_m", "measured",
    }
    if set(condition) != required:
        raise ValueError("saved world patch definition is incomplete or unsupported")
    if (
        condition["mapping_version"] != ROAD_GRIP_SCHEDULE_MAPPING_VERSION
        or condition["policy"] != "minimum_nominal_wheel_contact_grip_for_whole_cell"
        or condition["contact_resolution_m"] != 0.01
        or condition["measured"] is not False
    ):
        raise ValueError("saved world patch mapping contract is unsupported")
    base_factor = _finite_number(
        condition["base_friction_multiplier"], "saved world road base grip",
    )
    raw_patches = condition["patches"]
    if not isinstance(raw_patches, list) or not 1 <= len(raw_patches) <= 128:
        raise ValueError("saved world road needs 1–128 rectangular patches")
    patch_fields = {
        "x_min_m", "x_max_m", "y_min_m", "y_max_m",
        "friction_multiplier", "material_id",
    }
    patches = []
    for raw in raw_patches:
        if not isinstance(raw, dict) or set(raw) != patch_fields:
            raise ValueError("saved world road patch fields are unsupported")
        values = {name: _finite_number(raw[name], name) for name in (
            "x_min_m", "x_max_m", "y_min_m", "y_max_m",
            "friction_multiplier",
        )}
        patches.append(RectangularGripPatch(
            **values, material_id=raw["material_id"],
        ))
    try:
        road = PlanarRoad(
            base_material_id=condition["base_material_id"],
            base_friction_multiplier=base_factor,
            patches=tuple(patches),
        )
        expected = world_patch_grip_schedule(track, vehicle, road)
    except (TypeError, ValueError) as error:
        raise ValueError(f"saved world patch cannot be mapped: {error}") from error
    if expected != cell_grip:
        raise ValueError("saved world patch does not reproduce cell grip schedule")


def _restore_config(value: Any, *, component_factory: Any = None) -> Any:
    """Decode only known model dataclasses; never import a class from JSON."""

    if isinstance(value, list):
        return [_restore_config(item) for item in value]
    if isinstance(value, dict):
        if "class" in value or "fields" in value:
            if set(value) != {"class", "fields"} or not isinstance(value["fields"], dict):
                raise ValueError("malformed model constructor snapshot")
            name = value["class"]
            if not isinstance(name, str) or name not in _MODEL_CLASSES:
                # Only a declared model slot supports this diagnosis. A
                # constructor tag in a scalar field is invalid data instead.
                if (
                    component_factory in _MODEL_CLASSES.values()
                    and isinstance(name, str) and 0 < len(name) <= 128
                    and name.isascii() and name.isidentifier() and not iskeyword(name)
                    and value["fields"]
                    and all(key.isidentifier() and not iskeyword(key) for key in value["fields"])
                ):
                    raise _LapRefusal("model", f"unsupported model class in snapshot: {name!r}")
                raise ValueError(f"unsupported model class in snapshot: {name!r}")
            cls = _MODEL_CLASSES[name]
            factories = {
                field.name: field.default_factory for field in fields(cls)
                if field.init and not (cls is Drivetrain and field.name == "tire")
            }
            expected = factories.keys()
            # A v2 run saved before uniform road-grip scenarios has the same
            # tire constructor snapshot except for this new defaulted field.
            legacy_tire = (
                cls is Tire
                and set(value["fields"]) == expected - {"road_grip_multiplier"}
            )
            if set(value["fields"]) != expected and not legacy_tire:
                raise ValueError(f"constructor fields do not match {name}")
            try:
                return cls(**{
                    key: _restore_config(item, component_factory=factories[key])
                    for key, item in value["fields"].items()
                })
            except _LapRefusal:
                # A nested component can be unsupported even when the vehicle is known.
                raise
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError(f"could not restore model class {name}: {exc}") from exc
        return {key: _restore_config(item) for key, item in value.items()}
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float) and isfinite(value):
        return value
    raise ValueError("model constructor snapshot contains an unsupported value")


def _normalized_vehicle_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Add only the new 1.0 tire default for an intact older v2 snapshot."""

    normalized = deepcopy(snapshot)
    tire = normalized.get("fields", {}).get("tire")
    if (
        isinstance(tire, dict) and tire.get("class") == "Tire"
        and isinstance(tire.get("fields"), dict)
    ):
        tire["fields"].setdefault("road_grip_multiplier", 1.0)
    return normalized


@dataclass(frozen=True, slots=True)
class LapReplayTolerances:
    """Absolute agreement thresholds in the units named by each field."""

    time_s: float = 0.01
    speed_mps: float = 0.01
    energy_kwh: float = 0.00001
    state_of_charge: float = 0.00001
    distance_m: float = 0.00000001

    def __post_init__(self) -> None:
        for field in fields(self):
            value = getattr(self, field.name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value) or value < 0.0:
                raise ValueError(f"{field.name} tolerance must be finite and nonnegative")


@dataclass(frozen=True, slots=True)
class LapReplayMetric:
    name: str
    maximum_absolute_error: float | None
    tolerance: float
    passed: bool


@dataclass(frozen=True, slots=True)
class LapReplayReport:
    """Numerical agreement is separate from source and runtime provenance."""

    run_id: str
    model_agreement: bool
    replay_completed: bool
    recorded_sample_count: int
    replayed_sample_count: int
    metrics: tuple[LapReplayMetric, ...]
    mismatch_reasons: tuple[str, ...]
    provenance_warnings: tuple[str, ...]

    @property
    def source_runtime_match(self) -> bool:
        return not self.provenance_warnings

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class _RecordedCellControls:
    def __init__(self, track: SpatialTrack, commands: tuple[Controls, ...]) -> None:
        self.track = track
        self.commands = commands

    def controls_at(self, distance_m: float) -> Controls:
        index = bisect_right(self.track.distance_m, distance_m) - 1
        if not 0 <= index < len(self.commands):
            raise ValueError("recorded controls queried outside the saved lap")
        return self.commands[index]


def _recorded_controls(payload: Mapping[str, Any], track: SpatialTrack) -> tuple[Controls, ...]:
    trace = _required_object(payload, "telemetry", "telemetry")
    count = track.cell_count
    if trace.get("status") != "recorded" or trace.get("sample_count") != count:
        raise ValueError("a complete accepted-cell trace is required for lap replay")
    channels = trace.get("channels")
    sample_time = trace.get("sample_time_s")
    sample_distance = trace.get("sample_distance_m")
    if not isinstance(channels, dict) or not isinstance(sample_time, list) or not isinstance(sample_distance, list) or len(sample_time) != count or len(sample_distance) != count:
        raise ValueError("saved lap telemetry is not aligned with the solver grid")
    previous_time = 0.0
    for index, (time, distance) in enumerate(zip(sample_time, sample_distance, strict=True)):
        time_s = _finite_number(time, "sample time")
        distance_m = _finite_number(distance, "sample distance")
        if time_s <= previous_time or abs(distance_m - track.distance_m[index + 1]) > 1e-8:
            raise ValueError("saved lap sample times or distances do not align with cells")
        previous_time = time_s
    required = (
        *(f"controls.{name}" for name in _CONTROL_FIELDS),
        "endurance.cell_index", "endurance.lap_index",
        "endurance.path_speed_ceiling_mps", "vehicle.speed_mps",
    )
    for name in required:
        channel = channels.get(name)
        if not isinstance(channel, dict) or channel.get("validity") != "complete" or channel.get("valid_sample_count") != count or not isinstance(channel.get("values"), list) or len(channel["values"]) != count:
            raise ValueError(f"saved lap telemetry is missing a complete {name} channel")
        for value in channel["values"]:
            _finite_number(value, name)
    if any(channels["endurance.cell_index"]["values"][index] != index or channels["endurance.lap_index"]["values"][index] != 0 for index in range(count)):
        raise ValueError("saved lap cell and lap indices are not aligned")
    for name, samples in (("vehicle.time_s", sample_time), ("vehicle.distance_m", sample_distance)):
        channel = channels.get(name)
        if not isinstance(channel, dict) or channel.get("values") != samples:
            raise ValueError(f"saved {name} does not match the sample alignment axis")
    return tuple(
        Controls(**{
            field: channels[f"controls.{field}"]["values"][index]
            for field in _CONTROL_FIELDS
        })
        for index in range(count)
    )


def _validate_accepted_endpoint(
    result: Mapping[str, Any], trace: Mapping[str, Any],
) -> None:
    """Check a completed record against itself using capture's absolute bounds."""
    names = (
        "accepted_time_s", "accepted_distance_m", "accepted_speed_mps",
        "accepted_state_of_charge",
    )
    if not any(name in result for name in names):
        return  # Earlier v2 records omitted the entire group.
    for name in names:
        if name not in result:
            raise ValueError(f"saved accepted endpoint is missing {name}")

    def require_number(value: Any, label: str) -> None:
        try:
            _finite_number(value, label)
        except OverflowError as exc:  # A JSON integer can exceed float range.
            raise ValueError(f"{label} must be a finite number") from exc

    for name in names:
        require_number(result[name], f"saved {name}")
        if result[name] < 0.0:
            raise ValueError(f"saved {name} must be nonnegative")
    if result["accepted_state_of_charge"] > 1.0:
        raise ValueError("saved accepted_state_of_charge must be in [0, 1]")
    if result["accepted_time_s"] > result["driving_time_s"] + 1e-9:
        raise ValueError("saved accepted_time_s cannot exceed driving_time_s")

    def match(name: str, source: str, value: float) -> None:
        if abs(result[name] - value) > 1e-8:
            raise ValueError(f"saved {name} does not match {source}")

    for name, source in (
        ("accepted_time_s", "driving_time_s"),
        ("accepted_speed_mps", "ending_speed_mps"),
        ("accepted_state_of_charge", "final_state_of_charge"),
    ):
        match(name, source, result[source])

    # _recorded_controls already requires aligned axes and complete speed.
    match("accepted_time_s", "sample_time_s", trace["sample_time_s"][-1])
    match("accepted_distance_m", "sample_distance_m", trace["sample_distance_m"][-1])
    channels = trace["channels"]
    speed = "vehicle.speed_mps"
    match("accepted_speed_mps", speed, channels[speed]["values"][-1])

    charge = "battery.state_of_charge"
    if charge in channels:
        channel = channels[charge]
        values = channel.get("values") if isinstance(channel, dict) else None
        if not isinstance(values, list) or len(values) != len(trace["sample_time_s"]):
            raise ValueError(f"saved accepted_state_of_charge needs aligned {charge}")
        if values[-1] is not None:  # Capture uses null for a missing observation.
            require_number(values[-1], f"saved accepted_state_of_charge source {charge}")
            match("accepted_state_of_charge", charge, values[-1])


_RUNTIME_FIELDS = {
    "python": ("implementation", "version"),
    "platform": ("system", "release", "version", "machine"),
    "dependencies": _RUNTIME_DEPENDENCIES,
}

# The report keeps its public warning strings. The receipt UI uses only these
# field identifiers, never text supplied by a record.
_PROVENANCE_MESSAGES = {
    ("different", "commit"): "Current source commit differs from the saved run.",
    ("unknown", "commit"): "Source commit is unavailable for the saved run or current checkout.",
    ("uncommitted", "saved worktree"): "The saved worktree has uncommitted changes.",
    ("unknown", "saved worktree"): "The saved worktree state is unavailable.",
    ("uncommitted", "current worktree"): "The current worktree has uncommitted changes.",
    ("unknown", "current worktree"): "The current worktree state is unavailable.",
    **{("different", key): f"Current {key} differs from the saved run." for key in _RUNTIME_FIELDS},
    **{("unknown", key): f"The {key} information is incomplete or unavailable." for key in _RUNTIME_FIELDS},
}


def _runtime_value_known(section: str, field: str, value: object) -> bool:
    if not isinstance(value, str) or not 0 < len(value) <= 512:
        return False
    if value != value.strip() or not value.isprintable():
        return False
    if section == "dependencies" or (section == "python" and field == "version"):
        # Python and distribution versions start with a numeric release;
        # platform versions are free-form OS build strings.
        return re.fullmatch(
            r"(?:[0-9]+!)?[0-9]+(?:\.[0-9]+)+"
            r"(?:[._-]?(?:a|b|c|rc|alpha|beta|pre|preview)[._-]?[0-9]+)?"
            r"(?:-[0-9]+|[._-]?(?:post|rev|r)[._-]?[0-9]+)?"
            r"(?:[._-]?dev[._-]?[0-9]+)?"
            r"(?:\+[a-z0-9]+(?:[._-][a-z0-9]+)*)?",
            value, re.ASCII | re.IGNORECASE,
        ) is not None
    return True


def _provenance_warnings(payload: Mapping[str, Any]) -> tuple[str, ...]:
    flags: set[tuple[str, str]] = set()
    configuration = _required_object(payload, "configuration", "configuration")
    source = _required_object(configuration, "base_profile_manifest", "base profile manifest")
    recorded_commit = source.get("code_commit")
    current_commit, current_dirty = _code_identity()
    if not all(isinstance(c, str) and re.fullmatch("[0-9a-f]{40}", c) for c in (recorded_commit, current_commit)):
        flags.add(("unknown", "commit"))
    elif recorded_commit != current_commit:
        flags.add(("different", "commit"))
    for side, dirty in (("saved worktree", source.get("dirty_worktree")), ("current worktree", current_dirty)):
        if dirty is True:
            flags.add(("uncommitted", side))
        elif dirty is not False:
            flags.add(("unknown", side))

    recorded_runtime = _required_object(payload, "runtime", "runtime")
    current_runtime = _runtime_identity()
    for key, member_names in _RUNTIME_FIELDS.items():
        saved, current = recorded_runtime.get(key), current_runtime.get(key)
        if not isinstance(saved, dict) or not isinstance(current, dict):
            flags.add(("unknown", key))
            continue
        if saved.keys() != set(member_names) or current.keys() != set(member_names):
            flags.add(("unknown", key))
        # A missing member cannot hide a known difference in its sibling.
        for field in member_names:
            left, right = saved.get(field), current.get(field)
            if not all(_runtime_value_known(key, field, v) for v in (left, right)):
                flags.add(("unknown", key))
            elif left != right:
                flags.add(("different", key))
    return tuple(message for tag, message in _PROVENANCE_MESSAGES.items() if tag in flags)


def _metric(name: str, expected: float, actual: float, tolerance: float) -> LapReplayMetric:
    error = abs(expected - actual)
    return LapReplayMetric(name, error, tolerance, error <= tolerance)


def _trace_metric(name: str, expected: list[float], actual: tuple[float, ...], tolerance: float) -> LapReplayMetric:
    if len(expected) != len(actual):
        return LapReplayMetric(name, None, tolerance, False)
    error = max((abs(saved - observed) for saved, observed in zip(expected, actual, strict=True)), default=0.0)
    return LapReplayMetric(name, error, tolerance, error <= tolerance)


def replay_lap_record(
    path: str | Path, *, tolerances: LapReplayTolerances | None = None,
) -> LapReplayReport:
    """Replay one completed v2 lap's recorded controls through the model.

    Model agreement compares saved and replayed numerical results only. Even
    exact agreement does not validate a car or a track against measurements.
    """

    return _replay_loaded_lap(RunRecord.load(path), tolerances=tolerances)


def _passive_braking_model(vehicle: Vehicle) -> bool:
    """Limit repeat reuse to restored built-ins with direct force balance."""
    return (
        type(vehicle) is Vehicle and type(vehicle.aero) is Aero
        and type(vehicle.brakes) is Brakes and type(vehicle.chassis) is Chassis
        and type(vehicle.suspension) is Suspension and type(vehicle.tire) is Tire
        and vehicle.tire.longitudinal_slip_relaxation_length_m == 0.0
        and vehicle.tire.pacejka_lateral is None and vehicle.tire.pacejka_longitudinal is None
        and type(vehicle.drivetrain) is Drivetrain
        and type(vehicle.drivetrain.motor) is Motor
        and type(vehicle.drivetrain.inverter) is Inverter
        and type(vehicle.drivetrain.chain_drive) is ChainDrive
        and type(vehicle.battery) in (Battery, OCVPackBattery, RCTheveninBattery)
    )


def _replay_loaded_lap(
    record: RunRecord, *, tolerances: LapReplayTolerances | None = None,
) -> LapReplayReport:
    """Use the validated record without opening its source path again."""
    payload = record.to_dict()
    if payload["schema_version"] == 1:
        raise _LapRefusal("legacy", "only v2 records with an embedded solver grid can be replayed")
    if payload["schema_version"] != RUN_RECORD_SCHEMA_VERSION:
        raise ValueError("only v2 records with an embedded solver grid can be replayed")
    if payload.get("simulation_mode") != "prescribed_path_distance_domain":
        raise ValueError("unsupported lap simulation mode")
    saved_result = _required_object(payload, "result", "result")
    completed_laps = saved_result.get("completed_laps")
    if saved_result.get("status") != "completed":
        reason = saved_result.get("termination_reason")
        message = "only completed one-lap records can replay recorded controls"
        if (
            saved_result.get("status") == "failed" and type(completed_laps) is int
            and completed_laps == 0 and saved_result.get("lap_times_s") == []
            and isinstance(reason, str) and reason.strip() and reason.strip() != "completed"
        ):
            raise _LapRefusal("unfinished", message)
        raise ValueError(message)
    if type(completed_laps) is not int or completed_laps != 1:
        raise ValueError("saved completed_laps must be the integer 1")
    if saved_result.get("termination_reason") != "completed":
        raise ValueError("saved termination_reason must be 'completed' for a completed lap")
    for name in ("failed_lap_index", "failed_cell_index", "failed_cell_update_completed"):
        if name in saved_result:
            raise ValueError(f"completed lap cannot contain {name}")
    selected_tolerances = tolerances or LapReplayTolerances()
    if not isinstance(selected_tolerances, LapReplayTolerances):
        raise TypeError("tolerances must be LapReplayTolerances")

    configuration = _required_object(payload, "configuration", "configuration")
    snapshot = _required_object(
        configuration, "effective_vehicle_config", "effective vehicle configuration",
    )
    if _digest(snapshot) != configuration.get("effective_vehicle_config_sha256"):
        raise ValueError("effective vehicle snapshot hash does not match")
    # Capture resolves the ID and label independently. A saved car can use
    # an explicit selection distinct from its base vehicle's manifest.
    settings = _required_object(payload, "settings", "settings")
    for field, fallback in (("profile_id", "profile_id"), ("profile_label", "profile_name")):
        if field not in settings:
            raise ValueError(f"saved settings are missing {field}")
        expected = settings[field]
        if expected is None:
            manifest = _required_object(configuration, "base_profile_manifest", "base profile manifest")
            expected = manifest.get(fallback)
        if not isinstance(expected, str) or not expected.strip():
            raise ValueError(f"saved {field} must resolve to a nonempty string")
        if configuration.get(f"selected_{field}") != expected:
            raise ValueError(f"saved selected_{field} disagrees with the recorded profile selection")

    vehicle = _restore_config(snapshot, component_factory=Vehicle)
    if (
        type(vehicle) is not Vehicle
        or _digest(snapshot_vehicle_config(vehicle))
        != _digest(_normalized_vehicle_snapshot(snapshot))
    ):
        raise ValueError("effective vehicle snapshot cannot be restored exactly")

    if vehicle.tire.road_grip_multiplier != _saved_road_grip_multiplier(settings):
        raise ValueError("saved road-grip setting disagrees with vehicle snapshot")
    geometry = _required_object(
        _required_object(settings, "track", "track"), "geometry", "track geometry",
    )
    track = SpatialTrack(
        distance_m=tuple(geometry["distance_m"]),
        x_m=tuple(geometry["x_m"]),
        y_m=tuple(geometry["y_m"]),
        curvature_per_m=tuple(geometry["curvature_per_m"]),
        closed=geometry["closed"],
    )
    if not track.closed:
        raise ValueError("lap replay requires a closed solver track")
    commands = _recorded_controls(payload, track)
    cell_grip = _saved_cell_road_grip_multiplier(settings, track.cell_count)
    _validate_cell_grip_trace(
        payload["telemetry"], cell_grip, completed=True,
        uniform_grip_multiplier=vehicle.tire.road_grip_multiplier,
    )
    solver_settings = _required_object(
        _required_object(settings, "solver", "solver"),
        "path_constraint_settings", "path constraint settings",
    )
    run_settings = _required_object(settings, "endurance_config", "endurance configuration")
    try:
        config = EnduranceRunConfig(**run_settings)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"saved endurance configuration is invalid: {exc}") from exc
    if config.laps != 1:
        raise ValueError("saved endurance configuration must describe one lap")
    path_planning = settings.get("path_planning", {})
    if not isinstance(path_planning, dict):
        raise ValueError("saved path planning settings must be an object")
    _verify_saved_world_road_schedule(path_planning, track, vehicle, cell_grip)
    if (
        path_planning.get("lap_start_policy")
        == "speed_only_periodic_fixed_initial_vehicle_state"
        and config.starting_speed_mps is None
    ):
        raise ValueError("saved speed-periodic lap is missing its explicit start speed")
    if "starting_speed_mps" not in saved_result or "ending_speed_mps" not in saved_result:
        raise ValueError("saved lap has no measured entry and exit speeds")
    if (
        not isinstance(saved_result.get("lap_times_s"), list)
        or len(saved_result["lap_times_s"]) != 1
    ):
        raise ValueError("saved completed lap must have exactly one lap time")
    for name in (
        "driving_time_s", "starting_speed_mps", "ending_speed_mps",
        "pack_energy_kwh", "final_state_of_charge",
    ):
        if name not in saved_result:
            raise ValueError(f"saved lap result is missing {name}")
        _finite_number(saved_result[name], f"saved {name}")
    _finite_number(saved_result["lap_times_s"][0], "saved lap time")
    if config.starting_speed_mps is not None and abs(
        config.starting_speed_mps
        - _finite_number(saved_result["starting_speed_mps"], "recorded starting speed")
    ) > 1e-9:
        raise ValueError("explicit lap start speed disagrees with the saved result")
    _validate_accepted_endpoint(saved_result, payload["telemetry"])
    provenance_warnings = _provenance_warnings(payload)
    try:
        solver = PathConstraintSolver(**solver_settings)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"saved path constraint settings are invalid: {exc}") from exc
    try:
        vehicle.reset_state()
        if cell_grip is None:
            if type(solver) is PathConstraintSolver and _passive_braking_model(vehicle):
                solver._reuse_replay_bounds = True
            constraints = solver.solve(track, vehicle)
        else:
            constraints = solver.solve(
                track, vehicle, cell_road_grip_multiplier=cell_grip,
            )
        replayed = EnduranceSimulator().run(
            vehicle, constraints, _RecordedCellControls(track, commands),
            config, record_telemetry=True,
        )
    except (ValueError, TypeError, RuntimeError, ArithmeticError, OverflowError) as exc:
        return LapReplayReport(
            run_id=record.run_id, model_agreement=False,
            replay_completed=False, recorded_sample_count=track.cell_count,
            replayed_sample_count=0, metrics=(),
            mismatch_reasons=(f"Replay model raised {type(exc).__name__}: {exc}",),
            provenance_warnings=provenance_warnings,
        )

    reasons: list[str] = []
    replayed_count = replayed.telemetry.sample_count if replayed.telemetry else 0
    if not replayed.completed or replayed.completed_laps != 1:
        reasons.append(f"Replay did not complete one lap: {replayed.failure_reason}")
    if replayed_count != track.cell_count:
        reasons.append("Replay accepted-cell count differs from the saved grid")
    metric_specs = (
        ("driving_time_s", saved_result["driving_time_s"], replayed.driving_time_s, selected_tolerances.time_s),
        ("lap_time_s", saved_result["lap_times_s"][0], replayed.lap_times_s[0] if replayed.lap_times_s else replayed.driving_time_s, selected_tolerances.time_s),
        ("starting_speed_mps", saved_result["starting_speed_mps"], replayed.starting_speed_mps, selected_tolerances.speed_mps),
        ("ending_speed_mps", saved_result["ending_speed_mps"], replayed.ending_speed_mps, selected_tolerances.speed_mps),
        ("pack_energy_kwh", saved_result["pack_energy_kwh"], replayed.pack_energy_kwh, selected_tolerances.energy_kwh),
        ("final_state_of_charge", saved_result["final_state_of_charge"], replayed.final_state_of_charge, selected_tolerances.state_of_charge),
    )
    metrics = [
        _metric(name, _finite_number(expected, name), _finite_number(actual, name), tolerance)
        for name, expected, actual, tolerance in metric_specs
    ]
    saved_trace = payload["telemetry"]
    replayed_trace = replayed.telemetry
    if replayed_trace is not None and replayed_count:
        for name, expected, actual, tolerance in (
            ("sample_time_s", saved_trace["sample_time_s"], replayed_trace["vehicle.time_s"], selected_tolerances.time_s),
            ("sample_distance_m", saved_trace["sample_distance_m"], replayed_trace["vehicle.distance_m"], selected_tolerances.distance_m),
            ("speed_trace_mps", saved_trace["channels"]["vehicle.speed_mps"]["values"], replayed_trace["vehicle.speed_mps"], selected_tolerances.speed_mps),
            ("path_speed_ceiling_mps", saved_trace["channels"]["endurance.path_speed_ceiling_mps"]["values"], replayed_trace["endurance.path_speed_ceiling_mps"], selected_tolerances.speed_mps),
        ):
            metrics.append(_trace_metric(name, expected, actual, tolerance))
        for field in _CONTROL_FIELDS:
            name = f"controls.{field}"
            metrics.append(_trace_metric(
                name, saved_trace["channels"][name]["values"],
                replayed_trace[name], 0.0,
            ))
        name = "tire.road_grip_multiplier"
        if name in saved_trace["channels"]:
            metrics.append(_trace_metric(
                name, saved_trace["channels"][name]["values"],
                replayed_trace[name], 0.0,
            ))
    else:
        reasons.append("Replay produced no accepted-cell telemetry")
    if any(not metric.passed for metric in metrics):
        reasons.append("One or more model outputs exceeded the declared tolerance")
    return LapReplayReport(
        run_id=record.run_id,
        model_agreement=not reasons,
        replay_completed=replayed.completed and replayed.completed_laps == 1,
        recorded_sample_count=track.cell_count,
        replayed_sample_count=replayed_count,
        metrics=tuple(metrics), mismatch_reasons=tuple(reasons),
        provenance_warnings=provenance_warnings,
    )


__all__ = [
    "LapReplayMetric", "LapReplayReport", "LapReplayTolerances",
    "replay_lap_record",
]
