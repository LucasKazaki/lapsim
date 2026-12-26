"""Read-only deterministic replay of a selected local synthetic four-wheel lab save."""

from __future__ import annotations

from dataclasses import asdict
from hashlib import sha256
import json
from math import ceil, degrees, isfinite
from pathlib import Path
import re
from typing import Callable

from lapsim import desktop
from lapsim.dynamics import PlanarState, PlanarVehicleConfig, WHEEL_NAMES
from lapsim.dynamics.planar import MAX_INTERNAL_SUBSTEPS
from lapsim.experiments import dynamics_record as records
from lapsim.experiments.dynamics_record import default_dynamics_run_directory
from lapsim.experiments.run_record import _reject_duplicate_keys


_MAX_BYTES = 64 * 1024 * 1024
_BAD_INPUT = (ValueError, TypeError, LookupError, AttributeError, ArithmeticError, RuntimeError)


def _snapshot(path: Path):
    """Never resolve a selected file through another name."""
    folder = path.parent
    if folder.is_symlink() or getattr(folder.lstat(), "st_reparse_tag", 0):
        raise ValueError
    if path.lstat().st_nlink != 1:
        raise ValueError
    data, stamp = desktop._retained_bytes(path, _MAX_BYTES)
    if path.lstat().st_nlink != 1:
        raise ValueError
    return data, stamp


def _numeric(values) -> None:
    if any(type(x) not in (int, float) or not isfinite(x) for x in values):
        raise ValueError


def _check_inputs(payload: dict) -> bool:
    """Bound both replay workloads before starting either. Return legacy status."""
    from .dynamics_lab import ManeuverSettings

    inputs, runs = payload["inputs"], payload["runs"]
    controls = inputs["controls"]
    validity = payload["validity"]
    if (
        type(payload["schema_version"]) is not int
        or payload["schema_version"] != records.DYNAMICS_RECORD_SCHEMA_VERSION
        or payload["record_type"] != "four_wheel_ab_comparison"
        or payload["simulation_mode"] != "time_domain_four_wheel"
        or payload["evidence_level"] != "synthetic_model_estimate"
        or payload["wheel_order"] != list(WHEEL_NAMES)
        or payload["alignment"] != (
            "times_s and states are interval boundaries including the initial and "
            "final state; controls and evaluations correspond to interval starts"
        )
        or validity["limitations"] != [
            "Road-domain validity indicates configured domain coverage, not a measured surface.",
            "No motor, inverter, pack, thermal, or actuator limits are modeled by this run.",
        ]
        or validity["vehicle_validation"] != "not_established_by_this_run"
        or validity["road_data_status"] != "synthetic_user_defined_flat_road"
        or type(validity["both_runs_within_declared_road_domain"]) is not bool
        or type(inputs["equal_total_required"]) is not bool
        or set(controls) != {"A", "B"} or set(runs) != {"A", "B"}
    ):
        raise ValueError

    count, dt = len(controls["A"]), inputs["output_step_s"]
    if not 1 <= count <= 2000 or len(controls["B"]) != count:
        raise ValueError
    config = inputs["vehicle_config"]
    initial = inputs["initial_state"]
    speed = initial["u_mps"]
    steering = controls["A"][0]["steering_angles_rad"][0]
    _numeric((dt, speed, steering, *config.values()))
    vehicle = PlanarVehicleConfig(**config)
    if config.keys() != asdict(vehicle).keys():
        raise ValueError
    expected = PlanarState(u_mps=speed, wheel_speeds_rad_s=(speed / vehicle.wheel_radius_m,) * 4)
    if records._canonical_json(initial) != records._canonical_json(asdict(expected)):
        raise ValueError

    # Reuse the desktop's speed, steering, time, torque and equal-total rules.
    torques = [controls[side][0]["drive_torques_nm"] for side in ("A", "B")]
    for vector in torques:
        if len(vector) != 4:
            raise ValueError
        _numeric(vector)
    # The original duration field isn't stored. At the 10 s desktop limit,
    # 147 * (10 / 147) can round up. Test a possible legal duration using
    # the writer's own ratio tolerance, but never drop a step or adjust dt.
    settings = ManeuverSettings(
        vehicle, speed, steering, min(10.0, count * dt), dt, tuple(torques[0]), tuple(torques[1]),
        equal_total_required=inputs["equal_total_required"],
    )
    if settings.step_count != count:
        raise ValueError
    # The plant caps a single interval. Bound the entire replay per side too.
    if count * ceil(dt / vehicle.integration_step_limit_s) > MAX_INTERNAL_SUBSTEPS:
        raise ValueError

    environment = inputs["environment"]
    road = environment["road"]
    patches = road["patches"]
    if not isinstance(patches, list) or len(patches) > 1:
        raise ValueError
    _numeric(v for k, v in environment.items() if k != "road")
    _numeric((road["base_friction_multiplier"],))
    if road["valid_domain"] is not None:
        _numeric(road["valid_domain"].values())
    for patch in patches:
        _numeric(v for k, v in patch.items() if k != "material_id")

    # Before 5f21f642 both optional wheel radii and axle reactions were absent.
    # Only accept that layout consistently across *all* commands and evaluations.
    legacy = "wheel_radii_m" not in controls["A"][0]
    for side in ("A", "B"):
        run = runs[side]
        if (
            len(run["states"]) != count + 1 or len(run["evaluations"]) != count
            or len(run["times_s"]) != count + 1
            or any(type(t) not in (int, float) or t != i * dt for i, t in enumerate(run["times_s"]))
        ):
            raise ValueError
        command = asdict(settings.controls(side))
        if legacy:
            del command["wheel_radii_m"]
        signature = records._canonical_json(command)
        for control, evaluation in zip(controls[side], run["evaluations"], strict=True):
            if (
                records._canonical_json(control) != signature
                or ("axle_constraint_reactions_nm" in evaluation) == legacy
            ):
                raise ValueError
            if legacy:
                # Only the detached validator input receives the historical
                # zero reactions. Return the original record for display.
                evaluation["axle_constraint_reactions_nm"] = [0.0] * 4
    return legacy


def _peak_power_error(vehicle: dict, run: dict, commands: list) -> float:
    """Rebuild mechanical balance from state derivatives and wheel contact work."""
    peak = 0.0
    for state, ev, cmd in zip(run["states"][:-1], run["evaluations"], commands, strict=True):
        derivative = ev["derivative"]
        u, v = state["u_mps"], state["v_mps"]
        rate = (
            vehicle["mass_kg"] * (u * derivative["u_dot_mps2"] + v * derivative["v_dot_mps2"])
            + vehicle["yaw_inertia_kgm2"] * state["yaw_rate_rad_s"] * derivative["yaw_rate_dot_rad_s2"]
        )
        power = u * ev["aero_body_force_x_n"] + v * ev["aero_body_force_y_n"]
        for omega, accel, torque, wheel in zip(
            state["wheel_speeds_rad_s"], derivative["wheel_accelerations_rad_s2"],
            cmd["drive_torques_nm"], ev["wheels"], strict=True,
        ):
            rate += vehicle["wheel_inertia_kgm2"] * omega * accel
            slip = vehicle["wheel_radius_m"] * omega - wheel["local_velocity_x_mps"]
            power += (
                torque * omega - wheel["local_force_x_n"] * slip
                + wheel["local_force_y_n"] * wheel["local_velocity_y_mps"]
            )
        error = abs(rate - power)
        if not isfinite(error):
            raise ValueError
        peak = max(peak, error)
    return peak


def _provenance(saved: dict) -> str:
    try:
        current = records._runtime_identity()
    except (OSError, RuntimeError):
        return "Provenance: current source or runtime unavailable"
    source = saved.get("source") or {}
    commit = source.get("code_commit")
    if not isinstance(commit, str) or not re.fullmatch("[0-9a-f]{40}", commit):
        commit = "unknown"
    clean = source.get("dirty_worktree") is False and current["source"]["dirty_worktree"] is False
    match = clean and commit == current["source"]["code_commit"]
    runtime = all(saved.get(k) == current[k] for k in ("python", "platform", "dependencies"))
    return (
        f"Provenance: saved source {commit} · "
        f"source {'matches' if match else 'differs or is unverified'} · "
        f"runtime {'matches' if runtime else 'differs or is unverified'}"
    )


def _report(data: dict, digest: str, legacy: bool) -> str:
    inputs, runs = data["inputs"], data["runs"]
    count, dt = len(inputs["controls"]["A"]), inputs["output_step_s"]
    car, env = inputs["vehicle_config"], inputs["environment"]
    steering = degrees(inputs["controls"]["A"][0]["steering_angles_rad"][0])
    road = env["road"]
    valid = data["validity"]["both_runs_within_declared_road_domain"]
    road_status = "Road: no domain boundary declared" if road["valid_domain"] is None else (
        "Road: within configured domain" if valid else "INVALID ROAD DOMAIN · A/B ranking withheld"
    )
    lines = [
        "Four-wheel replay verified", f"Run ID: {data['run_id']}", f"File SHA-256: {digest}",
        f"{count} intervals · {count + 1} states per run",
        f"Step: {dt:.6f} s · Duration: {count * dt:.6f} s",
        f"Mass: {car['mass_kg']:g} kg · Start: {inputs['initial_state']['u_mps']:g} m/s",
        f"Front steer: {steering:g}° · Wind X/Y: {env['wind_world_x_mps']:g}, {env['wind_world_y_mps']:g} m/s",
        f"Air density: {env['air_density_kgpm3']:g} kg/m³ · Drag area: {env['drag_area_m2']:g} m²",
        f"Base grip multiplier: {road['base_friction_multiplier']:g}",
        road_status,
        "Equal total torque required" if inputs["equal_total_required"] else "Equal total torque optional",
    ]
    for patch in road["patches"]:
        lines.append(
            f"Grip patch: {patch['friction_multiplier']:g}× · "
            f"X [{patch['x_min_m']:g}, {patch['x_max_m']:g}] m · "
            f"Y [{patch['y_min_m']:g}, {patch['y_max_m']:g}] m"
        )
    if "derived_from" in data:
        lines.append(f"Settings copied from: {data['derived_from']['run_id']}")
    if legacy:
        lines.append("Legacy v1 · common wheel radius and zero axle reactions implicit.")
    yaw = {}
    for side in ("A", "B"):
        run, commands = runs[side], inputs["controls"][side]
        yaw[side] = degrees(run["states"][-1]["yaw_rate_rad_s"])
        wheel_values = ", ".join(f"{x:g}" for x in commands[0]["drive_torques_nm"])
        lines.extend((
            f"{side} final yaw rate: {yaw[side]:.6f} °/s",
            f"{side} torque FL, FR, RL, RR: {wheel_values} N·m",
            f"{side} peak mechanical power imbalance: {_peak_power_error(car, run, commands):.6g} W",
            f"{side} out-of-domain queries: {run['invalid_road_queries']}",
        ))
    if valid:
        lines.append(f"B − A: {yaw['B'] - yaw['A']:+.6f} °/s")
    lines.extend((
        _provenance(data["runtime"]),
        "Synthetic model only. Road coverage does not validate a measured surface.",
        "No motor, inverter, battery, thermal or actuator limits. Hash captured at verification.",
    ))
    return "\n".join(lines)


def verify_lab_record(
    run_id: str, *, progress: Callable[[str, int, int], None] | None = None,
) -> tuple[str, dict]:
    """Replay one bounded local record once per side and return the original plot data.

    Progress counts integrated holds per side, including the initial zero.
    The last hold still precedes result and file checks. Raising
    concurrent.futures.CancelledError in the callback aborts without a report.
    """
    if not isinstance(run_id, str) or not re.fullmatch("[0-9a-f]{64}", run_id):
        raise ValueError("Enter a full lowercase four-wheel run ID.")
    try:
        path = default_dynamics_run_directory() / f"{run_id}.json"
        data, stamp = _snapshot(path)
        payload = json.loads(
            data.decode("utf-8"), object_pairs_hook=_reject_duplicate_keys,
            parse_constant=records._reject_json_constant,
        )
        if payload.pop("run_id") != run_id or records._content_id(payload) != run_id:
            raise ValueError
    except (OSError, *_BAD_INPUT):
        raise ValueError("The local four-wheel comparison is missing or damaged.") from None

    record = records.DynamicsComparisonRecord(run_id, records._canonical_json(payload))
    try:
        legacy = _check_inputs(payload)
    except _BAD_INPUT:
        raise ValueError("Incompatible four-wheel lab record, inputs or replay workload.") from None
    try:
        if progress is None:
            records._validate_serialized_payload(payload)
        else:
            records._validate_serialized_payload(payload, progress=progress)
        original = record.to_dict()
        report = _report(original, sha256(data).hexdigest(), legacy)
    except _BAD_INPUT:
        raise ValueError("Four-wheel numerical replay failed. Check the model and saved data.") from None
    try:
        if _snapshot(path) != (data, stamp):
            raise ValueError
    except (OSError, ValueError):
        raise ValueError("The local comparison changed during verification.") from None
    return report, original
