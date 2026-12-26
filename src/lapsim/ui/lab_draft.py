"""Recover editable inputs from a four-wheel record already verified by lab_replay."""

from __future__ import annotations

from dataclasses import asdict
from math import degrees, inf, isfinite, nextafter, radians

from lapsim.dynamics import (
    PlanarEnvironment, PlanarRoad, PlanarState, PlanarVehicleConfig, RectangularGripPatch,
    WHEEL_NAMES,
)
from lapsim.experiments.dynamics_record import _canonical_json

from .dynamics_lab import ManeuverSettings, SYNTHETIC_CONFIG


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
