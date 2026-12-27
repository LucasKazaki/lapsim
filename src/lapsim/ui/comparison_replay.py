"""Read-only numerical checks for two selected, local Centerline comparison saves."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
from math import isfinite
from pathlib import Path
import re

from lapsim import desktop
from lapsim.experiments.lap_replay import LapReplayTolerances, _CONTROL_FIELDS
from lapsim.experiments.run_record import (
    RunRecord, _MAX_RUN_RECORD_BYTES, _sha256_json, default_run_directory,
)


_TOL = LapReplayTolerances()
_LIMITS = {
    "driving_time_s": _TOL.time_s,
    "lap_time_s": _TOL.time_s,
    "starting_speed_mps": _TOL.speed_mps,
    "ending_speed_mps": _TOL.speed_mps,
    "pack_energy_kwh": _TOL.energy_kwh,
    "final_state_of_charge": _TOL.state_of_charge,
    "sample_time_s": _TOL.time_s,
    "sample_distance_m": _TOL.distance_m,
    "speed_trace_mps": _TOL.speed_mps,
    "path_speed_ceiling_mps": _TOL.speed_mps,
    **{f"controls.{field}": 0.0 for field in _CONTROL_FIELDS},
    "tire.road_grip_multiplier": 0.0,
}

_LEGACY_LIMITS = {k: v for k, v in _LIMITS.items() if k != "tire.road_grip_multiplier"}


@dataclass(frozen=True)
class _Lap:
    path: Path
    stamp: tuple
    size: int
    digest: str
    profile_id: str
    label: str
    course: str
    legacy: bool
    settings_hash: str
    saved_inputs: dict[str, str]
    count: int
    start: float
    ceiling: float
    finish: float
    seconds: float
    energy: float


def _number(value) -> bool:
    return type(value) in (int, float) and isfinite(value)


def _percent(value: float) -> str:
    """Move the decimal point without rounding two adjacent floats to one label."""
    text = str(value)
    if "e" in text:
        mantissa, exponent = text.split("e")
        return f"{mantissa}e{int(exponent) + 2}%"
    return f"{Decimal(text):%}"


def _describe(payload: dict, path: Path, stamp: tuple, data: bytes) -> _Lap:
    settings = payload["settings"]  # detached copy produced by RunRecord.to_dict()
    result, config, trace = payload["result"], payload["configuration"], payload["telemetry"]
    track, solver, run = settings["track"], settings["solver"], settings["endurance_config"]
    profile, label = settings.pop("profile_id"), settings.pop("profile_label")
    course, count, start = track["id"], track["cell_count"], run["starting_speed_mps"]
    # The pre-grip v2 writer omitted all five fields together. Never infer
    # legacy status from a missing channel alone or accept a partial record.
    tires = (
        config["base_profile_manifest"]["model_config"]["fields"]["tire"],
        config["effective_vehicle_config"]["fields"]["tire"],
    )
    if any(t["class"] != "Tire" or not isinstance(t["fields"], dict) for t in tires):
        raise ValueError
    evidence = (
        "conditions" in settings, "tire.road_grip_multiplier" in trace["channels"],
        "profile_fields_differ_from_base" in config,
        *("road_grip_multiplier" in t["fields"] for t in tires),
    )
    legacy = not any(evidence)
    if not legacy and not all(evidence):
        raise ValueError
    if (
        payload["schema_version"] != 2
        or payload["simulation_mode"] != "prescribed_path_distance_domain"
        or payload["evidence_level"] != "simulation_model_estimate"
        or set(settings) - {"conditions"} != {"track", "solver", "driver", "endurance_config"}
        or result["status"] != "completed" or result["termination_reason"] != "completed"
        or type(result["completed_laps"]) is not int or result["completed_laps"] != 1
        or type(run["laps"]) is not int or run["laps"] != 1
        or not all(isinstance(s, str) and s.strip() for s in (profile, label, course))
        or not profile.isprintable() or not course.isprintable()
        or profile != config["selected_profile_id"] or label != config["selected_profile_label"]
        or track["source_course"]["selected_course_id"] != course or track["closed"] is not True
        or not _number(start) or start < 0 or start != result["starting_speed_mps"]
        or type(trace["sample_count"]) is not int or trace["sample_count"] != count or count <= 0
        or not _number(solver["requested_maximum_cell_length_m"])
        or solver["requested_maximum_cell_length_m"] <= 0
        or "cell_road_grip_multiplier" in settings.get("conditions", {})
    ):
        raise ValueError

    # Vehicle-specific solver inputs may differ. Check them against each saved
    # effective vehicle before excluding them from the shared settings hash.
    base = "prius_2026_le" if profile.startswith("user:") else profile
    if (
        config["base_profile_manifest"]["profile_id"] != base
        or (profile.startswith("user:") and not profile[5:].strip())
    ):
        raise ValueError
    vehicle = config["effective_vehicle_config"]["fields"]
    pressure = vehicle["brakes"]["fields"]["maximum_pressure_psi"]
    constraints = solver["path_constraint_settings"]
    for key, expected in (
        ("gravity_mps2", vehicle["gravity_mps2"]),
        ("air_density_kgpm3", vehicle["air_density_kgpm3"]),
        ("maximum_brake_pressure_psi", pressure),
    ):
        saved = constraints.pop(key)
        if not _number(saved) or not _number(expected) or saved != expected:
            raise ValueError
    applied = run.pop("maximum_brake_pressure_psi")
    if not _number(applied) or applied != pressure:
        raise ValueError

    channels = trace["channels"]
    torque = settings["driver"]["torque_request_fraction"]
    requests = channels["endurance.torque_request_fraction"]
    if (
        not _number(torque) or not 0 <= torque <= 1
        or requests["validity"] != "complete" or requests["valid_sample_count"] != count
        or len(requests["values"]) != count
        or any(not _number(x) or x != torque for x in requests["values"])
    ):
        raise ValueError
    # Each accepted cell reports the next cell's ceiling, so the last wraps to
    # the opening cell. Replay checks the full trace against a fresh solve.
    ceiling = channels["endurance.path_speed_ceiling_mps"]["values"][-1]
    if not _number(ceiling):
        raise ValueError
    # Display only. Compatibility still requires the complete shared settings hash.
    length = str(solver["requested_maximum_cell_length_m"]).removesuffix(".0")
    saved_inputs = {
        "Driver request": _percent(torque),
        "Requested maximum cell length": f"{length} m",
    }
    if not legacy:
        # RunRecord validates uniform conditions on read. Keep the saved number.
        saved_inputs["Assumed uniform road grip"] = _percent(
            settings["conditions"]["road_grip_multiplier"]
        )
    return _Lap(
        saved_inputs=saved_inputs,
        path=path, stamp=stamp, size=len(data), digest=sha256(data).hexdigest(),
        profile_id=profile, label=label if label.isprintable() else repr(label)[1:-1],
        course=course, legacy=legacy, settings_hash=_sha256_json(settings), count=count,
        start=start, ceiling=ceiling, finish=result["ending_speed_mps"],
        seconds=result["lap_times_s"][0], energy=result["pack_energy_kwh"],
    )


def _read(side: str, path: Path) -> _Lap:
    try:
        data, stamp = desktop._retained_bytes(path, _MAX_RUN_RECORD_BYTES)
        record = RunRecord._from_bytes(data)
        if record.run_id != path.stem:
            raise ValueError
    except (OSError, ValueError, TypeError, ArithmeticError, RecursionError):
        raise ValueError(f"{side}: local lap is missing or damaged. Check the full run ID.") from None
    try:
        return _describe(record.to_dict(), path, stamp, data)
    except (LookupError, ValueError, TypeError, AttributeError, ArithmeticError, RecursionError):
        raise ValueError(
            f"Incompatible laps: {side} needs a completed Centerline comparison "
            "with an explicit start and consistent vehicle and driver settings."
        ) from None


def _replay(side: str, lap: _Lap) -> tuple[str, dict[str, float]]:
    rid = lap.path.stem
    report = desktop._retained_lap_report(lap.path, rid, lap.digest, expected_bytes=lap.size)
    if (
        report["status"] != "passed" or report["record_unchanged"] is not True
        or report["run_id"] != rid or report["file_sha256"] != lap.digest
        or report["record_bytes"] != lap.size
    ):
        raise ValueError(f"{side}: numerical replay failed or the saved lap changed.")
    replay = report["replay"]
    counts = replay["recorded_sample_count"], replay["replayed_sample_count"]
    if (
        replay["run_id"] != rid or replay["model_agreement"] is not True
        or replay["replay_completed"] is not True or replay["mismatch_reasons"]
        or any(type(n) is not int or n != lap.count for n in counts)
    ):
        raise ValueError(f"{side}: replay identity, completion or sample count disagrees.")
    metrics = replay["metrics"]
    limits = _LEGACY_LIMITS if lap.legacy else _LIMITS
    if (
        len(metrics) != len(limits) or {m["name"] for m in metrics} != limits.keys()
        or any(
            m["passed"] is not True or not _number(m["tolerance"])
            or m["tolerance"] != limits[m["name"]]
            or not _number(m["maximum_absolute_error"])
            or not 0 <= m["maximum_absolute_error"] <= m["tolerance"]
            for m in metrics
        )
    ):
        raise ValueError(f"{side}: incomplete or out-of-tolerance replay metrics.")
    provenance = " ".join(replay["provenance_warnings"]) or "source and runtime match"
    summary = (
        f"{side} · {lap.label}\nProfile ID: {lap.profile_id}\nRun ID: {rid}\n"
        f"File SHA-256: {lap.digest}\n"
        f"Time: {lap.seconds:.6f} s · Net energy: {lap.energy:.6f} kWh\n"
        f"Finish: {lap.finish:.6f} m/s\n{lap.count} samples · {len(metrics)} metrics\n"
        f"Provenance: {provenance}"
    )
    return summary, {m["name"]: m["maximum_absolute_error"] for m in metrics}


def verify_comparison(a: str, b: str) -> str:
    """Verify two compatible local saves. Neither ID authenticates their pairing."""
    if not all(isinstance(rid, str) and re.fullmatch("[0-9a-f]{64}", rid) for rid in (a, b)):
        raise ValueError("Enter both full lowercase run IDs.")
    if a == b:
        raise ValueError("Incompatible laps: choose two different run IDs.")
    try:
        folder = default_run_directory().resolve()
    except (OSError, RuntimeError):
        raise ValueError("The local run directory is unavailable.") from None
    left = _read("A", folder / f"{a}.json")
    right = _read("B", folder / f"{b}.json")
    if left.profile_id == right.profile_id:
        raise ValueError("Incompatible laps: choose two different vehicle profiles.")
    if left.legacy != right.legacy:
        raise ValueError("Incompatible laps: do not mix legacy and current grip evidence.")
    if left.settings_hash != right.settings_hash:
        differences = [
            f"{label}: A {value} · B {right.saved_inputs[label]}"
            for label, value in left.saved_inputs.items() if value != right.saved_inputs[label]
        ]
        if differences:
            raise ValueError(
                "Incompatible laps: saved values differ (not replayed).\n" + "\n".join(differences)
            )
        raise ValueError("Incompatible laps: course, grid, driver, grip or start settings differ.")
    if left.start != min(left.ceiling, right.ceiling):
        raise ValueError("Incompatible laps: start differs from the lower opening speed ceiling.")

    summary_a, errors_a = _replay("A", left)
    summary_b, errors_b = _replay("B", right)
    # The per-file checks alone cannot catch A changing during B's replay.
    for side, lap in (("A", left), ("B", right)):
        try:
            data, stamp = desktop._retained_bytes(lap.path, _MAX_RUN_RECORD_BYTES)
            if stamp != lap.stamp or sha256(data).hexdigest() != lap.digest:
                raise ValueError
        except (OSError, ValueError):
            raise ValueError(f"{side}: saved lap changed during verification.") from None
    limits = _LEGACY_LIMITS if left.legacy else _LIMITS
    return "\n".join((
        "Comparison verified", f"Course: {left.course}",
        f"Shared start: {left.start:.6f} m/s",
        *(f"{label}: {value}" for label, value in left.saved_inputs.items()),
        f"B − A: {right.seconds - left.seconds:+.6f} s · {right.energy - left.energy:+.6f} kWh",
        ("Legacy v2 · road grip not recorded. Replay assumes 1.0." if left.legacy else ""),
        summary_a, "", summary_b, "",
        "Model: prescribed_path_distance_domain. No physical telemetry validation.",
        "Hashes captured at verification. Original pairing is not authenticated.",
        "", "Replay metrics · maximum absolute error vs tolerance",
        *(f"{name}: A {errors_a[name]:.6g} · B {errors_b[name]:.6g} · limit {limit:g}"
          for name, limit in limits.items()),
    ))
