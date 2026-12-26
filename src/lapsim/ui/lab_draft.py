"""Save raw lab controls separately from comparisons and recover verified settings."""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
from hashlib import sha256
import json
from math import degrees, inf, isfinite, nextafter, radians
import os
from pathlib import Path
import re
import stat
from uuid import uuid4
import warnings

from lapsim import desktop
from lapsim.dynamics import (
    PlanarEnvironment, PlanarRoad, PlanarState, PlanarVehicleConfig, RectangularGripPatch,
    WHEEL_NAMES,
)
from lapsim.experiments.dynamics_record import _canonical_json, default_dynamics_run_directory
from lapsim.experiments.run_record import _reject_duplicate_keys

from .dynamics_lab import ManeuverSettings, SYNTHETIC_CONFIG, WHEEL_ABBREVIATIONS


def _number(value: float) -> float:
    # Each editable field parses as float. Preserve JSON number types too:
    # 320 and 320.0 compare equal in Python but have different content hashes.
    if type(value) is not float or not isfinite(value):
        raise ValueError("A saved number cannot be entered exactly.")
    return value


def steering_degrees(angle_rad: float) -> float:
    """Return a degree entry whose repr converts back to the exact saved angle."""
    angle = degrees(_number(angle_rad))
    # For 0.21 degrees the straightforward inverse is one float too high.
    for candidate in (angle, nextafter(angle, -inf), nextafter(angle, inf)):
        if radians(candidate) == angle_rad:
            return candidate
    raise ValueError("The saved steering angle cannot be entered exactly in degrees.")


def _settings(inputs: dict) -> ManeuverSettings:
    vehicle = inputs["vehicle_config"]
    config = PlanarVehicleConfig(**{k: _number(vehicle[k]) for k in SYNTHETIC_CONFIG})
    air = inputs["environment"]
    road = air["road"]
    patches = road["patches"]
    if len(patches) > 1:
        raise ValueError("The lab can edit at most one grip rectangle.")
    environment = PlanarEnvironment(
        wind_world_x_mps=_number(air["wind_world_x_mps"]),
        wind_world_y_mps=_number(air["wind_world_y_mps"]),
        air_density_kgpm3=_number(air["air_density_kgpm3"]),
        drag_area_m2=_number(air["drag_area_m2"]),
        road=PlanarRoad(
            base_friction_multiplier=_number(road["base_friction_multiplier"]),
            patches=tuple(RectangularGripPatch(
                _number(p["x_min_m"]), _number(p["x_max_m"]),
                _number(p["y_min_m"]), _number(p["y_max_m"]),
                _number(p["friction_multiplier"]), "assumed_low_grip",
            ) for p in patches),
        ),
    )
    controls = inputs["controls"]
    count = len(controls["A"])
    dt = _number(inputs["output_step_s"])
    angle = radians(steering_degrees(controls["A"][0]["steering_angles_rad"][0]))
    if type(inputs["equal_total_required"]) is not bool:
        raise ValueError("Expected the saved equal-torque setting.")

    def torques(side: str) -> tuple[float, float, float, float]:
        fl, fr, rl, rr = controls[side][0]["drive_torques_nm"]
        return _number(fl), _number(fr), _number(rl), _number(rr)

    # The file records count and step, not the typed duration. Use the same
    # legal duration as lab_replay (147 * (10 / 147) rounds above 10 seconds).
    return ManeuverSettings(
        config, _number(inputs["initial_state"]["u_mps"]), angle, min(10.0, count * dt),
        dt, torques("A"), torques("B"), inputs["equal_total_required"], environment,
    )


def draft_settings(data: dict) -> ManeuverSettings:
    """Project onto the existing lab controls, then require exact reconstruction.

    The caller supplies the verified in-memory record. No files are opened,
    simulations repeated, or saved outputs interpreted as draft inputs here.
    """
    try:
        if (
            type(data["schema_version"]) is not int or data["schema_version"] != 1
            or data["record_type"] != "four_wheel_ab_comparison"
            or data["simulation_mode"] != "time_domain_four_wheel"
            or data["wheel_order"] != list(WHEEL_NAMES)
        ):
            raise ValueError("Unsupported four-wheel record format.")
        inputs = data["inputs"]
        draft = _settings(inputs)
        speed = draft.initial_speed_mps
        omega = speed / draft.config.wheel_radius_m
        initial = PlanarState(
            u_mps=speed, wheel_speeds_rad_s=(omega, omega, omega, omega),
        )
        controls = {}
        # Verified legacy v1 omits the common-radius default in every command.
        legacy = "wheel_radii_m" not in inputs["controls"]["A"][0]
        for side in ("A", "B"):
            command = asdict(draft.controls(side))
            if legacy:
                del command["wheel_radii_m"]
            controls[side] = [command] * draft.step_count
        reconstructed = {
            "vehicle_config": asdict(draft.config),
            "environment": asdict(draft.environment),
            "initial_state": asdict(initial),
            "controls": controls,
            "output_step_s": draft.output_step_s,
            "equal_total_required": draft.equal_total_required,
        }
        if _canonical_json(reconstructed) != _canonical_json(inputs):
            raise ValueError("This saved setup uses inputs the lab cannot reproduce exactly.")
    except (KeyError, IndexError, TypeError, ArithmeticError) as error:
        raise ValueError("Incomplete or unsupported saved lab inputs.") from error
    return draft


# Drafts preserve the exact controls, including unfinished text. They are
# neither calculation results nor evidence that the source ID was verified.
_DRAFT_NAME = re.compile(r"Draft-[0-9]{4}-[0-9]{2}-[0-9]{2}_[0-9]{6}\.[0-9]{6}Z-[0-9a-f]{12}\.json")
_DRAFT_LIMIT = 64 * 1024


class DraftCleanupWarning(UserWarning):
    """Publication succeeded but an extra staging name may remain."""


def default_draft_directory() -> Path:
    return default_dynamics_run_directory().with_name("dynamics_drafts").absolute()


def _draft_name() -> str:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d_%H%M%S.%fZ")
    return f"Draft-{now}-{uuid4().hex[:12]}.json"


def _draft_bytes(name: str, fields: dict[str, str | bool], source: str | None) -> bytes:
    if source is not None and (type(source) is not str or not re.fullmatch("[0-9a-f]{64}", source)):
        raise ValueError("Invalid source comparison ID.")
    if type(fields) is not dict or not 1 <= len(fields) <= 128:
        raise ValueError("Expected 1 to 128 lab controls.")
    fields = fields.copy()
    for key, value in fields.items():
        if type(key) is not str or not re.fullmatch("[A-Za-z0-9_.]{1,96}", key):
            raise ValueError("Invalid lab control name.")
        if key in ("equal_total", "patch_enabled"):
            if type(value) is not bool:
                raise ValueError("Expected a checkbox value.")
        elif type(value) is not str or len(value) > 512 or "\x00" in value:
            raise ValueError("Each draft entry must be text of at most 512 characters.")
        else:
            value.encode("utf-8")  # Reject unpaired surrogates before JSON escaping.
    body = {
        "record_type": "four_wheel_settings_draft", "schema_version": 1,
        "name": name, "source_run_id": source, "fields": fields,
    }
    checksum = sha256(_canonical_json(body).encode("utf-8")).hexdigest()
    raw = (_canonical_json({**body, "sha256": checksum}) + "\n").encode("utf-8")
    if len(raw) > _DRAFT_LIMIT:
        raise ValueError("The draft exceeds 64 KiB.")
    return raw


def _check_directory(folder: Path) -> None:
    info = folder.lstat()
    if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("Expected a local draft directory.")


def _single_file(info: os.stat_result) -> bool:
    return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def list_drafts() -> list[Path]:
    """List local names newest first. Only opening a draft reads its contents."""
    folder = default_draft_directory()
    try:
        _check_directory(folder)
    except FileNotFoundError:
        return []
    paths = []
    for path in folder.iterdir():
        if _DRAFT_NAME.fullmatch(path.name):
            try:
                if _single_file(path.lstat()):
                    paths.append(path)
            except FileNotFoundError:
                continue
    return sorted(paths, key=lambda p: p.name, reverse=True)


def _remove_stage(path: Path, owner: os.stat_result) -> None:
    try:
        current = path.lstat()
    except FileNotFoundError:
        return
    if not os.path.samestat(current, owner):
        raise OSError("Staging file changed. Unrelated file retained.")
    path.unlink()


def _snapshot(path: Path) -> bytes:
    _check_directory(path.parent)
    before = path.lstat()
    if not _single_file(before):
        raise ValueError("Expected a local draft with no other links.")
    raw, _ = desktop._retained_bytes(path, _DRAFT_LIMIT)
    after = path.lstat()
    if not _single_file(after) or not os.path.samestat(before, after):
        raise ValueError("The draft changed while opening.")
    return raw


def save_draft(fields: dict[str, str | bool], source_run_id: str | None) -> Path:
    """Commit new settings beside the results directory, never over an existing name."""
    folder = default_draft_directory()
    destination = folder / _draft_name()
    raw = _draft_bytes(destination.name, fields, source_run_id)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    _check_directory(folder)
    stage = folder / f".draft-{uuid4().hex}.tmp"
    owner = None
    try:
        with stage.open("xb") as stream:
            owner = os.fstat(stream.fileno())
            if stream.write(raw) != len(raw):
                raise OSError("Incomplete draft write.")
            stream.flush()
            os.fsync(stream.fileno())
        if _snapshot(stage) != raw or not os.path.samestat(owner, stage.lstat()):
            raise OSError("Could not verify the draft before saving.")
        if os.name == "nt":
            os.rename(stage, destination)  # Windows refuses an existing name.
        else:
            os.link(stage, destination)  # POSIX rename would overwrite.
    except BaseException as error:
        if owner is not None:
            try:
                _remove_stage(stage, owner)
            except OSError as cleanup:
                error.add_note(f"Draft cleanup failed: {cleanup}")
        raise

    # Publication has occurred. Retain the user's edits if a remaining link
    # or any other readback failure would prevent reopening the saved draft.
    cleanup_failed = False
    if os.name != "nt":
        try:
            _remove_stage(stage, owner)
        except OSError:
            cleanup_failed = True
    try:
        if _snapshot(destination) != raw or not os.path.samestat(owner, destination.lstat()):
            raise ValueError
    except (OSError, ValueError) as error:
        raise OSError(
            "Draft written, but access could not be verified. "
            "Keep these inputs open and check the draft folder."
        ) from error
    if cleanup_failed:
        try:
            warnings.warn(
                "Draft saved and readable. Check the draft folder for a temporary file.",
                DraftCleanupWarning, stacklevel=2,
            )
        except DraftCleanupWarning:
            pass  # A warnings-as-errors policy cannot undo publication.
    return destination


def load_draft(
    path: Path, template: dict[str, str | bool],
) -> tuple[dict[str, str | bool], str | None]:
    """Read one exact local snapshot. Never coerce, fill or replay any control."""
    folder = default_draft_directory()
    if not isinstance(path, Path) or path.parent != folder or not _DRAFT_NAME.fullmatch(path.name):
        raise ValueError("Choose a saved lab draft from the local list.")
    try:
        raw = _snapshot(path)
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_reject_duplicate_keys)
        fields, source = data["fields"], data["source_run_id"]
        # Re-encoding binds every byte, including the filename, field types,
        # schema, digest and absence of extra result or telemetry sections.
        if _draft_bytes(path.name, fields, source) != raw:
            raise ValueError
    except (ValueError, KeyError, TypeError, RecursionError):
        raise ValueError("The draft is damaged or has an unsupported format.") from None
    if fields.keys() != template.keys() or any(type(v) is not type(template[k]) for k, v in fields.items()):
        raise ValueError("The draft does not match this lab's controls.")
    return fields, source


# Match DynamicsLab._build_inputs, including each wheel's adjacent A/B columns.
_PREVIEW_LABELS = {
    "maneuver.initial_speed_mps": "Starting speed (m/s)",
    "maneuver.steering_angle_deg": "Front steer (deg)",
    "maneuver.duration_s": "Duration (s)",
    "maneuver.output_step_s": "Output step (s)",
    **{
        f"torque.{side}.{i}": f"{side} {wheel} torque (N·m)"
        for i, wheel in enumerate(WHEEL_ABBREVIATIONS) for side in ("A", "B")
    },
    "equal_total": "Require equal total torque",
    "environment.wind_world_x_mps": "Wind world X (m/s)",
    "environment.wind_world_y_mps": "Wind world Y (m/s)",
    "environment.air_density_kgpm3": "Air density (kg/m³)",
    "environment.drag_area_m2": "Drag area CdA (m²)",
    "environment.base_friction_multiplier": "Base grip scale (×)",
    "patch_enabled": "Enable low-grip rectangle",
    "environment.x_min_m": "Patch X min (m)",
    "environment.x_max_m": "Patch X max (m)",
    "environment.y_min_m": "Patch Y min (m)",
    "environment.y_max_m": "Patch Y max (m)",
    "environment.patch_friction_multiplier": "Patch grip scale (×)",
    "config.mass_kg": "Mass (kg)",
    "config.yaw_inertia_kgm2": "Yaw inertia (kg·m²)",
    "config.cg_to_front_axle_m": "CG to front axle (m)",
    "config.cg_to_rear_axle_m": "CG to rear axle (m)",
    "config.front_track_m": "Front track (m)",
    "config.rear_track_m": "Rear track (m)",
    "config.wheel_radius_m": "Wheel radius (m)",
    "config.wheel_inertia_kgm2": "Wheel inertia (kg·m²)",
    "config.tire_mu": "Tire μ (unitless)",
    "config.longitudinal_stiffness_n_per_slip": "Longitudinal stiffness (N/slip)",
    "config.cornering_stiffness_n_per_rad": "Cornering stiffness (N/rad)",
}


def preview_rows(fields: dict[str, str | bool]) -> list[tuple[str, str]]:
    """Show loaded controls in form order, without parsing unfinished edits."""
    if fields.keys() - _PREVIEW_LABELS.keys():
        raise ValueError("This draft contains an unfamiliar lab control.")
    rows = []
    for key, label in _PREVIEW_LABELS.items():
        if key not in fields:
            continue
        value = fields[key]
        # Quoting distinguishes blank text, spaces and literal "Off" from
        # checkboxes. Escaping keeps each edit on one line even after a paste.
        if type(value) is bool:
            text = "On" if value else "Off"
        else:
            text = json.dumps(value, ensure_ascii=True)
        rows.append((label, text))
    return rows
