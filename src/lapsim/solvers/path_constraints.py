"""Vehicle-dependent speed constraints on a prescribed spatial track."""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from math import atan, isfinite
from numbers import Integral, Real
from operator import index
from struct import pack

import numpy as np
from scipy.optimize import brentq

from vehicle_model.aero import Aero
from vehicle_model.environment import (
    STANDARD_AIR_DENSITY_KGPM3,
    STANDARD_GRAVITY_MPS2,
)
from vehicle_model.mech.brakes import DEFAULT_MAXIMUM_BRAKE_PRESSURE_PSI
from vehicle_model.mech import Brakes, Chassis, Suspension, Tire
from vehicle_model.vehicle import Vehicle

from ..core.controls import Controls
from ..courses.spatial_track import SpatialTrack


class PathConstraintViolation(RuntimeError):
    """Raised when the vehicle cannot follow the prescribed path curvature."""


@dataclass(frozen=True, slots=True)
class PathConstraintProgressSnapshot:
    """Observed solver work; a braking pass is not a convergence estimate.

    ``completed_cells`` is exact within the named phase and pass. The cyclic
    braking sweep may converge on any pass up to ``maximum_passes``, so a UI
    must not turn that upper bound into a percentage or time remaining.
    """

    phase: str
    completed_cells: int
    cell_count: int
    pass_number: int | None
    maximum_passes: int


def _validate_cell_road_grip_multiplier(
    track: SpatialTrack, values: tuple[float, ...] | None,
) -> None:
    """Check an immutable schedule of absolute tire-grip multipliers."""

    if values is None:
        return
    if not isinstance(values, tuple) or len(values) != track.cell_count:
        raise ValueError("cell road grip must be a tuple with one value per track cell")
    if any(
        isinstance(value, bool) or not isinstance(value, Real)
        or not isfinite(value) or value <= 0.0
        for value in values
    ):
        raise ValueError("cell road grip values must be finite and positive")


def _checked_speed_limits(
    values: tuple[float, ...], expected: int, label: str,
) -> tuple[float, ...]:
    """Detach both the tuple and its numeric values from caller-owned objects."""
    if not isinstance(values, tuple):
        raise ValueError(f"{label} must be a tuple")
    values = tuple(values)
    if len(values) != expected:
        raise ValueError(f"{label} must contain one value per track cell")

    checked: list[float] = []
    for cell, value in enumerate(values):
        error = f"{label}[{cell}] must be a finite nonnegative real speed"
        if isinstance(value, bool) or not isinstance(value, Real):
            raise ValueError(error)
        try:
            if isinstance(value, np.generic):
                # Preserve scalar precision when the event adds its tolerance.
                dtype = np.dtype(type(value))
                if dtype.kind not in "iuf":
                    raise TypeError("expected a real numeric dtype")
                speed = dtype.type(value)
            else:
                speed = index(value) if isinstance(value, Integral) else float(value)
            probe = float(speed)
            # Conversion must not turn a nonzero real into a valid zero limit.
            valid = (
                isfinite(probe) and probe >= 0.0
                and (probe != 0.0 or value == 0)
            )
        except (ArithmeticError, TypeError, ValueError) as exc:
            raise ValueError(error) from exc
        if not valid:
            raise ValueError(error)
        checked.append(speed)
    return tuple(checked)


@dataclass(frozen=True, slots=True)
class PathSpeedConstraints:
    """Local corner limits and cyclic maximum-braking speed ceiling."""

    track: SpatialTrack
    local_corner_speed_mps: tuple[float, ...]
    braking_speed_ceiling_mps: tuple[float, ...]
    passes: int
    cell_road_grip_multiplier: tuple[float, ...] | None = None

    def __post_init__(self) -> None:
        expected = self.track.cell_count
        local = _checked_speed_limits(
            self.local_corner_speed_mps, expected, "Local limits",
        )
        braking = _checked_speed_limits(
            self.braking_speed_ceiling_mps, expected, "Braking ceilings",
        )
        _validate_cell_road_grip_multiplier(self.track, self.cell_road_grip_multiplier)
        object.__setattr__(self, "local_corner_speed_mps", local)
        object.__setattr__(self, "braking_speed_ceiling_mps", braking)


def _braking_key(
    successor: float, limit: float, curvature: float, length: float, grip: float,
) -> bytes | None:
    """No coercion, tolerance or aliasing of positive and negative zero."""
    values = successor, limit, curvature, length, grip
    if not all(type(value) is float and isfinite(value) for value in values):
        return None
    return pack("!5d", *values)


class PathConstraintSolver:
    """Precompute torque-profile-independent path speed ceilings."""

    _CYCLIC_SEAM_SAFETY_TOLERANCE_MPS = 1e-6
    # Only set by replay on a fresh solver. Never a serialized solver setting.
    _reuse_replay_bounds = False

    def __init__(
        self,
        *,
        convergence_tolerance_mps: float = 1e-5,
        maximum_passes: int = 500,
        maximum_entry_iterations: int = 40,
        steady_state_iterations: int = 50,
        gravity_mps2: float = STANDARD_GRAVITY_MPS2,
        air_density_kgpm3: float = STANDARD_AIR_DENSITY_KGPM3,
        maximum_brake_pressure_psi: float | None = DEFAULT_MAXIMUM_BRAKE_PRESSURE_PSI,
    ) -> None:
        if (
            isinstance(convergence_tolerance_mps, bool)
            or not isinstance(convergence_tolerance_mps, Real)
            or not isfinite(convergence_tolerance_mps)
            or convergence_tolerance_mps <= 0.0
        ):
            raise ValueError("convergence_tolerance_mps must be finite and positive")
        if (
            isinstance(maximum_passes, bool)
            or not isinstance(maximum_passes, Integral)
            or maximum_passes <= 0
        ):
            raise ValueError("maximum_passes must be a positive integer")
        if (
            isinstance(maximum_entry_iterations, bool)
            or not isinstance(maximum_entry_iterations, Integral)
            or maximum_entry_iterations <= 0
        ):
            raise ValueError("maximum_entry_iterations must be a positive integer")
        if (
            isinstance(steady_state_iterations, bool)
            or not isinstance(steady_state_iterations, Integral)
            or steady_state_iterations <= 0
        ):
            raise ValueError("steady_state_iterations must be a positive integer")
        if not isfinite(gravity_mps2) or gravity_mps2 <= 0.0:
            raise ValueError("gravity_mps2 must be finite and positive")
        if not isfinite(air_density_kgpm3) or air_density_kgpm3 <= 0.0:
            raise ValueError("air_density_kgpm3 must be finite and positive")
        if maximum_brake_pressure_psi is not None and (
            not isfinite(maximum_brake_pressure_psi)
            or maximum_brake_pressure_psi <= 0.0
        ):
            raise ValueError("maximum_brake_pressure_psi must be finite and positive")
        self.convergence_tolerance_mps = convergence_tolerance_mps
        self.maximum_passes = maximum_passes
        self.maximum_entry_iterations = maximum_entry_iterations
        self.steady_state_iterations = steady_state_iterations
        self.gravity_mps2 = gravity_mps2
        self.air_density_kgpm3 = air_density_kgpm3
        self.maximum_brake_pressure_psi = maximum_brake_pressure_psi

    def solve(
        self, track: SpatialTrack, vehicle: Vehicle, *,
        cell_road_grip_multiplier: tuple[float, ...] | None = None,
        progress_callback: Callable[[PathConstraintProgressSnapshot], None] | None = None,
    ) -> PathSpeedConstraints:
        """Calculate limits, optionally reporting observed work by solver stage."""

        _validate_cell_road_grip_multiplier(track, cell_road_grip_multiplier)
        if cell_road_grip_multiplier is None:
            return self._solve(track, vehicle, None, progress_callback)
        if not isinstance(vehicle.tire, Tire):
            raise TypeError("scheduled road grip requires the Tire model")
        reference_grip = vehicle.tire.road_grip_multiplier
        try:
            return self._solve(
                track, vehicle, cell_road_grip_multiplier, progress_callback,
            )
        finally:
            vehicle.tire.road_grip_multiplier = reference_grip

    def _solve(
        self, track: SpatialTrack, vehicle: Vehicle,
        cell_road_grip_multiplier: tuple[float, ...] | None,
        progress_callback: Callable[[PathConstraintProgressSnapshot], None] | None,
    ) -> PathSpeedConstraints:
        """Keep the uniform path's original arithmetic when no schedule exists."""

        if not track.closed:
            raise ValueError(
                "The endurance path-constraint solver requires a closed track"
            )
        vehicle.validate()
        report_stride = max(1, (track.cell_count + 99) // 100)

        def report(phase: str, completed_cells: int, pass_number: int | None) -> None:
            if progress_callback is not None and (
                completed_cells % report_stride == 0
                or completed_cells == track.cell_count
            ):
                progress_callback(PathConstraintProgressSnapshot(
                    phase=phase,
                    completed_cells=completed_cells,
                    cell_count=track.cell_count,
                    pass_number=pass_number,
                    maximum_passes=self.maximum_passes,
                ))

        if cell_road_grip_multiplier is None:
            if progress_callback is None:
                local_limits = [
                    self.local_corner_speed_limit_mps(vehicle, curvature_per_m)
                    for curvature_per_m in track.curvature_per_m
                ]
            else:
                local_limits = []
                for cell_index, curvature_per_m in enumerate(track.curvature_per_m):
                    local_limits.append(
                        self.local_corner_speed_limit_mps(vehicle, curvature_per_m)
                    )
                    report("local_limits", cell_index + 1, None)
        else:
            local_limits = []
            for cell_index, curvature_per_m in enumerate(track.curvature_per_m):
                vehicle.tire.road_grip_multiplier = cell_road_grip_multiplier[cell_index]
                local_limits.append(
                    self.local_corner_speed_limit_mps(vehicle, curvature_per_m)
                )
                if progress_callback is not None:
                    report("local_limits", cell_index + 1, None)
        ceilings = local_limits.copy()
        cell_lengths = track.cell_length_m

        # During a passive replay this sweep reads no pending suspension
        # estimates. A fresh seam evaluation below always rewrites them.
        previous: list[tuple[bytes, float] | None] | None = None
        if (
            type(self) is PathConstraintSolver and self._reuse_replay_bounds
            and progress_callback is None and cell_road_grip_multiplier is None
            and track.cell_count <= 5000
            and getattr(self._maximum_entry_speed_mps, "__func__", None) is _BUILTIN_ENTRY
        ):
            previous = [None for _ in range(track.cell_count)]

        for pass_number in range(1, index(self.maximum_passes) + 1):
            largest_change_mps = 0.0
            for cell_index in range(track.cell_count - 1, -1, -1):
                if cell_road_grip_multiplier is not None:
                    vehicle.tire.road_grip_multiplier = cell_road_grip_multiplier[cell_index]
                next_index = (cell_index + 1) % track.cell_count
                key = prior = None
                if previous is not None and type(vehicle.tire) is Tire:
                    key = _braking_key(
                        ceilings[next_index], local_limits[cell_index],
                        track.curvature_per_m[cell_index], cell_lengths[cell_index],
                        vehicle.tire.road_grip_multiplier,
                    )
                    prior = previous[cell_index]
                if prior is not None and prior[0] == key:
                    reachable_speed_mps = prior[1]
                else:
                    reachable_speed_mps = self._maximum_entry_speed_mps(
                        vehicle=vehicle,
                        next_speed_mps=ceilings[next_index],
                        local_speed_limit_mps=local_limits[cell_index],
                        curvature_per_m=track.curvature_per_m[cell_index],
                        cell_length_m=cell_lengths[cell_index],
                    )
                    if previous is not None:
                        previous[cell_index] = (
                            (key, reachable_speed_mps)
                            if key is not None and type(reachable_speed_mps) is float
                            and isfinite(reachable_speed_mps) else None
                        )
                new_speed_mps = min(
                    ceilings[cell_index],
                    local_limits[cell_index],
                    reachable_speed_mps,
                )
                largest_change_mps = max(
                    largest_change_mps,
                    ceilings[cell_index] - new_speed_mps,
                )
                ceilings[cell_index] = new_speed_mps
                if progress_callback is not None:
                    report(
                        "cyclic_braking", track.cell_count - cell_index,
                        pass_number,
                    )
            if largest_change_mps < self.convergence_tolerance_mps:
                # The descending sweep updates every cell using its already
                # updated successor, except the last cell, which reads cell 0
                # before cell 0 is updated. A loose convergence tolerance must
                # not certify that stale seam value as a feasible brake entry.
                last_index = track.cell_count - 1
                if cell_road_grip_multiplier is not None:
                    vehicle.tire.road_grip_multiplier = cell_road_grip_multiplier[last_index]
                seam_entry_mps = self._maximum_entry_speed_mps(
                    vehicle=vehicle,
                    next_speed_mps=ceilings[0],
                    local_speed_limit_mps=local_limits[last_index],
                    curvature_per_m=track.curvature_per_m[last_index],
                    cell_length_m=cell_lengths[last_index],
                )
                if (
                    ceilings[last_index]
                    <= seam_entry_mps + self._CYCLIC_SEAM_SAFETY_TOLERANCE_MPS
                ):
                    return PathSpeedConstraints(
                        track=track,
                        local_corner_speed_mps=tuple(local_limits),
                        braking_speed_ceiling_mps=tuple(ceilings),
                        passes=pass_number,
                        cell_road_grip_multiplier=cell_road_grip_multiplier,
                    )

        raise RuntimeError(
            f"Cyclic braking ceiling did not converge after {self.maximum_passes} passes"
        )

    def _maximum_entry_speed_mps(
        self,
        *,
        vehicle: Vehicle,
        next_speed_mps: float,
        local_speed_limit_mps: float,
        curvature_per_m: float,
        cell_length_m: float,
    ) -> float:
        """Solve the variable-deceleration distance equation conservatively."""

        use_direct_force_balance = (
            type(vehicle.aero) is Aero
            and type(vehicle.brakes) is Brakes
            and type(vehicle.chassis) is Chassis
            and type(vehicle.suspension) is Suspension
            and type(vehicle.tire) is Tire
            and vehicle.tire.longitudinal_slip_relaxation_length_m == 0.0
        )
        if use_direct_force_balance:
            pressure_psi = (
                1.0e9
                if self.maximum_brake_pressure_psi is None
                else self.maximum_brake_pressure_psi
            )
            front_brake_request_n, rear_brake_request_n = (
                vehicle.brakes.axle_force_requests_from_pressures_n(
                    pressure_psi,
                    pressure_psi,
                    vehicle.tire.rolling_radius_m,
                )
            )

            def direct_braking_acceleration_mps2(entry_speed_mps: float) -> float:
                curvature_sign = 1.0 if curvature_per_m >= 0.0 else -1.0
                requested_lateral_force_n = (
                    vehicle.mass_kg
                    * entry_speed_mps**2
                    * abs(curvature_per_m)
                )

                def loads_and_capacity(
                    lateral_force_n: float,
                    assumed_acceleration_mps2: float,
                ):
                    lateral_acceleration_mps2 = (
                        curvature_sign * lateral_force_n / vehicle.mass_kg
                    )
                    aero_forces = vehicle.aero_forces_n(
                        entry_speed_mps,
                        lateral_acceleration_mps2,
                        self.air_density_kgpm3,
                        curvature_per_m=curvature_per_m,
                    )
                    normal_loads_n = vehicle.suspension.tire_normal_loads_n(
                        vehicle.mass_kg,
                        self.gravity_mps2,
                        aero_forces,
                        vehicle.chassis,
                        longitudinal_acceleration_mps2=assumed_acceleration_mps2,
                        lateral_acceleration_mps2=lateral_acceleration_mps2,
                    )
                    lateral_capacity_n = sum(
                        vehicle.tire.lateral_force_capacity_n(load_n)
                        for load_n in normal_loads_n.all_n
                    )
                    return normal_loads_n, lateral_capacity_n, aero_forces

                def acceleration_for_assumption(
                    assumed_acceleration_mps2: float,
                ) -> float:
                    normal_loads_n, lateral_capacity_n, aero_forces = (
                        loads_and_capacity(
                            requested_lateral_force_n,
                            assumed_acceleration_mps2,
                        )
                    )
                    lateral_force_n = min(
                        requested_lateral_force_n,
                        lateral_capacity_n,
                    )
                    if requested_lateral_force_n > lateral_capacity_n:
                        lateral_force_n = brentq(
                            lambda force_n: force_n
                            - loads_and_capacity(
                                force_n,
                                assumed_acceleration_mps2,
                            )[1],
                            0.0,
                            requested_lateral_force_n,
                            xtol=1e-8,
                        )
                        normal_loads_n, lateral_capacity_n, aero_forces = (
                            loads_and_capacity(
                                lateral_force_n,
                                assumed_acceleration_mps2,
                            )
                        )

                    tire_states = vehicle.tire.calculate_forces(
                        normal_loads_n,
                        curvature_sign * lateral_force_n,
                        0.0,
                        front_brake_request_n,
                        rear_brake_request_n,
                        max(entry_speed_mps, 0.1),
                        1.0,
                        drive_axle=vehicle.drivetrain.driven_axle,
                    )
                    cornering_drag_force_n = (
                        vehicle.cornering_drag_coefficient
                        * lateral_force_n**2
                        / (
                            vehicle.mass_kg * self.gravity_mps2
                            + aero_forces.downforce_n
                        )
                    )
                    rolling_force_n = vehicle.rolling_resistance_coefficient * (
                        vehicle.mass_kg * self.gravity_mps2
                        + aero_forces.downforce_n
                    )
                    resistance_force_n = (
                        aero_forces.drag_n
                        + rolling_force_n
                        + cornering_drag_force_n
                    )
                    return (
                        tire_states.longitudinal_force_n - resistance_force_n
                    ) / vehicle.effective_longitudinal_mass_kg

                return brentq(
                    lambda acceleration_mps2: (
                        acceleration_mps2
                        - acceleration_for_assumption(acceleration_mps2)
                    ),
                    -100.0,
                    100.0,
                    xtol=1e-8,
                )

        def residual(entry_speed_mps: float) -> float:
            if use_direct_force_balance:
                acceleration_mps2 = direct_braking_acceleration_mps2(
                    entry_speed_mps
                )
                final_speed_squared_mps2 = (
                    entry_speed_mps**2
                    + 2.0 * acceleration_mps2 * cell_length_m
                )
                if final_speed_squared_mps2 < -1e-9:
                    return -(next_speed_mps**2)
                return max(final_speed_squared_mps2, 0.0) - next_speed_mps**2

            candidate = deepcopy(vehicle)
            candidate.gravity_mps2 = self.gravity_mps2
            candidate.air_density_kgpm3 = self.air_density_kgpm3
            candidate.speed_mps = entry_speed_mps
            candidate.longitudinal_acceleration_mps2 = 0.0
            candidate.lateral_acceleration_mps2 = entry_speed_mps**2 * curvature_per_m
            pressure_psi = (
                1.0e9
                if self.maximum_brake_pressure_psi is None
                else self.maximum_brake_pressure_psi
            )
            maximum_braking = Controls(
                front_brake_pressure_psi=pressure_psi,
                rear_brake_pressure_psi=pressure_psi,
                steering_angle_rad=atan(
                    curvature_per_m * candidate.chassis.wheelbase_m
                ),
            )
            try:
                candidate.update_state(maximum_braking, cell_length_m)
            except ValueError as error:
                if "stops before the end of the cell" in str(error):
                    return -(next_speed_mps**2)
                raise
            return candidate.speed_mps**2 - next_speed_mps**2

        lower_speed_mps = min(next_speed_mps, local_speed_limit_mps)
        upper_speed_mps = local_speed_limit_mps
        if residual(upper_speed_mps) <= 0.0:
            return upper_speed_mps
        for _ in range(self.maximum_entry_iterations):
            candidate_speed_mps = 0.5 * (lower_speed_mps + upper_speed_mps)
            if residual(candidate_speed_mps) <= 0.0:
                lower_speed_mps = candidate_speed_mps
            else:
                upper_speed_mps = candidate_speed_mps
        return lower_speed_mps

    def local_corner_speed_limit_mps(
        self, vehicle: Vehicle, curvature_per_m: float
    ) -> float:
        """Return the steady lateral-capacity speed bound for one path cell.

        This is independent of driver controls. Callers must separately check
        any combined longitudinal/lateral tire-force limitation.
        """
        vehicle_speed_limit_mps = vehicle.drivetrain.vehicle_speed_limit_mps
        absolute_curvature_per_m = abs(curvature_per_m)
        if absolute_curvature_per_m <= 1e-15:
            return vehicle_speed_limit_mps

        lower_speed_mps = 0.0
        upper_speed_mps = vehicle_speed_limit_mps
        for _ in range(self.steady_state_iterations):
            candidate_speed_mps = 0.5 * (lower_speed_mps + upper_speed_mps)
            lateral_acceleration_mps2 = (
                candidate_speed_mps**2 * absolute_curvature_per_m
            )
            aero_forces = vehicle.aero_forces_n(
                candidate_speed_mps,
                lateral_acceleration_mps2,
                self.air_density_kgpm3,
                curvature_per_m=curvature_per_m,
            )
            tire_normal_loads = vehicle.suspension.tire_normal_loads_n(
                vehicle.mass_kg,
                self.gravity_mps2,
                aero_forces,
                vehicle.chassis,
                lateral_acceleration_mps2=lateral_acceleration_mps2,
            )
            available_lateral_force_n = sum(
                vehicle.tire.lateral_force_capacity_n(normal_load_n)
                for normal_load_n in tire_normal_loads.all_n
            )
            required_lateral_force_n = (
                vehicle.mass_kg * candidate_speed_mps**2 * absolute_curvature_per_m
            )
            if required_lateral_force_n <= available_lateral_force_n:
                lower_speed_mps = candidate_speed_mps
            else:
                upper_speed_mps = candidate_speed_mps
        return lower_speed_mps


_BUILTIN_ENTRY = PathConstraintSolver._maximum_entry_speed_mps


__all__ = [
    "PathConstraintProgressSnapshot",
    "PathConstraintSolver",
    "PathConstraintViolation",
    "PathSpeedConstraints",
]
