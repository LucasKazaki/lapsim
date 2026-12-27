"""Native, monochrome desktop interface for the LapSim model."""

from __future__ import annotations

from contextlib import nullcontext
from copy import deepcopy
from hashlib import sha256
import json
from math import ceil, cos, isfinite, sin
from pathlib import Path
import queue
import threading
import time
import tkinter as tk
from dataclasses import asdict, dataclass, field, replace
from threading import Condition, Lock, current_thread
from tkinter import filedialog, messagebox, simpledialog
from typing import TYPE_CHECKING, Any, Callable, Literal

import numpy as np
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
from matplotlib.figure import Figure
from matplotlib.patches import Rectangle

from lapsim.courses.course_bundle import CourseBundle
from lapsim.courses.spatial_track import SpatialTrack
from lapsim.events.endurance import LapProgressSnapshot
from lapsim.dynamics.conditions import (
    PlanarEnvironment, PlanarRoad, RectangularGripPatch,
)
from lapsim.dynamics.planar import PlanarState
from lapsim.experiments import LapRunSettings, RunRecord, capture_lap_run, default_run_directory
from lapsim.experiments.pose_run_record import PoseRunRecord, default_pose_run_directory
from lapsim.experiments.run_record import RunSaveReceipt
from lapsim.optimization.pose_driver import (
    PoseDriverRun, PoseDriverSample, PoseDriverSettings, run_pose_driver,
)
from lapsim.profiles import build_vehicle, browse_records, list_profiles
from lapsim.solvers.path_constraints import PathConstraintProgressSnapshot

from . import centerline_setup
from .comparison import summarize_lap
from .course_catalog import (
    COURSE_OPTIONS, DEFAULT_COURSE_ID, MAX_SAVED_COURSE_FILES,
    SYNTHETIC_DEMO_COURSE_ID,
    course_source_metadata, imported_course_spec, load_course,
    load_imported_course_catalog, solver_cell_count_for_course,
    solver_track_for_course,
)
from .driver_view import DriverCellDecision, DriverFrame, DriverPlayback
from .pose_driver_playback import PoseDriverLivePlayback, PoseDriverPlayback
from .garage import CAR_INPUT_KEYS, ProfileStore, SavedCarProfile, save_profile_copy
from .presets import VehicleSetup, make_prius_benchmark
from .simulation import (
    SpeedPeriodicPhaseSnapshot,
    apply_uniform_road_grip,
    endurance_run_config,
    path_solver_settings,
    prepare_one_lap_constraints,
    run_one_lap,
)


if TYPE_CHECKING:
    from .comparison_view import ComparisonView
    from .dynamics_lab import ManeuverSettings


FONT = ("Segoe UI", 10)
FONT_BOLD = ("Segoe UI", 10, "bold")
FONT_TITLE = ("Segoe UI", 16, "bold")
DESKTOP_MINIMUM = (984, 666)
CAR_FIELDS = (
    ("Mass", "mass_kg", "kg"),
    ("Net system power", "peak_power_kw", "kW"),
    ("Wheelbase", "wheelbase_m", "m"),
    ("Tire radius", "tire_radius_m", "m"),
    ("Tire friction μ", "tire_mu", "—"),
    ("Drag area CdA", "drag_area_m2", "m²"),
    ("Speed limit", "top_speed_kph", "km/h"),
)
SETUP_NOTICE = "Setup restored · Centerline · run a lap to calculate results"
PROFILE_COPY_NOTICE = "Copy saved · run again with the selected car"
DELETE_COPY_NOTICE = "Saved the edited copy and deleted the original."
DELETE_NOTICE = "Deleted the selected saved profile."
SAVE_NOTICE = "Saved a new car profile."
CHOOSE_CAR = "Choose car again"
RELOAD_NOTICE = "Garage reloaded. Inputs kept. Check selections and run again."
AI_SELECTION_MARGIN_S = 0.05
AI_ROAD_UNIFORM = "Uniform (default)"
AI_ROAD_PATCH = "One rectangular low-grip patch (assumed)"
AI_GRID_SENSITIVE_PREFIX = (
    "GRID-SENSITIVE · The fixed paths changed time order or crossed the "
    "selection margin on a finer grid. Their modeled time ranking is "
    "unresolved; the original-grid path and numbers remain displayed. "
    "Original-grid result: "
)
AI_GRID_SENSITIVE_CONTEXT = (
    "GRID-SENSITIVE · Displayed path, numbers, and saved rank are from the "
    "original grid; modeled time ranking unresolved."
)


def _ai_road_label(road: PlanarRoad | None, base_grip: float) -> str:
    if road is None or not road.patches:
        return f"Assumed uniform road grip {base_grip * 100:g}%."
    patch = road.patches[0]
    return (
        f"Assumed base grip {base_grip * 100:g}%; rectangle "
        f"x {patch.x_min_m:g}–{patch.x_max_m:g} m, "
        f"y {patch.y_min_m:g}–{patch.y_max_m:g} m at "
        f"{patch.friction_multiplier * 100:g}% of base."
    )
REFERENCE_DRIVER_NOTE = (
    "Reference-map playback: position and heading come from the "
    "distance-aligned x/y map; speed and lateral g come from the "
    "solved run. The ceiling is the next cell's braking limit, not "
    "the complete controller target. Positive battery kW means "
    "discharge; negative means charge. Boxes show accepted-cell "
    "values; the map is not a tracked vehicle pose."
)
POSE_DRIVER_NOTE = (
    "Synthetic four-wheel pose experiment: marker x/y and heading are "
    "integrated vehicle states. Time is only the 80 m pose-model duration. "
    "The reference line and 3 m half-width are assumed; no measured cones, "
    "full body overhang, battery, motor, or thermal model is included. "
    "The optional assumed lower-grip patch covers synthetic world x 36–55 m "
    "and y −3–16 m at 0.3× base grip. Neither condition uses measured dry or "
    "wet-road calibration. "
    "Lateral g holds a recorded pre-step evaluation over each control "
    "interval. The boxes show recorded pose controls and tracking values; endurance "
    "battery and force channels do not apply to this separate model."
)
POSE_SCENARIO_UNIFORM = "Uniform base grip (1.0×)"
POSE_SCENARIO_PATCH = "Assumed bend patch (0.3×)"
POSE_PREVIEW_MAX_CELL_M = 0.5


def _pose_preview_environment(scenario: str) -> PlanarEnvironment:
    if scenario == POSE_SCENARIO_UNIFORM:
        return PlanarEnvironment()
    if scenario == POSE_SCENARIO_PATCH:
        return PlanarEnvironment(road=PlanarRoad(patches=(
            RectangularGripPatch(36.0, 55.0, -3.0, 16.0, 0.3),
        )))
    raise ValueError(f"Unknown synthetic pose scenario: {scenario!r}")


def _course_geometry_warning(audit: Any) -> str | None:
    """Describe source-map inconsistencies without changing lap inputs."""

    details = []
    if audit.cells_with_chord_excess:
        details.append(
            f"{audit.cells_with_chord_excess:,} map segments exceed their "
            f"assigned travel distance ({audit.total_chord_excess_m:.1f} m "
            "combined excess)."
        )
    if (
        audit.curvature_minus_xy_turn_rad is not None
        and abs(audit.curvature_minus_xy_turn_rad) > 1e-6
    ):
        details.append(
            f"Curvature turns {audit.curvature_signed_turn_rad:.6g} rad versus "
            f"{audit.xy_signed_winding_rad:.6g} rad on the map."
        )
    if audit.maximum_arc_chord_mismatch_m > 1e-6:
        details.append(
            "A prescribed arc chord length differs from its map-cell chord "
            "length by up to "
            f"{audit.maximum_arc_chord_mismatch_m:.6g} m."
        )
    if (
        audit.curvature_integrated_closure_gap_m is not None
        and audit.curvature_integrated_closure_gap_m > 0.01
    ):
        details.append(
            "The integrated curvature path misses closure by "
            f"{audit.curvature_integrated_closure_gap_m:.6g} m."
        )
    if not details:
        return None
    return (
        "Course data mismatch: " + " ".join(details) + " The source map is a "
        "visual reference; default lap physics uses its separate distance "
        "and curvature data."
    )


def _saved_run_path(run_id: str) -> Path:
    """Resolve a content ID inside the local run directory."""

    if len(run_id) != 64 or any(character not in "0123456789abcdef" for character in run_id):
        raise ValueError("Saved run ID is not a SHA-256 content ID")
    return (default_run_directory() / f"{run_id}.json").resolve()


def _receipt_fields(receipt: RunSaveReceipt) -> dict[str, str | int]:
    return {
        "path": str(receipt.path),
        "run_id": receipt.run_id,
        "file_sha256": receipt.file_sha256,
        "byte_count": receipt.byte_count,
    }


def _verify_local_receipt(path: Path) -> str:
    """Run the CLI's retained-lap check against a local save, never a supplied path."""
    import re
    from lapsim.desktop import _invalid_retained_name, _retained_bytes, _retained_lap_report
    from lapsim.experiments.run_record import _MAX_RUN_RECORD_BYTES

    def unique(items: list[tuple[str, Any]]) -> dict[str, Any]:
        fields = dict(items)
        if len(fields) != len(items):
            raise ValueError("Duplicate receipt key")
        return fields

    if _invalid_retained_name(path):
        raise ValueError("Invalid receipt filename")
    data, _ = _retained_bytes(path, 256 * 1024)
    fields = json.loads(data.decode("utf-8"), object_pairs_hook=unique)
    if not isinstance(fields, dict) or set(fields) != {
        "path", "run_id", "file_sha256", "byte_count",
    }:
        raise ValueError("Invalid receipt fields")
    run_id, digest, size = fields["run_id"], fields["file_sha256"], fields["byte_count"]
    if not all(
        isinstance(pin, str) and re.fullmatch("[0-9a-f]{64}", pin)
        for pin in (run_id, digest)
    ) or type(size) is not int or not 0 < size <= _MAX_RUN_RECORD_BYTES:
        raise ValueError("Invalid receipt identity")

    # Resolve only the trusted directory. The retained reader checks the leaf
    # with lstat, including when it has been replaced with a symbolic link.
    source = default_run_directory().resolve() / f"{run_id}.json"
    if fields["path"] != str(source):
        raise ValueError("Not a receipt for this run directory")
    report = _retained_lap_report(source, run_id, digest, expected_bytes=size)
    if report["status"] != "passed":
        reason = report.get("failure")
        if reason in ("read", "input_changed", "byte_count", "file_sha256", "run_id"):
            return "Replay failed · original lap missing or changed. Check the receipt and saved lap."
        return "Replay failed · check that the lap completed and the model versions agree."
    replay = report["replay"]
    provenance = (
        "source and runtime match" if report["source_runtime_match"] is True
        else "source or runtime differs or could not be verified"
    )
    return (
        f"Replay passed · {replay['recorded_sample_count']} samples · "
        f"{len(replay['metrics'])} metrics · {provenance} · {run_id[:12]}"
    )


def _ai_trial_label(
    strategy: str | None, strength: float | None, *, ascii_x: bool = False,
) -> str:
    if strategy == "grip_detour":
        return "Grip-aware detour"
    if isinstance(strength, (int, float)) and not isinstance(strength, bool):
        return f"AI offset {strength:g}{'x' if ascii_x else '×'}"
    return "AI trial"


def _linked_ai_run_references(planning: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    """Name saved AI trials linked by the primary record."""

    references: list[tuple[str, str]] = []
    baseline = planning.get("baseline_record")
    if isinstance(baseline, dict) and isinstance(baseline.get("run_id"), str):
        references.append(("Geometric baseline", baseline["run_id"]))
    trials = planning.get("candidate_trials")
    if isinstance(trials, list):
        for trial in trials:
            if not isinstance(trial, dict) or not isinstance(trial.get("run_id"), str):
                continue
            label = _ai_trial_label(
                trial.get("strategy"), trial.get("offset_strength"),
            )
            references.append((label, trial["run_id"]))
    return tuple(references)


def _run_evidence_text(label: str, path: Path, record: dict[str, Any]) -> str:
    """Summarize the evidence limits and exact file for a saved run."""

    settings = record.get("settings", {})
    track = settings.get("track", {})
    source = track.get("source_course", {})
    profile = record.get("configuration", {})
    result = record.get("result", {})
    planning = settings.get("path_planning", {})
    conditions = settings.get("conditions", {})
    source_id = source.get("selected_course_id") or track.get("id") or "not recorded"
    source_kind = source.get("source_kind") or "not recorded"
    synthetic = "yes" if source_kind == "synthetic" else "no"
    boundary = source.get("boundary_status") or "not recorded"
    lines = [
        label,
        f"Record ID: {record['run_id']}",
        f"File: {path}",
        "Evidence: simulation model estimate; car validation is not established by this run",
        f"Profile: {profile.get('selected_profile_label') or 'not recorded'}",
        f"Result: {result.get('status') or 'not recorded'}",
        f"Source course: {source_id} ({source_kind}; synthetic: {synthetic})",
        f"Source boundary status: {boundary}",
        f"Solver path: {track.get('id') or 'not recorded'}; "
        f"{track.get('cell_count', 'unknown')} cells",
    ]
    source_corridor = source.get("source_cell_corridor")
    if isinstance(source_corridor, dict):
        lines.append(
            f"Source corridor: {source_corridor.get('status') or 'not recorded'}; "
            f"used by AI planner: {'yes' if source_corridor.get('used_by_ai_planner') else 'no'}"
        )
    if isinstance(conditions, dict):
        schedule = conditions.get("cell_road_grip_multiplier")
        base_grip = conditions.get("road_grip_multiplier")
        if isinstance(schedule, list) and schedule and isinstance(base_grip, (int, float)):
            lines.append(
                f"Road grip: assumed cellwise; base {base_grip:g}×; "
                f"cell range {min(schedule):g}–{max(schedule):g}×"
            )
        elif isinstance(base_grip, (int, float)):
            lines.append(f"Road grip: assumed uniform {base_grip:g}×")
    if isinstance(planning, dict) and planning.get("mode") == "experimental_racing_line":
        corridor = planning.get("corridor") or {}
        lines.append(
            "AI corridor: " + str(corridor.get("source") or "assumption not recorded")
        )
        lines.append(
            "AI rank status (saved original grid): "
            f"{planning.get('rank_status') or 'not recorded'}; "
            f"diagnostic only: {'yes' if planning.get('diagnostic_only') else 'no'}"
        )
        lines.append(
            "Optional finer-grid findings are not stored in this run record."
        )
        strategy = planning.get("selected_strategy") or planning.get("strategy")
        if isinstance(strategy, str):
            lines.append(f"AI path strategy: {strategy}")
        detour = planning.get("grip_detour_search")
        if isinstance(detour, dict) and isinstance(detour.get("status"), str):
            lines.append(
                f"Grip detour search: {detour['status']}; "
                f"{detour.get('reason') or 'no detail recorded'}"
            )
        road_condition = planning.get("road_condition")
        if isinstance(road_condition, dict) and road_condition.get("mode") == (
            "assumed_world_fixed_low_grip_rectangle"
        ):
            patches = road_condition.get("patches")
            if isinstance(patches, list) and patches and isinstance(patches[0], dict):
                patch = patches[0]
                fields = (
                    patch.get("x_min_m"), patch.get("x_max_m"),
                    patch.get("y_min_m"), patch.get("y_max_m"),
                    patch.get("friction_multiplier"),
                )
                if all(type(value) in (int, float) and np.isfinite(value)
                       for value in fields):
                    x_min, x_max, y_min, y_max, fraction = fields
                    lines.append(
                        "AI surface: assumed rectangle X "
                        f"{x_min:g}–{x_max:g} m, Y "
                        f"{y_min:g}–{y_max:g} m, "
                        f"{fraction * 100:g}% of base"
                    )
    return "\n".join(lines)


TRACE_OPTIONS = {
    "Speed": ("vehicle.speed_mps", 3.6, "km/h"),
    "Longitudinal acceleration": (
        "vehicle.longitudinal_acceleration_mps2", 1.0 / 9.80665, "g",
    ),
    "Lateral acceleration": (
        "vehicle.lateral_acceleration_mps2", 1.0 / 9.80665, "g",
    ),
    "Drive force": ("vehicle.drive_force_n", 0.001, "kN"),
    "Friction braking": ("vehicle.friction_braking_force_n", 0.001, "kN"),
    "Regenerative braking": (
        "vehicle.regenerative_braking_force_n", 0.001, "kN",
    ),
    "Driven tire slip": ("tire.driven_slip_percent", 1.0, "%"),
    "Battery power": ("battery.power_w", 0.001, "kW"),
}


DRIVER_CELL_BOXES = (
    ("path_speed_ceiling_mps", "NEXT ENTRY (km/h)", 3.6, ".1f"),
    ("motor_torque_request_nm", "MOTOR REQUEST (N·m)", 1.0, ".1f"),
    ("front_brake_pressure_psi", "FRONT BRAKE (psi)", 1.0, ".1f"),
    ("rear_brake_pressure_psi", "REAR BRAKE (psi)", 1.0, ".1f"),
    ("battery_power_w", "NET BATTERY (kW)", 0.001, "+.2f"),
    ("drive_force_n", "DRIVE FORCE (kN)", 0.001, ".2f"),
    ("friction_braking_force_n", "FRICTION BRAKE (kN)", 0.001, ".2f"),
    ("regenerative_braking_force_n", "REGEN BRAKE (kN)", 0.001, ".2f"),
    ("longitudinal_acceleration_mps2", "LONGITUDINAL (g)", 1.0 / 9.80665, "+.2f"),
)
POSE_DRIVER_BOX_TITLES = (
    "STEER FRONT (°)", "REAR DRIVE (N·m/wheel)",
    "BRAKE FL (N·m)", "BRAKE FR (N·m)", "CROSS-TRACK (m)",
    "HEADING ERROR (°)", "GRIP SAMPLE (×)", "ASSUMED SLACK (m)",
    "YAW RATE (°/s)",
)
POSE_DRIVER_BOX_FORMATS = (
    "+.1f", ".1f", ".1f", ".1f", "+.2f",
    "+.1f", ".2f", ".2f", "+.1f",
)


def _editable_car_text(setup: VehicleSetup) -> dict[str, str]:
    """Run and Save parse these strings as floats, so keep round-trip precision."""
    return {key: repr(getattr(setup, key)) for key in CAR_INPUT_KEYS}


def _profile_review_text(
    old: dict[str, SavedCarProfile], new: dict[str, SavedCarProfile], impacts: tuple[bool, ...],
) -> str:
    lines = ["Reload the saved car list from disk? Your entries stay in the window. No files will change."]
    if impacts[0]:
        lines.append("Your selected car changed or was removed. Keep its inputs as an unsaved Prius draft.")
    for slot, changed in zip(("A", "B"), impacts[1:], strict=True):
        if changed:
            lines.append(f"Choose comparison car {slot} again before comparing.")
    if any(impacts):
        lines.append("The affected selection will reset and current plots will clear. Saved laps are safe.")
    if not new:
        lines.append("There are no saved cars on disk.")
    for key, car in old.items():
        if key not in new:
            lines.append(f"\nRemoved: {car.name!r}")
    for key, car in new.items():
        prior = old.get(key)
        if prior is None:
            lines.append(f"\nAdded: {car.name!r}")
        elif car != prior:
            name = repr(car.name) if car.name == prior.name else f"{prior.name!r} → {car.name!r}"
            lines.append(f"\nChanged: {name}")
            for label, field, unit in CAR_FIELDS:
                if prior.inputs[field] != car.inputs[field]:
                    suffix = f" {unit}" if unit != "—" else ""
                    lines.append(f"  {label}: {prior.inputs[field]} → {car.inputs[field]}{suffix}")
    return "\n".join(lines)


class _LapStopped(Exception):
    """The Centerline worker acknowledged Stop before admitting a save."""


@dataclass
class _LapJob:
    """One launch, its exact terminal queue entry and Tk's close decision."""

    kind: str
    worker: threading.Thread | None = None
    terminal: tuple[str, Any, BaseException | None] | None = None
    prompting: bool = False
    closing: bool = False
    accepted: LapProgressSnapshot | None = None
    stop_requested: bool = False
    saving: bool = False
    stepping: bool = False
    paused: bool = field(default=False, init=False)
    # The bounded preview queue is lossy. Retain only this hold's publication
    # so a late preview cannot strand Step before its first Tk poll.
    step_update: tuple[str, str, Any, Any] | None = field(default=None, init=False, repr=False)
    preview_failed: bool = field(default=False, init=False)
    _decision: Condition = field(default_factory=Condition, repr=False)

    def _release(self) -> None:
        """Called with the decision lock. No advance credit survives this boundary."""
        self.paused = False
        self.step_update = None
        self._decision.notify_all()

    def wait_at_cell(self, snapshot: LapProgressSnapshot, publish: Callable[[], None]) -> None:
        """The solver thread owns this snapshot until Tk releases it."""
        with self._decision:
            self.accepted = snapshot
            self.paused = self.stepping and not self.stop_requested and not self.closing
        # Publish after arming the wait. A wakeup during publication must stick.
        try:
            publish()
            with self._decision:
                self._decision.wait_for(lambda: not self.paused)
        finally:
            with self._decision:
                self.paused = False
                self.step_update = None

    def advance(self, *, resume: bool = False) -> bool:
        with self._decision:
            if (
                not self.paused or self.prompting or self.closing or self.stop_requested
                or self.saving or self.terminal is not None
            ):
                return False
            if resume:
                self.stepping = False
            self._release()
            return True

    def finish_and_close(self) -> None:
        with self._decision:
            self.closing = True
            self.stepping = False
            self._release()

    def abort_steps(self) -> bool:
        """A lost Tk owner cannot authorize another cell, even inside a prompt."""
        with self._decision:
            if not self.stepping or self.saving or self.terminal is not None:
                return False
            self.stop_requested = True
            self._release()
            return True

    def request_stop(self) -> bool:
        """Tk can request cancellation until the worker commits to saving."""
        with self._decision:
            if (
                self.kind != "single" or self.prompting or self.closing
                or self.stop_requested or self.saving or self.terminal is not None
            ):
                return False
            self.stop_requested = True
            self._release()
            return True

    def check_stop(self, *, before_save: bool = False) -> None:
        # No Tk, simulation work or file I/O while holding this lock.
        with self._decision:
            if self.stop_requested:
                raise _LapStopped()
            if before_save:
                self.saving = True


class LapSimDesktop:
    """Build the Tk desktop application around the shared physics APIs."""

    _lap_job: _LapJob | None = None
    step_lap_button: tk.Button | None = None
    resume_lap_button: tk.Button | None = None
    _displayed_step: LapProgressSnapshot | None = None
    stop_lap_button: tk.Button | None = None
    # Direct readers use the bare queue. Once a window retires a managed lap,
    # an idle queue entry can never stand in for another launch.
    _has_retired_lap = False
    _dynamics_labs: tuple[Any, ...] = ()
    _opening_lab = False
    _receipt_dialog = False
    verify_lap_button: tk.Button | None = None
    open_comparison_button: tk.Button | None = None
    _comparison_view: ComparisonView | None = None
    _handling_result = False
    _root_close: str | None = None
    _lab_close_retry: tuple[Any, ...] = ()
    _setup_baseline: tuple[str, ...] | None = None
    _reviewed_setup: centerline_setup.ExitReview | None = None
    _checking_drafts = False
    _held_lap: tuple[_LapJob, tuple[str, Any, BaseException | None]] | None = None
    _profile_store_blocked = False
    _switching_profile = False
    profile_switch_dialog: tk.Toplevel | None = None
    delete_dialog: tk.Toplevel | None = None
    reload_profile_button: tk.Button | None = None
    save_setup_button: tk.Button | None = None
    restore_setup_button: tk.Button | None = None
    _car_baseline: tuple[str, ...] | None = None
    _reviewed_car: tuple[str, tuple[str, ...]] | None = None
    _saved_exit_copy: tuple[tuple[str, tuple[str, ...]], SavedCarProfile] | None = None

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("LapSim — Formula SAE Lap Simulator")
        self.compact_layout = False
        self._compact_options: dict[tk.Widget, dict[str, Any]] = {}

        self.course_options = list(COURSE_OPTIONS)
        self.imported_courses, load_warnings = load_imported_course_catalog(
            default_run_directory().parent / "courses"
        )
        self.course_load_warnings = list(load_warnings)
        for course_id, bundle in tuple(self.imported_courses.items()):
            spec = imported_course_spec(bundle)
            if any(option.label == spec.label for option in self.course_options):
                del self.imported_courses[course_id]
                self.course_load_warnings.append(
                    f"{course_id}: display label conflicts with another saved course"
                )
            else:
                self.course_options.append(spec)
        self.course_spec = COURSE_OPTIONS[0]
        self.course_var = tk.StringVar(value=self.course_spec.label)
        self.track = load_course(self.course_spec.course_id)
        self.course_source_json = json.dumps(
            course_source_metadata(self.course_spec, self.track),
            sort_keys=True, separators=(",", ":"), allow_nan=False,
        )
        self.course_geometry_audit = self.track.geometry_audit()
        self.result_queue: queue.Queue[tuple[str, Any, BaseException | None]] = (
            queue.Queue()
        )
        self.progress_queue: queue.Queue[tuple[str, str, Any, Any]] = queue.Queue(
            maxsize=1
        )
        self.pose_progress_queue: queue.Queue[
            tuple[Any, PoseDriverSample, PlanarState]
        ] = queue.Queue(maxsize=1)
        self.run_started_at = 0.0
        self.run_in_progress = False
        self.calculation_progress_text = tk.StringVar(value="Calculations · idle")
        self.cell_count_text = tk.StringVar(value="")
        self._calculation_progress_mode = "idle"
        self._calculation_progress_fraction = 0.0
        self._calculation_progress_tick = 0
        self._calculation_progress_after_id: str | None = None
        self.is_dark = tk.BooleanVar(value=False)
        self.profile_store = ProfileStore()
        self.saved_profiles: dict[str, SavedCarProfile] = {}
        self.builtin_profiles = {profile.profile_id: profile for profile in list_profiles()}
        self.profile_var = tk.StringVar()
        self.driving_mode_var = tk.StringVar(value="Centerline (default)")
        self.ai_half_width_var = tk.StringVar(value="2.0")
        self.ai_vehicle_width_var = tk.StringVar(value="1.8")
        self.ai_margin_var = tk.StringVar(value="0.2")
        self.ai_road_condition_var = tk.StringVar(value=AI_ROAD_UNIFORM)
        self.ai_patch_vars = {
            "x_min_m": tk.StringVar(value="36"),
            "x_max_m": tk.StringVar(value="55"),
            "y_min_m": tk.StringVar(value="-3"),
            "y_max_m": tk.StringVar(value="16"),
            "grip_percent_of_base": tk.StringVar(value="30"),
        }
        self.ai_road_menu: tk.OptionMenu | None = None
        self.ai_patch_entries: list[tk.Entry] = []
        self._displayed_ai_road: PlanarRoad | None = None
        self.ai_result_text = tk.StringVar(value="Select AI racing line to compare modeled paths.")
        self.ai_output_values: dict[str, tk.Label] = {}
        self.ai_entries: list[tk.Entry] = []
        self.ai_output_box: tk.LabelFrame | None = None
        self.ai_compare_button: tk.Button | None = None
        self.ai_grid_check_button: tk.Button | None = None
        self.ai_grid_check_text = tk.StringVar(value="")
        self.ai_grid_context_text = tk.StringVar(value="")
        self._ai_grid_window_contexts: list[tk.StringVar] = []
        self._ai_grid_check_inputs: tuple[Any, float] | None = None
        self._ai_grid_source_signature: tuple[str, ...] | None = None
        self._ai_grid_check_serial = 0
        self._path_comparison: tuple[Any, Any, tuple[float, float, float]] | None = None
        self._selected_path_track: Any = None
        self.compare_a_var = tk.StringVar()
        self.compare_b_var = tk.StringVar()
        self.trace_var = tk.StringVar(value="Speed")
        self.trace_axis_var = tk.StringVar(value="Distance")
        self.profile_display_to_id: dict[str, str] = {}
        self.profile_id_to_display: dict[str, str] = {}
        self.vehicle_label_var = tk.StringVar()
        self.input_help_var = tk.StringVar()
        self.inputs: dict[str, tk.StringVar] = {
            **{
                key: tk.StringVar(value=text)
                for key, text in _editable_car_text(VehicleSetup()).items()
            },
            "torque_request_percent": tk.StringVar(
                value=f"{VehicleSetup().torque_request_fraction * 100:.0f}"
            ),
            "road_grip_percent": tk.StringVar(value="100"),
            "solver_step_m": tk.StringVar(value="1.0"),
        }
        self.input_entries: list[tk.Entry] = []
        self.entry_by_key: dict[str, tk.Entry] = {}
        self.car_entries: dict[str, tk.Entry] = {}
        self.output_values: dict[str, tk.Label] = {}
        self.canvas: FigureCanvasTkAgg | None = None
        self.course_ax: Any = None
        self.speed_ax: Any = None
        self.figure: Figure | None = None
        self._pan_origin: tuple[
            float, float, tuple[float, float], tuple[float, float]
        ] | None = None
        self._last_result: Any = None
        self._displayed_road_grip_multiplier: float | None = None
        self._comparison_results: tuple[tuple[str, Any], tuple[str, Any]] | None = None
        self._active_tab = "Analysis"
        self.tab_buttons: dict[str, tk.Button] = {}
        self.driver_playback: DriverPlayback | None = None
        self.driver_canvas: tk.Canvas | None = None
        self.driver_play_button: tk.Button | None = None
        self.driver_replay_menu: tk.OptionMenu | None = None
        self.driver_replay_var = tk.StringVar(value="—")
        self.driver_replay_heading = tk.StringVar(value="Replay lap")
        self._driver_replay_runs: dict[str, tuple[str, Any, str, Any]] = {}
        self.driver_run_label = tk.StringVar(value="Run a lap to load playback")
        self.driver_note_var = tk.StringVar(value=REFERENCE_DRIVER_NOTE)
        self.pose_preview_status = tk.StringVar(value=(
            "Optional 80 m synthetic pose preview has not been run."
        ))
        self.pose_record_status = tk.StringVar(value=(
            "No synthetic trace saved or loaded."
        ))
        self.pose_scenario_var = tk.StringVar(value=POSE_SCENARIO_UNIFORM)
        self.pose_scenario_menu: tk.OptionMenu | None = None
        self._active_pose_scenario = POSE_SCENARIO_UNIFORM
        self.pose_offset_var = tk.StringVar(value="0.0")
        self.pose_offset_entry: tk.Entry | None = None
        self._active_pose_offset_m = 0.0
        self._active_pose_grid_label = ""
        self._active_pose_reference_label = "synthetic centerline (coherent arcs)"
        self.pose_ai_availability = tk.StringVar(value=(
            "Selected AI path preview requires an eligible candidate on the "
            "synthetic demo course."
        ))
        self.pose_preview_button: tk.Button | None = None
        self.pose_ai_preview_button: tk.Button | None = None
        self.pose_save_button: tk.Button | None = None
        self.pose_load_button: tk.Button | None = None
        self._latest_pose_run: PoseDriverRun | None = None
        self.driver_speed_var = tk.StringVar(value="1×")
        self.driver_progress_var = tk.DoubleVar(value=0.0)
        self.driver_values = {
            key: tk.StringVar(value="—")
            for key in ("time", "distance", "speed", "lateral", "heading")
        }
        self.driver_decision_values = {
            key: tk.StringVar(value="—")
            for key, _title, _scale, _format in DRIVER_CELL_BOXES
        }
        self.driver_decision_title_labels: list[tk.Label] = []
        self.driver_heading_title_label: tk.Label | None = None
        self.driver_decision_title = tk.StringVar(value="Solved cell values")
        self._live_decision: DriverCellDecision | None = None
        self._driver_playing = False
        self._driver_playback_time_s = 0.0
        self._driver_last_clock_s = 0.0
        self._driver_after_id: str | None = None
        self._owned_after_ids: set[str] = set()
        self._closed = False
        self._driver_updating_scale = False
        self._driver_look_ahead_m = 80.0
        self._driver_live_mode = False
        self._pose_live_mode = False
        self._driver_stream_active = False
        self._driver_preview_track: Any = None
        self._driver_live_update_serial = 0
        self._pending_input_invalidation = False
        self._result_generation = 0
        self._active_run_input_signature: tuple[str, ...] | None = None
        self._displayed_run_records: tuple[tuple[str, str], ...] = ()
        self._displayed_save_receipt: RunSaveReceipt | None = None
        self.saved_runs_button: tk.Button | None = None
        self._evidence_window: tk.Toplevel | None = None
        self._build_window()
        self.pose_scenario_var.trace_add(
            "write", lambda *_change: self._on_pose_scenario_change(),
        )
        self.pose_offset_var.trace_add(
            "write", lambda *_change: self._on_pose_offset_change(),
        )
        self._refresh_profile_menus()
        self._select_profile("prius_2026_le")
        self._apply_theme()
        # Finish initial layout/theme idle work before this window can close.
        self.root.update_idletasks()
        self._watch_run_inputs()
        self._setup_baseline = centerline_setup.run_text(self)
        self.root.protocol("WM_DELETE_WINDOW", self._request_close)
        self.root.bind("<Destroy>", self._on_root_destroy, add="+")
        self._schedule_after(100, self._poll_result)
        if self.course_load_warnings:
            self._schedule_after(150, self._show_course_load_warnings)

    def _schedule_after(
        self, delay_ms: int | None, callback: Callable[[], None],
    ) -> str | None:
        """Own a Tk callback so closing this window retires it."""

        if self._closed:
            return None
        after_id: str | None = None

        def invoke() -> None:
            if after_id is not None:
                self._owned_after_ids.discard(after_id)
            if not self._closed:
                callback()

        if delay_ms is None:
            after_id = self.root.after_idle(invoke)
        else:
            after_id = self.root.after(delay_ms, invoke)
        self._owned_after_ids.add(after_id)
        return after_id

    def _launch_or_close_blocked(self) -> bool:
        # Tk dialogs and widget construction may run nested callbacks.
        job = self._lap_job
        return (
            self._closed or self._opening_lab or self._handling_result or self._receipt_dialog
            or self._switching_profile
            or (self._comparison_view is not None and self._comparison_view.choosing)
            or self._root_close is not None
            or (job is not None and (job.prompting or job.closing))
        )

    def _retire_closed_labs(self) -> None:
        # Full clears the owner only after handling the matching result and
        # worker exit. Destruction alone cannot retire an unresolved comparison.
        if self._dynamics_labs:
            self._dynamics_labs = tuple(
                lab for lab in self._dynamics_labs
                if not lab._closed or lab._comparison is not None
            )

    def _failed_lab_closes(self) -> tuple[Any, ...]:
        # Full closes synchronously when idle. After a deferred close, its
        # poll restores _poll_id only if the window survived teardown.
        return tuple(
            lab for lab in self._dynamics_labs
            if not lab._closed and lab._close_requested
            and lab._comparison is None and lab._poll_id is not None
        )

    def _garage_snapshot(self) -> tuple[str, tuple[str, ...]] | None:
        if self._car_baseline is None:
            return None
        return self.profile_var.get(), self._car_text()

    def _validate_exit_copy(self, name: str) -> None:
        if self._profile_store_blocked:
            raise ValueError("Saved profiles unavailable. Repair the file and choose Review saved cars.")
        self.profile_store.validate_copy(name, self._read_vehicle_setup(), self.saved_profiles)

    def _verify_exit_copy(self) -> None:
        if self._saved_exit_copy is not None:
            if self._saved_exit_copy[1] not in self.profile_store.list_profiles():
                raise ValueError("Saved copy changed. Close again to review your Garage edits.")

    def _review_exit_edits(self, labs: tuple[Any, ...]) -> bool:
        """Collect decisions first. A veto in any window must leave every draft alone."""
        car = self._garage_snapshot()
        setup = centerline_setup.ExitReview.start(self)
        copy_name = None
        if car is not None and car[1] != self._car_baseline:
            if self._saved_exit_copy is None or self._saved_exit_copy[0] != car:
                self._saved_exit_copy = None
                choice = self._confirm_profile_switch(None, *car)
                if choice is None or self._garage_snapshot() != car:
                    return False
                if choice[0] == "save":
                    copy_name = choice[1]
        if self._reviewed_setup is not None and self._reviewed_setup.choice is not None:
            self._reviewed_setup.verify(self)
            setup = self._reviewed_setup
        elif not setup.plan(self):
            return False
        plans = []
        for lab in labs:
            plan = lab._plan_close_edits()
            if plan is None:
                return False
            plans.append((lab, plan))

        # Each modal runs a nested Tk event loop. Check all snapshots again
        # before writing even the first file or approving a discard.
        if self._closed or self._garage_snapshot() != car or any(
            lab._closed or lab._comparison is not None
            or (lab._draft_baseline is not None and lab._draft_fields() != plan[0])
            for lab, plan in plans
        ):
            return False
        # A child can fail to close after a save. Only reuse an approval
        # for that exact copy, reloaded after the last nested dialog.
        if self._saved_exit_copy is not None and self._saved_exit_copy[0] == car:
            self._verify_exit_copy()
        else:
            self._saved_exit_copy = None
        if copy_name is not None:
            self._validate_exit_copy(copy_name)
        if setup is self._reviewed_setup:
            setup.verify(self)
        else:
            setup.commit(self)
        for lab, plan in plans:
            if not lab._commit_close_edits(*plan):
                return False
        if self._garage_snapshot() != car:
            return False
        if car is not None and copy_name is not None:
            verified = save_profile_copy(
                self.profile_store, self.saved_profiles, copy_name, self._read_vehicle_setup()
            )
            saved, = (p for p in verified if p.profile_id not in self.saved_profiles)
            self._set_profile_menus(verified)
            self._saved_exit_copy = car, saved
        self._reviewed_setup = setup
        self._reviewed_car = car
        return self._garage_snapshot() == car

    def _resolve_lab_edits(self) -> bool:
        """Collect consent for all current forms before destroying any lab."""
        labs = tuple(lab for lab in self._dynamics_labs if not lab._closed)
        self._root_close = "requesting"
        for lab in labs:
            lab._root_review = lab._close_requested = True
        # Do not ask about edits already on their way to a complete save.
        # The lab polls own terminal handling, including worker exit and errors.
        if any(lab._comparison is not None or lab._poll_id is None for lab in labs):
            self._root_close = "waiting"
            self.status_text.set("Waiting for four-wheel results before reviewing edits…")
            return False
        approved = False
        self._switching_profile = True
        notice = "Close cancelled. Your edits are still open."
        try:
            approved = self._review_exit_edits(labs)
            return approved
        except (tk.TclError, OSError, ValueError, KeyError, ArithmeticError, TypeError) as error:
            notice = f"LapSim stayed open. {error}"
            return False
        finally:
            self._switching_profile = False
            self._checking_drafts = False
            for lab in labs:
                lab._root_review = False
                if not approved:
                    lab._desktop_disposing = False
                    lab._approved_draft = None
                    lab._close_requested = False
                    if not lab._closed and lab._comparison is None:
                        lab._resume_controls()
            if not approved:
                self._saved_exit_copy = self._reviewed_setup = None
                self._lab_close_retry = ()
                self._root_close = None
                self.status_text.set(notice)

    def _advance_root_close(self) -> None:
        """Only the first request and an explicit retry may call a lab's close."""
        if self._closed or self._root_close in ("requesting", "destroying"):
            return
        first = self._root_close is None
        if first or self._lab_close_retry:
            if any(lab._draft_prompting for lab in self._dynamics_labs):
                return
            self._checking_drafts = self._setup_baseline is not None or self._car_baseline is not None or any(
                not lab._closed and lab._draft_baseline is not None
                for lab in self._dynamics_labs
            )
        if self._checking_drafts:
            if not self._resolve_lab_edits():
                return
            first = True
        targets = self._dynamics_labs if first else self._lab_close_retry
        self._lab_close_retry = ()
        self._root_close = "requesting"
        try:
            # A close callback can finish a sibling's comparison. Capture every
            # owner and block Compare in all live labs before entering any Tk code.
            live = tuple((lab, lab._comparison) for lab in targets if not lab._closed)
            if first:
                for lab, _ in live:
                    lab._desktop_disposing = True
                    lab._close_requested = True
            for lab, owner in live:
                # Full handles its own deferred close. If it failed, only a new
                # operator request can retry it after the child poll unwinds.
                if lab._closed or lab._comparison is not owner:
                    continue
                if lab._poll_id is None or (not first and owner is not None):
                    continue
                try:
                    lab.close()
                except Exception:
                    # Isolate this window even if close failed before marking
                    # its intent. Only the child can retire its comparison.
                    lab._close_requested = True

            self._retire_closed_labs()
            if self._dynamics_labs:
                note = (
                    "A four-wheel lab could not close. Close LapSim again to retry."
                    if self._failed_lab_closes() else "Waiting for the four-wheel labs to close…"
                )
                if self.status_text.get() != note:
                    self.status_text.set(note)
                return
        finally:
            self._root_close = "waiting"
        if not self._closed:
            try:
                # A failed lab can close on its own between desktop polls.
                # Do not inherit a stale save decision on that path either.
                self._verify_exit_copy()
                if self._reviewed_setup is not None:
                    self._reviewed_setup.verify(self)
                if self._garage_snapshot() != self._reviewed_car:
                    raise ValueError("Garage edits changed. Close again to review them.")
            except (OSError, ValueError, tk.TclError, ArithmeticError, TypeError, KeyError) as error:
                self._saved_exit_copy = self._reviewed_setup = None
                self._root_close = None
                self.status_text.set(f"LapSim stayed open. {error}")
                return
            self._root_close = "destroying"
            self._held_lap = None
            self.root.destroy()

    def _request_close(self) -> None:
        """A normal window close never interrupts or restarts a lap."""
        if self._root_close == "waiting":
            if self._checking_drafts:
                return
            # A saved lap is already retired but still busy. Let the existing
            # tick consume one explicit request after child callbacks unwind.
            if not self._handling_result and not any(
                not lab._closed and lab._poll_id is None for lab in self._dynamics_labs
            ):
                self._lab_close_retry = self._failed_lab_closes()
            return
        if self._launch_or_close_blocked():
            return
        job = self._lap_job
        if job is None:
            if self.run_in_progress:
                self.status_text.set("Task in progress. Close again when it finishes.")
                return
            self._advance_root_close()
            return
        if job.stop_requested:
            self.status_text.set("Stopping lap. Close again when the worker exits.")
            return
        if job.kind in ("verify_receipt", "verify_comparison"):
            self.status_text.set("Replay in progress. Close again when it finishes.")
            return
        # A Tk question runs a nested event loop. Keep result handling pending
        # until the answer belongs to this same job.
        job.prompting = True
        try:
            self._sync_step_controls()
            finish = messagebox.askyesno(
                "Close LapSim?",
                "Finish this run and save the results before closing?\n\n"
                + ("Choose No to stay in step mode." if job.stepping else
                   "Choose No to keep LapSim open and continue the run."),
                default="no", parent=self.root,
            )
        finally:
            job.prompting = False
            if not self._closed:
                self._sync_step_controls()
        if finish and self._lap_job is job and not self._closed:
            job.finish_and_close()
            self._clear_step_map()
            self._sync_step_controls()
            if self.stop_lap_button is not None:
                self.stop_lap_button.configure(state="disabled")
            self.status_text.set("LapSim will close when this run finishes saving.")

    def _on_root_destroy(self, event: tk.Event) -> None:
        if event.widget is not self.root or self._closed:
            return
        self._closed = True
        if self._lap_job is not None:
            self._lap_job.abort_steps()
        self._driver_playing = False
        self._driver_after_id = None
        self._pending_input_invalidation = False
        pending = set(self._owned_after_ids)
        # Closing this root retires its entire Tcl interpreter. Matplotlib and
        # ttk also schedule idle callbacks, independently of our polling chain.
        try:
            pending.update(str(identifier) for identifier in self.root.tk.call("after", "info"))
        except tk.TclError:
            pass
        for after_id in pending:
            try:
                self.root.after_cancel(after_id)
            except tk.TclError:
                # Tk may already have retired a callback during destruction.
                pass
        self._owned_after_ids.clear()
        self._calculation_progress_after_id = None

    def _show_course_load_warnings(self) -> None:
        count = len(self.course_load_warnings)
        lines = "\n".join(self.course_load_warnings[:5])
        if count > 5:
            lines += f"\n...and {count - 5} more"
        messagebox.showwarning(
            "Saved courses skipped", lines, parent=self.root,
        )

    def _prepare_layout(self, width: int, height: int) -> None:
        """Keep the original styles for large windows and change only on a breakpoint."""
        # Negative sizes are Tk pixels. The compact controls share the same budget
        # as the plot and canvas, without changing global scaling or named fonts.
        self._large_text = self.root.winfo_fpixels("1i") > 110
        for widget in self._walk_widgets(self.root, exclude=self.tab_panels["Timed sessions · WIP"]):
            if not isinstance(widget, (
                tk.Button, tk.Checkbutton, tk.Entry, tk.Label, tk.LabelFrame, tk.Menubutton,
            )):
                continue
            options = self._compact_options.setdefault(widget, {})
            font = self.root.tk.splitlist(str(widget.cget("font")))
            size = -18 if "16" in font else -11 if "8" in font else -12
            if "Consolas" in font:
                size = -14
            family = "Consolas" if "Consolas" in font else "Segoe UI"
            if widget not in self.tab_buttons.values():
                options.setdefault("font", (family, size, "bold" if "bold" in font else "normal"))
            if isinstance(widget, (tk.Button, tk.Checkbutton, tk.Menubutton)):
                options.update(padx=4, pady=2, highlightthickness=1)
            elif isinstance(widget, tk.LabelFrame):
                options.update(padx=5, pady=3)
        self._ordinary_options = {
            widget: {key: widget.cget(key) for key in options}
            for widget, options in self._compact_options.items()
        }
        self._fit_layout(width, height)
        self.root.bind("<Configure>", self._on_desktop_resize, add="+")

    def _on_desktop_resize(self, event: tk.Event) -> None:
        if event.widget is self.root:
            self._fit_layout(event.width, event.height)

    def _fit_layout(self, width: int, height: int) -> None:
        compact = width < 1200 or height < 820 or self._large_text
        if compact == self.compact_layout:
            return
        self.compact_layout = compact
        styles = self._compact_options if compact else self._ordinary_options
        for widget, options in styles.items():
            widget.configure(**options)
        for name, button in self.tab_buttons.items():
            button.configure(font=self._tab_font(name == self._active_tab))

    def _tab_font(self, selected: bool) -> tuple[str, int] | tuple[str, int, str]:
        if self.compact_layout:
            return ("Segoe UI", -12, "bold" if selected else "normal")
        return FONT_BOLD if selected else FONT

    def _build_window(self) -> None:
        root = self.root
        # Window managers size the client, excluding frame, title bar and taskbar.
        width = max(DESKTOP_MINIMUM[0], min(1380, root.winfo_screenwidth() - 40))
        height = max(DESKTOP_MINIMUM[1], min(900, root.winfo_screenheight() - 102))
        root.minsize(*DESKTOP_MINIMUM)
        position = "+12+8" if width < 1380 or height < 900 else ""
        root.geometry(f"{width}x{height}{position}")
        header = self.header = tk.Frame(self.root, padx=10, pady=8)
        self._compact_options[header] = {"pady": 3}
        header.pack(fill="x")
        tk.Label(header, text="LapSim", font=FONT_TITLE).pack(side="left")
        tk.Label(
            header,
            text="FORMULA SAE · ENDURANCE LAP",
            font=("Segoe UI", 9),
            padx=14,
        ).pack(side="left", anchor="s", pady=3)
        tk.Checkbutton(
            header,
            text="Dark mode",
            variable=self.is_dark,
            command=self._apply_theme,
            font=FONT,
            padx=8,
        ).pack(side="right")
        tk.Button(
            header, text="Basic dynamics · bicycle", command=self._open_basic_dynamics,
            font=FONT, padx=8, pady=4,
        ).pack(side="right", padx=(0, 9))
        tk.Button(
            header, text="Four-wheel lab", command=self._open_dynamics_lab,
            relief="raised", bd=1, font=FONT,
        ).pack(side="right", padx=(0, 9))
        tk.Button(
            header, text="Simulator map", command=self._open_simulator_map,
            relief="raised", bd=1, font=FONT,
        ).pack(side="right", padx=(0, 9))

        main = tk.Frame(self.root, padx=10, pady=4)
        self._compact_options[main] = {"padx": 6, "pady": 2}
        main.pack(fill="both", expand=True)
        main.grid_columnconfigure(1, weight=1)
        main.grid_rowconfigure(0, weight=1)

        left = tk.Frame(main, width=390)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
        left.grid_propagate(False)
        left.grid_rowconfigure(0, weight=1)
        left.grid_columnconfigure(0, weight=1)
        left_canvas = self.settings_canvas = tk.Canvas(left, highlightthickness=0, bd=0)
        left_canvas.grid(row=0, column=0, sticky="nsew")
        left_scroll = tk.Scrollbar(left, orient="vertical", command=left_canvas.yview)
        self.settings_scrollbar = left_scroll
        left_scroll.grid(row=0, column=1, sticky="ns")
        left_canvas.configure(yscrollcommand=left_scroll.set)
        calculation_panel = tk.LabelFrame(
            left, text="Calculate", font=FONT_BOLD, padx=8, pady=6,
            bd=1, relief="solid",
        )
        calculation_panel.grid(row=1, column=0, columnspan=2, sticky="ew")
        self.calculation_panel = calculation_panel
        input_panel = tk.Frame(left_canvas)
        panel_window = left_canvas.create_window((0, 0), window=input_panel, anchor="nw")
        input_panel.bind(
            "<Configure>",
            lambda _event: left_canvas.configure(scrollregion=left_canvas.bbox("all")),
        )
        left_canvas.bind(
            "<Configure>",
            lambda event: left_canvas.itemconfigure(panel_window, width=event.width),
        )
        right = tk.Frame(main)
        right.grid(row=0, column=1, sticky="nsew")
        right.grid_rowconfigure(1, weight=1)
        right.grid_columnconfigure(0, weight=1)

        self._build_profiles(input_panel)
        self._build_inputs(input_panel)
        self._build_run_controls(calculation_panel)
        self._build_outputs(input_panel)
        # Follow the actual label width, including Windows text/display scaling
        # and the narrower grid spans beside course-import controls.
        for panel in (input_panel, calculation_panel):
            for widget in self._walk_widgets(panel):
                if isinstance(widget, tk.Label) and widget.winfo_pixels(widget.cget("wraplength")) > 0:
                    widget.bind("<Configure>", self._wrap_label_to_width, add="+")
        for widget in (left_canvas, input_panel, *self._walk_widgets(input_panel)):
            widget.bind(
                "<MouseWheel>",
                lambda event: left_canvas.yview_scroll(
                    -int(event.delta / 120), "units"
                ),
            )
            widget.bind("<Button-4>", lambda _event: left_canvas.yview_scroll(-1, "units"))
            widget.bind("<Button-5>", lambda _event: left_canvas.yview_scroll(1, "units"))
        self._build_workspace_tabs(right)

        self.footer_label = tk.Label(
            self.root,
            text=self._course_footer_text(),
            anchor="w",
            padx=10,
            pady=5,
            font=("Segoe UI", 9),
        )
        # Allocate the header and footer first. Only the workspace can shrink
        # when the charts request more height than a compact screen provides.
        self.footer_label.pack(side="bottom", fill="x", before=main)
        self._compact_options[self.footer_label] = {"pady": 2}
        self._prepare_layout(width, height)

    def _build_profiles(self, parent: tk.Widget) -> None:
        box = tk.LabelFrame(
            parent, text="Car profile", font=FONT_BOLD, padx=8, pady=7,
            bd=1, relief="solid",
        )
        box.pack(fill="x", pady=(0, 8))
        self.profile_menu = tk.OptionMenu(box, self.profile_var, "Loading profiles")
        self.profile_menu.configure(relief="raised", bd=1, anchor="w", font=FONT)
        self.profile_menu.pack(fill="x")
        self.profile_menu.bind("<Configure>", self._fit_menu_text, add="+")
        buttons = tk.Frame(box)
        buttons.pack(fill="x", pady=(5, 0))
        self.save_profile_button = tk.Button(buttons, text="Save current", command=self._save_profile)
        self.delete_profile_button = tk.Button(buttons, text="Delete saved", command=self._delete_profile)
        for index, action in enumerate((
            self.save_profile_button, self.delete_profile_button,
            tk.Button(buttons, text="Model notes", command=self._open_model_notes),
            tk.Button(buttons, text="Source data", command=self._open_source_browser),
        )):
            row, column = divmod(index, 2)
            buttons.grid_columnconfigure(column, weight=1, uniform="profile")
            action.grid(row=row, column=column, sticky="ew", padx=2, pady=1)
        self.reload_profile_button = tk.Button(
            buttons, text="Review saved cars…", command=self._reload_profiles
        )
        self.reload_profile_button.grid(row=2, column=0, columnspan=2, sticky="ew", padx=2, pady=1)
        self.save_setup_button = tk.Button(buttons, text="Save setup…", command=self._save_setup)
        self.restore_setup_button = tk.Button(buttons, text="Restore setup…", command=self._restore_setup)
        self.save_setup_button.grid(row=3, column=0, sticky="ew", padx=2, pady=1)
        self.restore_setup_button.grid(row=3, column=1, sticky="ew", padx=2, pady=1)
        self.profile_description = tk.Label(
            box, textvariable=self.input_help_var, anchor="w", justify="left",
            wraplength=355, font=("Segoe UI", 9),
        )
        self.profile_description.pack(fill="x", pady=(5, 0))
        self.profile_warning_label = tk.Label(
            box, text="", anchor="w", justify="left", wraplength=355, font=FONT_BOLD,
        )

    def _build_inputs(self, parent: tk.Widget) -> None:
        box = tk.LabelFrame(
            parent,
            text="Vehicle inputs",
            font=FONT_BOLD,
            padx=8,
            pady=8,
            bd=1,
            relief="solid",
        )
        box.pack(fill="x", pady=(0, 8))
        tk.Label(box, textvariable=self.vehicle_label_var, anchor="w", font=FONT_BOLD).grid(
            row=0, column=0, columnspan=3, sticky="ew", pady=(0, 3)
        )
        tk.Label(
            box,
            text="Car values are editable for Prius profiles. Run settings apply to all cars.",
            anchor="w",
            justify="left",
            wraplength=350,
        ).grid(row=1, column=0, columnspan=3, sticky="ew", pady=(0, 7))

        rows = (*CAR_FIELDS, ("Driver request", "torque_request_percent", "%"))
        self.input_entries.clear()
        for row, (label, key, unit) in enumerate(rows, start=2):
            tk.Label(box, text=label, anchor="w").grid(
                row=row, column=0, sticky="w", padx=(0, 6), pady=2
            )
            entry = tk.Entry(
                box,
                textvariable=self.inputs[key],
                width=13,
                justify="right",
                relief="solid",
                bd=1,
                font=FONT,
            )
            entry.grid(row=row, column=1, sticky="ew", pady=2)
            self.input_entries.append(entry)
            self.entry_by_key[key] = entry
            if key in CAR_INPUT_KEYS:
                self.car_entries[key] = entry
            tk.Label(box, text=unit, width=5, anchor="w").grid(
                row=row, column=2, sticky="w", padx=(5, 0), pady=2
            )
        box.grid_columnconfigure(1, weight=1)

        path_box = tk.LabelFrame(
            parent, text="Driving path", font=FONT_BOLD,
            padx=8, pady=8, bd=1, relief="solid",
        )
        path_box.pack(fill="x", pady=(0, 8), before=box)
        course = tk.Frame(path_box)
        course.grid(row=0, column=0, columnspan=3, sticky="ew", pady=(0, 5))
        course.grid_columnconfigure(1, weight=1)
        tk.Label(course, text="Course", anchor="w").grid(row=0, column=0, sticky="w", padx=(0, 5))
        self.course_menu = tk.OptionMenu(
            course, self.course_var, *(option.label for option in self.course_options),
            command=lambda label: self._select_course(str(label)),
        )
        self.course_menu.configure(relief="raised", bd=1, anchor="w", font=FONT)
        self.course_menu.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(3, 0))
        self.import_course_button = tk.Button(
            course, text="Import course…", command=self._choose_course_bundle,
            relief="raised", bd=1, font=FONT,
        )
        self.import_course_button.grid(row=0, column=1, sticky="e", padx=(5, 0))
        tk.Label(path_box, text="Mode", anchor="w").grid(row=1, column=0, sticky="w")
        self.driving_mode_menu = tk.OptionMenu(
            path_box, self.driving_mode_var,
            "Centerline (default)", "AI racing line (experimental)",
            command=lambda _value: self._on_driving_mode_change(),
        )
        self.driving_mode_menu.configure(relief="raised", bd=1, anchor="w", font=FONT)
        self.driving_mode_menu.grid(row=1, column=1, columnspan=2, sticky="ew", pady=(0, 5))
        tk.Label(path_box, text="Assumed road grip", anchor="w").grid(
            row=2, column=0, sticky="w", pady=2,
        )
        road_grip_entry = tk.Entry(
            path_box, textvariable=self.inputs["road_grip_percent"],
            width=11, justify="right", relief="solid", bd=1, font=FONT,
        )
        road_grip_entry.grid(row=2, column=1, sticky="ew", pady=2)
        self.entry_by_key["road_grip_percent"] = road_grip_entry
        tk.Label(path_box, text="%").grid(row=2, column=2, sticky="w", padx=(5, 0))
        for row, (label, variable) in enumerate((
            ("Assumed half-width", self.ai_half_width_var),
            ("Vehicle width", self.ai_vehicle_width_var),
            ("Safety margin", self.ai_margin_var),
        ), start=3):
            tk.Label(path_box, text=label, anchor="w").grid(row=row, column=0, sticky="w", pady=2)
            entry = tk.Entry(
                path_box, textvariable=variable, width=11, justify="right",
                relief="solid", bd=1, font=FONT,
            )
            entry.grid(row=row, column=1, sticky="ew", pady=2)
            self.ai_entries.append(entry)
            tk.Label(path_box, text="m").grid(row=row, column=2, sticky="w", padx=(5, 0))
        tk.Label(path_box, text="AI trial surface", anchor="w").grid(
            row=6, column=0, sticky="w", pady=2,
        )
        self.ai_road_menu = tk.OptionMenu(
            path_box, self.ai_road_condition_var,
            AI_ROAD_UNIFORM, AI_ROAD_PATCH,
            command=lambda _value: self._on_driving_mode_change(),
        )
        self.ai_road_menu.configure(relief="raised", bd=1, anchor="w", font=FONT)
        self.ai_road_menu.grid(row=6, column=1, columnspan=2, sticky="ew", pady=2)
        for selector in (self.course_menu, self.driving_mode_menu, self.ai_road_menu):
            selector.bind("<Configure>", self._fit_menu_text, add="+")
        for row, (label, key, unit) in enumerate((
            ("Patch X minimum", "x_min_m", "m"),
            ("Patch X maximum", "x_max_m", "m"),
            ("Patch Y minimum", "y_min_m", "m"),
            ("Patch Y maximum", "y_max_m", "m"),
            ("Patch grip of base", "grip_percent_of_base", "%"),
        ), start=7):
            tk.Label(path_box, text=label, anchor="w").grid(
                row=row, column=0, sticky="w", pady=2,
            )
            entry = tk.Entry(
                path_box, textvariable=self.ai_patch_vars[key], width=11,
                justify="right", relief="solid", bd=1, font=FONT,
            )
            entry.grid(row=row, column=1, sticky="ew", pady=2)
            self.ai_patch_entries.append(entry)
            tk.Label(path_box, text=unit).grid(
                row=row, column=2, sticky="w", padx=(5, 0),
            )
        path_box.grid_columnconfigure(1, weight=1)
        tk.Label(
            path_box,
            text=("AI mode uses a deterministic path optimizer and an assumed "
                  "uniform corridor. No measured course widths are available. "
                  "It uses Cell size (max) in Calculate for its path grid and "
                  "up to four geometry paths, with two "
                  "speed-seam passes per path. Its fourth path can follow "
                  "the selected car's eligible lap times. A lower-grip "
                  "rectangle can add one smooth detour and two more passes. "
                  "The optional rectangular surface reduces whole-cell grip "
                  "when a nominal wheel touches it; it is an assumed "
                  "sensitivity, not measured tire or road data. "
                  "Its rebuilt x/y course has different lap times from the "
                  "default source-curvature course. Smaller cells can take "
                  "longer. Synthetic straights/arcs retain their "
                  "exact geometry at 0.5 m or finer cells."),
            justify="left", anchor="w", wraplength=350, font=("Segoe UI", 9),
        ).grid(row=12, column=0, columnspan=3, sticky="ew", pady=(6, 0))
        self._on_driving_mode_change()

    def _build_run_controls(self, parent: tk.Widget) -> None:
        """Keep the run action and its progress visible while inputs scroll."""

        settings = tk.LabelFrame(
            parent, text="Calculation settings", font=FONT_BOLD,
            padx=6, pady=4, bd=1, relief="solid",
        )
        settings.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 5))
        tk.Label(settings, text="Cell size (max)").grid(
            row=0, column=0, sticky="w", padx=(0, 5),
        )
        cell_entry = tk.Entry(
            settings, textvariable=self.inputs["solver_step_m"], width=10,
            justify="right", relief="solid", bd=1, font=FONT,
        )
        cell_entry.grid(row=0, column=1, sticky="ew")
        self.entry_by_key["solver_step_m"] = cell_entry
        tk.Label(settings, text="m").grid(row=0, column=2, sticky="w", padx=(5, 0))
        tk.Label(settings, textvariable=self.cell_count_text, anchor="w").grid(
            row=1, column=0, columnspan=3, sticky="ew", pady=(3, 0),
        )
        settings.grid_columnconfigure(1, weight=1)
        self.inputs["solver_step_m"].trace_add(
            "write", lambda *_change: self._update_cell_count_hint(),
        )
        self._update_cell_count_hint()

        self.run_button = tk.Button(
            parent,
            text="Run one lap",
            command=self._start_run,
            relief="raised",
            bd=1,
            padx=8,
            pady=5,
            font=FONT_BOLD,
        )
        self.run_button.grid(row=1, column=0, sticky="ew", padx=(0, 4), pady=(0, 3))
        self.saved_runs_button = tk.Button(
            parent,
            text="Saved run details",
            command=self._open_saved_run_details,
            state="disabled",
            relief="raised",
            bd=1,
            padx=8,
            pady=5,
            font=FONT,
        )
        self.saved_runs_button.grid(row=1, column=1, sticky="ew", pady=(0, 3))
        self.step_lap_button = tk.Button(
            parent, text="Step lap", command=self._step_lap, bd=1, font=FONT,
        )
        self.step_lap_button.grid(row=2, column=0, sticky="ew", padx=(0, 4), pady=(0, 3))
        self.resume_lap_button = tk.Button(
            parent, text="Resume lap", command=self._resume_lap, state="disabled", bd=1, font=FONT,
        )
        self.resume_lap_button.grid(row=2, column=1, sticky="ew", pady=(0, 3))
        tk.Label(parent, text="Calculation progress", anchor="w", font=FONT_BOLD).grid(
            row=3, column=0, sticky="ew", pady=(2, 0),
        )
        self.stop_lap_button = tk.Button(
            parent, text="Stop lap", command=self._stop_lap, state="disabled",
            relief="raised", bd=1, font=FONT,
        )
        self.stop_lap_button.grid(row=3, column=1, sticky="ew", pady=(2, 0))
        tk.Label(
            parent, textvariable=self.calculation_progress_text,
            anchor="w", justify="left", wraplength=350,
        ).grid(row=4, column=0, columnspan=2, sticky="ew", pady=(3, 2))
        self.calculation_progress_bar = tk.Canvas(
            parent, height=15, bd=1, relief="solid", highlightthickness=0,
        )
        self.calculation_progress_bar.grid(
            row=5, column=0, columnspan=2, sticky="ew",
        )
        self.calculation_progress_bar.bind(
            "<Configure>", lambda _event: self._draw_calculation_progress(),
        )
        self.status_text = tk.StringVar(value="Ready")
        self.status_label = tk.Label(
            parent,
            textvariable=self.status_text,
            anchor="w",
            justify="left",
            wraplength=350,
        )
        self.status_label.grid(row=6, column=0, columnspan=2, sticky="ew", pady=(4, 0))
        self.verify_lap_button = tk.Button(
            parent, text="Verify saved lap…", font=FONT, command=self._verify_saved_lap,
        )
        self.verify_lap_button.grid(row=7, column=0, sticky="ew", padx=(0, 4), pady=(5, 0))
        self.open_comparison_button = tk.Button(
            parent, text="Open comparison…", font=FONT, command=self._open_comparison,
        )
        self.open_comparison_button.grid(row=7, column=1, sticky="ew", pady=(5, 0))
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_columnconfigure(1, weight=1)

    def _update_cell_count_hint(self) -> None:
        try:
            cell_size_m = float(self.inputs["solver_step_m"].get())
            if not np.isfinite(cell_size_m) or not 0.0 < cell_size_m <= self.track.length_m:
                raise ValueError("invalid cell size")
            count = solver_cell_count_for_course(
                self.course_spec.course_id, self.track, cell_size_m,
            )
            if count > 5000:
                raise ValueError("requested solver grid exceeds the compute cap")
        except (ValueError, OverflowError):
            self.cell_count_text.set("Enter a valid size within the 5,000-cell limit")
        else:
            description = f"Centerline grid: {count:,} cells"
            if self._ai_mode_selected():
                description += " · AI grid varies"
            self.cell_count_text.set(description)

    def _set_displayed_run_records(
        self, records: tuple[tuple[str, str], ...],
        *, receipt: RunSaveReceipt | None = None,
    ) -> None:
        if receipt is not None and (
            not isinstance(receipt, RunSaveReceipt)
            or records != (("Lap result", receipt.run_id),)
        ):
            receipt = None
        changed = (
            records != self._displayed_run_records
            or receipt is not self._displayed_save_receipt
        )
        if changed and self._evidence_window is not None:
            try:
                if self._evidence_window.winfo_exists():
                    self._evidence_window.destroy()
            except tk.TclError:
                pass
            self._evidence_window = None
        self._displayed_run_records = records
        self._displayed_save_receipt = receipt
        if self.saved_runs_button is not None:
            self.saved_runs_button.configure(
                state="normal" if records and not self.run_in_progress else "disabled"
            )

    def _save_lap_receipt(
        self, window: tk.Toplevel, receipt: RunSaveReceipt, guidance: tk.Label,
    ) -> None:
        from lapsim.desktop import _publish_lap_report, _retained_destination

        def current() -> bool:
            return (
                not self._launch_or_close_blocked() and not self.run_in_progress
                and self._evidence_window is window and window.winfo_exists()
                and self._displayed_save_receipt is receipt
                and self._displayed_run_records == (("Lap result", receipt.run_id),)
            )

        if not current():
            return
        self._receipt_dialog = True
        try:
            name = filedialog.asksaveasfilename(
                parent=window, title="Save original lap receipt to a new file",
                initialfile=f"{receipt.run_id[:12]}.receipt.json",
                defaultextension=".json", filetypes=(("Lap receipt", "*.json"),),
            )
        finally:
            self._receipt_dialog = False
        if not name or not current():
            return
        try:
            dest = _retained_destination(Path(name))
            if dest == receipt.path:
                raise ValueError("Reserved lap path")
            _publish_lap_report(dest, _receipt_fields(receipt))
        except (OSError, ValueError, RuntimeError):
            guidance.configure(text=(
                "Could not save the receipt. Use an unused filename on a writable local drive."
            ))
        else:
            guidance.configure(text=(
                "Receipt saved. Choose Verify saved lap… for completed laps, even after a restart."
            ))

    def _open_comparison(self) -> None:
        """Keep historical verification separate from the current lap and its inputs."""
        if self._launch_or_close_blocked() or self.run_in_progress:
            return
        view = self._comparison_view
        if view is None or not view.window.winfo_exists():
            from .comparison_view import ComparisonView

            rows = self._displayed_run_records
            initial = None
            if tuple(label for label, _ in rows) == ("Car A", "Car B"):
                initial = (rows[0][1], rows[1][1])
            self._receipt_dialog = True
            try:
                view = ComparisonView(self.root, self._start_comparison_check, initial)
                self._comparison_view = view
            finally:
                self._receipt_dialog = False
        view.present()

    def _start_comparison_check(self, a: str, b: str) -> None:
        view = self._comparison_view
        if view is None or not view.window.winfo_exists() or self._launch_or_close_blocked():
            return
        if self.run_in_progress:
            if self._lap_job is None or self._lap_job.kind != "verify_comparison":
                view.finish(None, "Another task is running. Verify the pair after it finishes.")
            return
        view.busy(True)
        self._set_busy(True)
        self.status_text.set("Verifying both saved comparison laps…")
        self._start_lap_worker(
            "verify_comparison", target=self._calculate_comparison_check, args=(a, b),
        )

    def _calculate_comparison_check(self, a: str, b: str) -> None:
        try:
            from .comparison_replay import verify_comparison

            report = verify_comparison(a, b)
        except Exception as error:
            self._post_lap_result(("verify_comparison", None, error))
        else:
            self._post_lap_result(("verify_comparison", report, None))

    def _verify_saved_lap(self) -> None:
        if self._launch_or_close_blocked() or self.run_in_progress:
            return
        self._receipt_dialog = True
        try:
            name = filedialog.askopenfilename(
                parent=self.root, title="Choose a saved Centerline receipt",
                filetypes=(("Lap receipt", "*.json"),),
            )
        finally:
            self._receipt_dialog = False
        if not name or self._launch_or_close_blocked() or self.run_in_progress:
            return
        self._set_busy(True)
        self.status_text.set("Verifying the saved Centerline lap…")
        self._start_lap_worker(
            "verify_receipt", target=self._calculate_receipt_check, args=(Path(name),),
        )

    def _calculate_receipt_check(self, path: Path) -> None:
        try:
            message = _verify_local_receipt(path)
        except Exception as error:
            self._post_lap_result(("verify_receipt", None, error))
        else:
            self._post_lap_result(("verify_receipt", message, None))

    def _open_saved_run_details(self) -> None:
        if not self._displayed_run_records or self.run_in_progress:
            return
        if self._evidence_window is not None:
            try:
                if self._evidence_window.winfo_exists():
                    self._evidence_window.lift()
                    return
            except tk.TclError:
                pass
            self._evidence_window = None
        receipt = getattr(self, "_displayed_save_receipt", None)
        available: RunSaveReceipt | None = None
        pending = list(self._displayed_run_records)
        displayed: set[str] = set()
        sections: list[str] = []
        while pending:
            label, run_id = pending.pop(0)
            if run_id in displayed:
                continue
            displayed.add(run_id)
            try:
                path = _saved_run_path(run_id)
                if receipt is not None and (
                    receipt.run_id != run_id or str(receipt.path) != str(path)
                ):
                    raise ValueError("Original save receipt does not match the requested file")
                loaded = RunRecord.load(path)
                if loaded.run_id != run_id:
                    raise ValueError("Saved record ID does not match the requested ID")
                record = loaded.to_dict()
            except (OSError, ValueError, TypeError) as error:
                sections.append(f"{label}\nRecord ID: {run_id}\nCould not read saved run: {error}")
                continue
            if receipt is not None:
                available = receipt
                sections.append(
                    "Original Centerline save (copy JSON before changing results)\n"
                    + json.dumps(_receipt_fields(receipt))
                )
            sections.append(_run_evidence_text(label, path, record))
            if label == "AI result":
                planning = record.get("settings", {}).get("path_planning", {})
                if isinstance(planning, dict):
                    pending.extend(_linked_ai_run_references(planning))

        window = tk.Toplevel(self.root)
        self._evidence_window = window
        window.title("Saved run evidence")
        window.geometry("800x510")
        window.minsize(560, 330)
        body = tk.Frame(window, padx=10, pady=10)
        body.pack(fill="both", expand=True)
        title = tk.Label(
            body, text="Saved run evidence", font=FONT_TITLE, anchor="w",
        )
        title.pack(fill="x", pady=(0, 4))
        guidance = tk.Label(
            body,
            text="Full record IDs and files for the result currently shown. Select text to copy it.",
            anchor="w", justify="left", wraplength=750,
        )
        guidance.pack(fill="x", pady=(0, 8))
        grid_warning = tk.Label(
            body, textvariable=self._window_ai_grid_context(window), font=FONT_BOLD,
            anchor="w", justify="left", wraplength=750,
        )
        grid_warning.pack(fill="x", pady=(0, 4))
        if available is not None:
            guidance.configure(text=(
                "The receipt contains the local file path. Keep the original lap in place. "
                "Only completed Centerline laps can be verified."
            ))
            tk.Button(
                body, text="Save receipt…",
                command=lambda: self._save_lap_receipt(window, available, guidance),
            ).pack(anchor="w", pady=(0, 6))
        scroll = tk.Scrollbar(body)
        scroll.pack(side="right", fill="y")
        details = tk.Text(
            body, wrap="word", font=("Consolas", 10), relief="solid", bd=1,
            yscrollcommand=scroll.set,
        )
        details.pack(side="left", fill="both", expand=True)
        scroll.configure(command=details.yview)
        details.insert("1.0", "\n\n".join(sections))
        details.configure(state="disabled")
        background, foreground = self._theme_colors()
        for widget in (window, body, title, guidance, grid_warning, details):
            widget.configure(background=background)
        for widget in (title, guidance, grid_warning, details):
            widget.configure(foreground=foreground)
        details.configure(selectbackground=foreground, selectforeground=background)

    def _build_outputs(self, parent: tk.Widget) -> None:
        box = tk.LabelFrame(
            parent,
            text="Lap outputs",
            font=FONT_BOLD,
            padx=7,
            pady=7,
            bd=1,
            relief="solid",
        )
        box.pack(fill="x", pady=(0, 8))
        outputs = (
            ("Lap time", "lap_time", "s"),
            ("Peak speed", "peak_speed", "km/h"),
            ("Average speed", "average_speed", "km/h"),
            ("Distance", "distance", "m"),
            ("Net energy*", "energy", "kWh"),
            ("Peak lateral", "lateral_g", "g"),
            ("Lap entry speed", "entry_speed", "km/h"),
            ("Lap exit speed", "exit_speed", "km/h"),
        )
        for index, (label, key, unit) in enumerate(outputs):
            row, column = divmod(index, 2)
            card = tk.Frame(box, bd=1, relief="solid", padx=5, pady=4)
            card.grid(row=row, column=column, sticky="ew", padx=2, pady=2)
            tk.Label(card, text=f"{label} ({unit})", anchor="w", font=("Segoe UI", 9)).pack(
                fill="x"
            )
            value = tk.Label(
                card,
                text="—",
                anchor="e",
                padx=5,
                pady=3,
                relief="solid",
                bd=1,
                font=("Consolas", 13, "bold"),
            )
            value.pack(fill="x", pady=(2, 0))
            self.output_values[key] = value
        box.grid_columnconfigure(0, weight=1, uniform="output")
        box.grid_columnconfigure(1, weight=1, uniform="output")
        tk.Label(
            box,
            text=(
                "*Equivalent battery model; not measured Prius fuel or battery use. "
                "Default centerline is one initial-condition pass. AI comparison "
                "closes seam speed only; neither is full-state periodic."
            ),
            anchor="w",
            justify="left",
            wraplength=315,
            font=("Segoe UI", 9),
        ).grid(row=4, column=0, columnspan=2, sticky="ew", padx=2, pady=(5, 0))

        self.ai_output_box = tk.LabelFrame(
            parent, text="Experimental path comparison", font=FONT_BOLD,
            padx=7, pady=7, bd=1, relief="solid",
        )
        for index, (label, key, unit) in enumerate((
            ("Geometric centerline", "baseline", "s"),
            ("Best tested AI path", "candidate", "s"),
            ("Candidate − centerline", "difference", "s"),
            ("Displayed path length", "length", "m"),
        )):
            row, column = divmod(index, 2)
            card = tk.Frame(self.ai_output_box, bd=1, relief="solid", padx=5, pady=4)
            card.grid(row=row, column=column, sticky="ew", padx=2, pady=2)
            tk.Label(card, text=f"{label} ({unit})", anchor="w", font=("Segoe UI", 9)).pack(fill="x")
            value = tk.Label(
                card, text="—", anchor="e", padx=5, pady=3,
                relief="solid", bd=1, font=("Consolas", 13, "bold"),
            )
            value.pack(fill="x", pady=(2, 0))
            self.ai_output_values[key] = value
        self.ai_output_box.grid_columnconfigure(0, weight=1, uniform="ai_output")
        self.ai_output_box.grid_columnconfigure(1, weight=1, uniform="ai_output")
        tk.Label(
            self.ai_output_box, textvariable=self.ai_result_text,
            anchor="w", justify="left", wraplength=345,
            font=("Segoe UI", 9),
        ).grid(row=2, column=0, columnspan=2, sticky="ew", padx=2, pady=(5, 0))
        self.ai_compare_button = tk.Button(
            self.ai_output_box, text="Compare path numbers",
            command=self._show_path_comparison, state="disabled",
            relief="raised", bd=1,
        )
        self.ai_compare_button.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        self.ai_grid_check_button = tk.Button(
            self.ai_output_box, text="Check finer grid (optional)",
            command=self._start_ai_grid_check, state="disabled",
            relief="raised", bd=1,
        )
        self.ai_grid_check_button.grid(
            row=4, column=0, columnspan=2, sticky="ew", pady=(5, 0),
        )
        tk.Label(
            self.ai_output_box, textvariable=self.ai_grid_check_text,
            anchor="w", justify="left", wraplength=345,
            font=("Segoe UI", 9),
        ).grid(row=5, column=0, columnspan=2, sticky="ew", padx=2, pady=(4, 0))

    def _build_workspace_tabs(self, parent: tk.Widget) -> None:
        tab_bar = tk.Frame(parent)
        tab_bar.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        for index, name in enumerate(("Analysis", "Driver view", "Timed sessions · WIP")):
            button = tk.Button(
                tab_bar,
                text=name,
                command=lambda selected=name: self._switch_tab(selected),
                relief="raised",
                bd=1,
                font=FONT,
                padx=12,
                pady=5,
            )
            button.grid(row=0, column=index, sticky="ew", padx=(0, 5))
            tab_bar.grid_columnconfigure(index, weight=1)
            self.tab_buttons[name] = button

        body = tk.Frame(parent)
        body.grid(row=1, column=0, sticky="nsew")
        body.grid_rowconfigure(0, weight=1)
        body.grid_columnconfigure(0, weight=1)
        self.tab_panels: dict[str, tk.Frame] = {}
        for name in self.tab_buttons:
            panel = tk.Frame(body)
            panel.grid(row=0, column=0, sticky="nsew")
            self.tab_panels[name] = panel

        analysis = self.tab_panels["Analysis"]
        analysis.grid_rowconfigure(1, weight=1)
        analysis.grid_columnconfigure(0, weight=1)
        self._build_comparison(analysis)
        self._build_plot(analysis)
        self._build_driver_view(self.tab_panels["Driver view"])
        self._build_timed_sessions_tab(self.tab_panels["Timed sessions · WIP"])
        self._switch_tab("Analysis")

    def _switch_tab(self, name: str) -> None:
        if name not in self.tab_panels:
            raise ValueError(f"Unknown workspace tab: {name}")
        if name != "Driver view":
            self._pause_driver_playback()
        self._active_tab = name
        self.tab_panels[name].tkraise()
        background, foreground = self._theme_colors()
        for tab_name, button in self.tab_buttons.items():
            selected = tab_name == name
            button.configure(
                background=foreground if selected else background,
                foreground=background if selected else foreground,
                relief="sunken" if selected else "raised",
                font=self._tab_font(selected),
            )
        if name == "Driver view":
            self._draw_driver_view()

    def _build_comparison(self, parent: tk.Widget) -> None:
        box = tk.LabelFrame(
            parent, text="Compare car profiles", font=FONT_BOLD, padx=8, pady=7,
            bd=1, relief="solid",
        )
        box.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        box.grid_columnconfigure(0, weight=1, uniform="cars")
        box.grid_columnconfigure(1, weight=1, uniform="cars")
        self.compare_a_menu = tk.OptionMenu(box, self.compare_a_var, "Profile A")
        self.compare_b_menu = tk.OptionMenu(box, self.compare_b_var, "Profile B")
        for column, menu in enumerate((self.compare_a_menu, self.compare_b_menu)):
            menu.configure(relief="raised", bd=1, anchor="w", font=FONT)
            menu.grid(row=0, column=column, sticky="ew", padx=(0, 5), pady=(0, 4))
            menu.bind("<Configure>", self._fit_menu_text, add="+")
        self.compare_button = tk.Button(
            box, text="Run comparison", command=self._start_comparison,
            relief="raised", bd=1, font=FONT_BOLD,
        )
        self.compare_button.grid(row=0, column=2, sticky="ew", pady=(0, 4))
        guidance = tk.Label(
            box, text=("Comparisons use saved profile values and the standard "
                       "centerline. Save any edits first."),
            anchor="w", justify="left", font=("Segoe UI", 9), wraplength=720,
        )
        guidance.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(2, 0))
        guidance.bind("<Configure>", self._wrap_label_to_width, add="+")

    def _open_model_notes(self) -> None:
        messagebox.showinfo(
            "Model scope",
            f"Selected course: {self.course_spec.description} The Prius "
            "uses an idealized front-drive power source and assumed tire, drag, "
            "and battery values. TREV working profiles contain partial source "
            "inputs; unspecified parameters inherit the repository model. "
            "Lap-time differences are scenario sensitivity, not measured performance.",
            parent=self.root,
        )

    def _course_footer_text(self) -> str:
        return (
            f"Course: {self.course_spec.label} · profiles are modeling scenarios · "
            "lap outputs are estimates"
        )

    def _course_notice_text(self) -> str:
        warning = _course_geometry_warning(self.course_geometry_audit)
        return self.course_spec.description + (f" {warning}" if warning else "")

    def _choose_course_bundle(self) -> None:
        """Ask for one self-contained course file and report validation errors."""

        if self.run_in_progress:
            return
        selected_path = filedialog.askopenfilename(
            parent=self.root, title="Import course bundle",
            filetypes=(("LapSim course bundle", "*.json"), ("All files", "*.*")),
        )
        if not selected_path:
            return
        try:
            self._import_course_bundle(Path(selected_path))
        except (OSError, ValueError, TypeError) as error:
            messagebox.showerror("Course import failed", str(error), parent=self.root)

    def _import_course_bundle(self, path: Path) -> None:
        """Validate and select a versioned course without editing source code."""

        if self.run_in_progress:
            raise ValueError("Wait for the current lap before importing a course")
        bundle = CourseBundle.load(path)
        spec = imported_course_spec(bundle)
        existing = self.imported_courses.get(spec.course_id)
        if existing is not None and existing.bundle_sha256 != bundle.bundle_sha256:
            raise ValueError(
                "This course ID and revision already have different content; "
                "give the revised course a new revision"
            )
        if existing is None and any(
            option.label == spec.label for option in self.course_options
        ):
            raise ValueError("Imported course display label conflicts with an existing course")
        # Keep a portable local copy. Its content hash identifies the revision;
        # no path in the imported file is followed by the loader.
        directory = default_run_directory().parent / "courses"
        stored_path = directory / f"{bundle.bundle_sha256}.json"
        if existing is None and not stored_path.exists() and directory.exists():
            saved_count = sum(
                1 for saved in directory.iterdir()
                if saved.name.lower().endswith(".json")
            )
            if saved_count >= MAX_SAVED_COURSE_FILES:
                raise ValueError(
                    f"Saved course catalog is limited to {MAX_SAVED_COURSE_FILES} JSON files"
                )
        bundle.save(stored_path)
        if existing is None:
            self.imported_courses[spec.course_id] = bundle
            self.course_options.append(spec)
            if self.course_menu is not None:
                menu = self.course_menu.nametowidget(self.course_menu["menu"])
                menu.add_command(
                    label=spec.label,
                    command=lambda choice=spec.label: self._select_course(choice),
                )
        self._select_course(spec.label)

    def _select_course(self, label: str, *, preserve_ai: bool = False) -> None:
        """Switch the source course and clear results from the old course."""

        if self.run_in_progress:
            self.course_var.set(self.course_spec.label)
            return
        selected = next(
            (option for option in self.course_options if option.label == label), None
        )
        if selected is None:
            self.course_var.set(self.course_spec.label)
            raise ValueError(f"Unknown course choice: {label!r}")
        if selected.course_id == self.course_spec.course_id:
            return
        bundle = self.imported_courses.get(selected.course_id)
        track = bundle.track if bundle is not None else load_course(selected.course_id)
        source_json = json.dumps(
            course_source_metadata(selected, track, bundle=bundle),
            sort_keys=True, separators=(",", ":"), allow_nan=False,
        )
        self.course_spec = selected
        self.course_var.set(selected.label)
        self.track = track
        self._update_cell_count_hint()
        self.course_source_json = source_json
        self.course_geometry_audit = track.geometry_audit()
        if not preserve_ai:
            self.ai_half_width_var.set(f"{selected.default_ai_half_width_m:g}")
            self.ai_vehicle_width_var.set(f"{selected.default_ai_vehicle_width_m:g}")
            self.ai_margin_var.set(f"{selected.default_ai_margin_m:g}")
        self._pause_driver_playback()
        self.driver_playback = None
        self._live_decision = None
        self.driver_note_var.set(REFERENCE_DRIVER_NOTE)
        self._set_driver_box_mode(pose=False)
        self.driver_decision_title.set("Solved cell values")
        self._driver_live_mode = False
        self._pose_live_mode = False
        self._driver_stream_active = False
        self._driver_preview_track = None
        self._driver_live_update_serial += 1
        self._driver_playback_time_s = 0.0
        self.driver_progress_var.set(0.0)
        self.driver_progress.configure(state="disabled")
        if self.driver_play_button is not None:
            self.driver_play_button.configure(state="disabled")
        self.driver_run_label.set("Run a lap to load playback")
        for value in self.driver_values.values():
            value.set("—")
        for value in self.driver_decision_values.values():
            value.set("—")
        self._set_driver_replay_options({}, selected="—")
        self._path_comparison = None
        self._clear_ai_grid_check()
        self._selected_path_track = None
        self._update_pose_ai_preview_availability()
        self._last_result = None
        self._set_displayed_run_records(())
        self._displayed_road_grip_multiplier = None
        self._displayed_ai_road = None
        self._comparison_results = None
        self._pan_origin = None
        for value in self.output_values.values():
            value.configure(text="—")
        for value in self.ai_output_values.values():
            value.configure(text="—")
        self.ai_result_text.set(
            "Run the optional AI mode to compare paths on this course."
        )
        if self.ai_compare_button is not None:
            self.ai_compare_button.configure(state="disabled")
        self.course_warning_label.configure(text=self._course_notice_text())
        self.footer_label.configure(text=self._course_footer_text())
        self.status_text.set(f"Selected {selected.label}")
        self._switch_tab("Analysis")
        self._draw_plots()

    def _refresh_profile_menus(self) -> None:
        try:
            profiles = self.profile_store.list_profiles()
        except (OSError, ValueError) as error:
            # Keep built-ins usable without treating an unreadable file as empty.
            profiles = ()
            self._profile_store_blocked = True
            problem = "cannot read file" if isinstance(error, OSError) else "invalid file"
            self.profile_warning_label.configure(text=(
                f"Saved profiles unavailable ({problem}).\n{self.profile_store.path}\n"
                "Back up the file, repair it or move it aside, then choose Review saved cars. "
                "Built-in cars are available."
            ))
            self.profile_warning_label.pack(fill="x", pady=(5, 0))
            self.save_profile_button.configure(state="disabled")
            self.delete_profile_button.configure(state="disabled")
        self._set_profile_menus(profiles)

    def _set_profile_menus(self, profiles: tuple[SavedCarProfile, ...]) -> None:
        self.saved_profiles = {profile.profile_id: profile for profile in profiles}
        choices = [
            (f"Built-in: {info.name}", info.profile_id)
            for info in self.builtin_profiles.values()
            if info.available
        ]
        choices.extend(
            (f"Saved: {profile.name}", profile.profile_id)
            for profile in self.saved_profiles.values()
        )
        self.profile_display_to_id = dict(choices)
        self.profile_id_to_display = {profile_id: label for label, profile_id in choices}
        for widget, variable, is_current in (
            (self.profile_menu, self.profile_var, True),
            (self.compare_a_menu, self.compare_a_var, False),
            (self.compare_b_menu, self.compare_b_var, False),
        ):
            menu = widget["menu"]
            menu.delete(0, "end")
            for label, profile_id in choices:
                if is_current:
                    menu.add_command(
                        label=label,
                        command=lambda selected=profile_id: self._request_profile_switch(selected),
                    )
                else:
                    menu.add_command(
                        label=label,
                        command=lambda selected=label, target=variable: target.set(selected),
                    )
        if self.compare_a_var.get() != CHOOSE_CAR and self.compare_a_var.get() not in self.profile_display_to_id:
            first = next(
                (label for label, profile_id in choices if profile_id == "prius_2026_le"),
                choices[0][0],
            )
            self.compare_a_var.set(first)
        if self.compare_b_var.get() != CHOOSE_CAR and self.compare_b_var.get() not in self.profile_display_to_id:
            second = next(
                (label for label, profile_id in choices if profile_id == "repository_baseline"),
                choices[min(1, len(choices) - 1)][0],
            )
            self.compare_b_var.set(second)

    def _save_setup(self) -> None:
        self._centerline_dialog(saving=True)

    def _restore_setup(self) -> None:
        self._centerline_dialog(saving=False)

    def _centerline_dialog(self, *, saving: bool) -> None:
        if self.run_in_progress or self._launch_or_close_blocked():
            return
        self._switching_profile = True
        try:
            if self.driving_mode_var.get() != centerline_setup.MODE:
                raise ValueError("Select Centerline first. Other driving modes use different controls.")
            folder = self.profile_store.path.parent / "centerline_setups"
            before = self._run_input_signature()
            if saving:
                snapshot = centerline_setup.capture(self)
                name = centerline_setup.ask_save(self, snapshot)
                if name is None:
                    return
                self._check_setup_form(before)
                if centerline_setup.capture(self) != snapshot:
                    raise ValueError("The car or course changed. Review the setup again.")
                path = centerline_setup.publish(self, folder, name, snapshot)
                self._setup_baseline = centerline_setup.run_text(self)
                self.status_text.set(f"Setup saved · {name.strip()} · {path.stem[:12]}")
            else:
                choice = centerline_setup.ask_restore(self, folder)
                if choice is None:
                    return
                self._check_setup_form(before)
                self._restore_reviewed_setup(folder, choice)
        except FileExistsError:
            self.status_text.set("Setup: This exact copy already exists. Check Restore setup.")
        except FileNotFoundError:
            self.status_text.set("Setup: A file is missing. Review the saved setup and its sources.")
        except (ArithmeticError, KeyError, OSError, TypeError, ValueError) as error:
            self.status_text.set(f"Setup: {error}")
        finally:
            self._switching_profile = False

    def _check_setup_form(self, before: tuple[str, ...]) -> None:
        # Nested Tk callbacks can run while the dialog is open.
        if (self._closed or self.run_in_progress or self._root_close is not None
                or self._run_input_signature() != before):
            raise ValueError("The form changed. Review the setup again.")

    def _restore_reviewed_setup(self, folder: Path, choice: centerline_setup.Choice) -> None:
        path, name, setup = choice
        if self._car_baseline is not None and self._car_baseline != self._car_text():
            raise ValueError("Save or discard the current car edits before restoring.")
        # Do not parse an invalid draft as consent to replace it.
        centerline_setup.validate_current_run(self)
        if path.parent != folder or centerline_setup.read(self, path) != (name, setup):
            raise ValueError("Setup changed during review. Choose it again.")
        profile_id = setup["profile_id"]
        inputs = setup["inputs"]
        details = self._profile_fields(profile_id)
        if (profile_id != self.profile_display_to_id.get(self.profile_var.get())
                or setup["course_id"] != self.course_spec.course_id
                or any(self.inputs[k].get() != v for k, v in inputs.items())):
            self._select_course(setup["course_label"], preserve_ai=True)
            self._apply_profile(profile_id, *details)
            # Keep the source baseline. Saved overrides still need Garage edit protection.
            for key, value in inputs.items():
                self.inputs[key].set(value)
        self._setup_baseline = centerline_setup.run_text(self)
        self.status_text.set(SETUP_NOTICE)

    def _reload_profiles(self) -> None:
        """Review a validated snapshot. Never parse or replace unfinished inputs."""
        if self.run_in_progress or self._launch_or_close_blocked():
            return
        self._switching_profile = True
        try:
            previous = deepcopy(self.saved_profiles)
            blocked = self._profile_store_blocked
            fields = self._car_text()
            selectors = self.profile_var, self.compare_a_var, self.compare_b_var

            def selection() -> tuple[tuple[str, str | None], ...]:
                return tuple((var.get(), self.profile_display_to_id.get(var.get())) for var in selectors)

            selected = selection()
            profiles = self.profile_store.list_profiles()
            incoming = {p.profile_id: p for p in profiles}
            if not blocked and previous == incoming:
                self.status_text.set("Saved cars are up to date.")
                return

            # A saved name may now belong to a completely different profile.
            affected = {key for key, car in previous.items() if incoming.get(key) != car}
            impacts = tuple(key in affected for _, key in selected)
            summary = _profile_review_text(previous, incoming, impacts)
            if not self._confirm_profile_reload(summary):
                return
            if (
                self._closed or self.run_in_progress or self._root_close is not None
                or self._profile_store_blocked != blocked or previous != self.saved_profiles
                or selection() != selected or self._car_text() != fields
                or self.profile_store.list_profiles() != profiles
            ):
                raise ValueError("Cars or edits changed during review. Review saved cars again.")

            # Leave unchanged variables untouched. Their write traces invalidate plots.
            for var, changed in zip(selectors[1:], impacts[1:], strict=True):
                if changed:
                    var.set(CHOOSE_CAR)
            self._set_profile_menus(profiles)
            self._saved_exit_copy = self._reviewed_car = None
            if impacts[0]:
                # An empty baseline cannot equal seven strings. Even untouched old
                # values need a save/discard decision once their source has gone.
                self._car_baseline = ()
                self.profile_var.set(self.profile_id_to_display["prius_2026_le"])
                self.vehicle_label_var.set("Unsaved Prius inputs")
                self.input_help_var.set(
                    "The saved car changed or was removed. Your inputs are still here. "
                    "Use Save current for a new copy or select a car to switch."
                )
            if blocked:
                self._profile_store_blocked = False
                self.profile_warning_label.pack_forget()
                self.save_profile_button.configure(state="normal")
                self.delete_profile_button.configure(state="normal")
            self.status_text.set(RELOAD_NOTICE if any(impacts) else "Garage reloaded. Inputs kept.")
        except (OSError, ValueError) as error:
            self.status_text.set(f"Garage reload: {error}")
        finally:
            self._switching_profile = False

    def _confirm_profile_reload(self, summary: str) -> bool:
        dialog = tk.Toplevel(self.root)
        accepted = False

        def accept() -> None:
            nonlocal accepted
            accepted = True
            dialog.destroy()

        try:
            dialog.withdraw()
            dialog.title("Review saved cars")
            dialog.transient(self.root)
            actions = tk.Frame(dialog, padx=12, pady=8)
            actions.pack(side="bottom", fill="x")
            cancel = tk.Button(actions, text="Cancel", command=dialog.destroy)
            cancel.pack(side="right")
            tk.Button(actions, text="Reload list", command=accept).pack(side="right", padx=8)
            panel = tk.Frame(dialog, padx=12, pady=10)
            panel.pack(fill="both", expand=True)
            view = tk.Text(panel, width=58, height=14, wrap="word", font=FONT, padx=6, pady=6)
            scroll = tk.Scrollbar(panel, command=view.yview)
            scroll.pack(side="right", fill="y")
            view.configure(yscrollcommand=scroll.set)
            view.insert("1.0", summary)
            view.configure(state="disabled")
            view.pack(fill="both", expand=True)
            dialog.bind("<Escape>", lambda _event: dialog.destroy())
            dialog.protocol("WM_DELETE_WINDOW", dialog.destroy)
            dialog.deiconify()
            dialog.wait_visibility()
            dialog.grab_set()
            cancel.focus_set()
            dialog.wait_window()
            return accepted
        finally:
            if dialog.winfo_exists():
                dialog.destroy()

    def _car_text(self) -> tuple[str, ...]:
        return tuple(self.inputs[key].get() for key in CAR_INPUT_KEYS)

    def _request_profile_switch(self, target: str) -> None:
        """A menu choice is only a request. Keep the current label until commit."""
        if self.run_in_progress or self._launch_or_close_blocked():
            return
        current = self.profile_var.get()
        if self.profile_display_to_id.get(current) == target and self._car_baseline != ():
            return
        raw = self._car_text()
        self._switching_profile = True
        try:
            if self._car_baseline is not None and raw != self._car_baseline:
                self._confirm_profile_switch(target, current, raw)
            else:
                self._finish_profile_switch(target, current, raw)
        except (OSError, ValueError, KeyError) as error:
            self.status_text.set(f"Could not switch car. {error}")
        finally:
            self._switching_profile = False

    def _finish_profile_switch(
        self, target: str, current: str, raw: tuple[str, ...], name: str | None = None,
    ) -> None:
        def check_source() -> None:
            if (
                self.run_in_progress or self._closed or self._root_close is not None
                or self.profile_var.get() != current or self._car_text() != raw
            ):
                raise ValueError("Inputs changed. Cancel and choose the car again.")

        check_source()
        if target in self.saved_profiles:
            profiles = {p.profile_id: p for p in self.profile_store.list_profiles()}
            if profiles.get(target) != self.saved_profiles[target]:
                raise ValueError("Destination changed on disk. Cancel and choose Review saved cars.")
        # Resolve even a read-only source-backed car before saving or replacing anything.
        prepared = self._profile_fields(target)
        check_source()
        if name is not None:
            if self._profile_store_blocked:
                raise ValueError("Saved profiles unavailable. Repair the file and choose Review saved cars.")
            verified = save_profile_copy(
                self.profile_store, self.saved_profiles, name, self._read_vehicle_setup()
            )
            self._set_profile_menus(verified)
            check_source()
        self._apply_profile(target, *prepared)
        if name is not None:
            self.status_text.set(PROFILE_COPY_NOTICE)

    def _confirm_profile_switch(
        self, target: str | None, current: str, raw: tuple[str, ...], *, deleting: bool = False,
    ) -> tuple[str, str] | None:
        dialog = self.profile_switch_dialog = tk.Toplevel(self.root)
        try:
            return self._show_profile_switch(dialog, target, current, raw, deleting=deleting)
        finally:
            self.profile_switch_dialog = None
            if dialog.winfo_exists():
                dialog.destroy()

    def _show_profile_switch(
        self, dialog: tk.Toplevel, target: str | None, current: str, raw: tuple[str, ...],
        *, deleting: bool = False,
    ) -> tuple[str, str] | None:
        decision = None
        closing = target is None and not deleting
        dialog.withdraw()
        dialog.title("Unsaved vehicle edits")
        dialog.transient(self.root)
        panel = tk.Frame(dialog, padx=16, pady=14)
        panel.pack(fill="both", expand=True)
        tk.Label(
            panel, text=(
                f"Keep edits to {current} before deleting this profile?" if deleting
                else f"Keep edits to {current} before closing LapSim?" if target is None
                else f"Switch from {current} to {self.profile_id_to_display[target]}?"
            ),
            font=FONT_BOLD, wraplength=410, justify="left",
        ).pack(anchor="w")
        tk.Label(
            panel, text="Save all seven vehicle inputs under a new name, discard the edits, "
            "or cancel to keep editing."
            + (" Nothing changes until you confirm Delete." if deleting
               else " The original profile stays unchanged.")
            + (" LapSim waits for all lab decisions before saving." if closing else ""),
            wraplength=410, justify="left",
        ).pack(anchor="w", pady=6)
        tk.Label(panel, text="New copy name").pack(anchor="w")
        entry = self.profile_switch_name = tk.Entry(panel)
        entry.pack(fill="x")
        notice = self.profile_switch_notice = tk.StringVar(master=dialog)
        tk.Label(
            panel, textvariable=notice, wraplength=410, justify="left", fg="#993300",
        ).pack(anchor="w", pady=6)
        deciding = False

        def choose(action: str) -> None:
            nonlocal deciding, decision
            if deciding:
                return
            deciding = True
            try:
                if target is None:
                    if action in ("save", "discard"):
                        name = entry.get() if action == "save" else ""
                        if action == "save":
                            self._validate_exit_copy(name)
                        decision = action, name
                elif action != "cancel":
                    self._finish_profile_switch(
                        target, current, raw, entry.get() if action == "save" else None
                    )
            except (ValueError, OSError, KeyError) as error:
                notice.set(str(error))
                deciding = False
                return
            dialog.destroy()

        actions = tk.Frame(panel)
        actions.pack(fill="x")
        self.profile_switch_buttons = {}
        for action, label in (("save", "Save copy"), ("discard", "Discard"), ("cancel", "Cancel")):
            button = tk.Button(actions, text=label, width=12, command=lambda a=action: choose(a))
            self.profile_switch_buttons[action] = button
            button.pack(side="left", padx=3)
        if self._profile_store_blocked:
            entry.configure(state="disabled")
            self.profile_switch_buttons["save"].configure(state="disabled")
            notice.set("Saved profiles unavailable. To keep these edits, choose Cancel.")
        dialog.protocol("WM_DELETE_WINDOW", lambda: choose("cancel"))
        dialog.bind("<Escape>", lambda _event: choose("cancel"))
        dialog.deiconify()
        dialog.wait_visibility()
        dialog.grab_set()
        self.profile_switch_buttons["cancel"].focus_set()
        dialog.wait_window()
        return decision

    def _select_profile(self, profile_id: str) -> None:
        self._apply_profile(profile_id, *self._profile_fields(profile_id))

    def _profile_fields(self, profile_id: str) -> tuple[str, str, dict[str, str]]:
        if profile_id in self.saved_profiles:
            setup = self.saved_profiles[profile_id].setup()
            return (
                "Saved Prius power-equivalent setup",
                "Local custom profile. Its editable car inputs are model assumptions.",
                _editable_car_text(setup),
            )
        if profile_id == "prius_2026_le":
            return (
                "Toyota Prius LE · FWD benchmark",
                "Road-car placeholder with an idealized power curve.",
                _editable_car_text(VehicleSetup()),
            )
        info = self.builtin_profiles[profile_id]
        vehicle, _manifest = build_vehicle(profile_id)
        tire_mu = getattr(vehicle.tire, "constant_friction_coefficient", None)
        speed_limit = vehicle.drivetrain.configured_speed_limit_mps
        values = {
            "mass_kg": f"{vehicle.mass_kg:.3f}",
            "peak_power_kw": f"{vehicle.drivetrain.motor.peak_power_w / 1000.0:.1f}",
            "wheelbase_m": f"{vehicle.chassis.wheelbase_m:.4f}",
            "tire_radius_m": f"{vehicle.tire.rolling_radius_m:.4f}",
            "tire_mu": f"{tire_mu:.2f}" if tire_mu is not None else "tire fit",
            "drag_area_m2": f"{vehicle.aero.drag_area_m2:.3f}",
            "top_speed_kph": f"{speed_limit * 3.6:.1f}" if speed_limit else "model",
        }
        return info.name, info.description, values

    def _apply_profile(
        self, profile_id: str, label: str, help_text: str, values: dict[str, str],
    ) -> None:
        editable = profile_id == "prius_2026_le" or profile_id in self.saved_profiles
        self.profile_var.set(self.profile_id_to_display[profile_id])
        self.vehicle_label_var.set(label)
        self.input_help_var.set(help_text)
        for key, value in values.items():
            self.inputs[key].set(value)
            self.car_entries[key].configure(state="normal" if editable else "disabled")
        self._saved_exit_copy = self._reviewed_car = None
        self._car_baseline = self._car_text() if editable else None
        self.status_text.set("Ready")

    def _save_profile(self) -> None:
        if self._profile_store_blocked or self.run_in_progress or self._launch_or_close_blocked():
            return
        current = self.profile_var.get()
        profile_id = self.profile_display_to_id.get(current)
        if profile_id != "prius_2026_le" and profile_id not in self.saved_profiles:
            messagebox.showinfo(
                "Save car profile",
                "This source-backed profile is read-only. Prius benchmark edits can be saved "
                "as separate local car profiles.",
                parent=self.root,
            )
            return
        raw = self._car_text()
        expected = deepcopy(self.saved_profiles)
        self._switching_profile = True
        try:
            # The seven vehicle inputs are independent of the unfinished lap settings.
            setup = self._read_vehicle_setup()
            name = simpledialog.askstring("Save car profile", "Profile name", parent=self.root)
            if name is None:
                return
            if (
                self._closed or self.run_in_progress or self._root_close is not None
                or self._profile_store_blocked or self.profile_var.get() != current
                or self.profile_display_to_id.get(current) != profile_id
                or self.saved_profiles != expected or self._car_text() != raw
            ):
                raise ValueError("Garage selection or edits changed. Review the car and save again.")
            verified = save_profile_copy(self.profile_store, expected, name, setup)
            saved, = (p for p in verified if p.profile_id not in expected)
            self._set_profile_menus(verified)
            self._select_profile(saved.profile_id)
            self.status_text.set(SAVE_NOTICE)
        except (OSError, ValueError) as error:
            self.status_text.set(f"Garage save: {error}")
        finally:
            self._switching_profile = False

    def _delete_profile(self) -> None:
        if self._profile_store_blocked or self.run_in_progress or self._launch_or_close_blocked():
            return
        current = self.profile_var.get()
        profile_id = self.profile_display_to_id.get(current)
        if profile_id is None or profile_id not in self.saved_profiles:
            return
        expected = deepcopy(self.saved_profiles)
        name = expected[profile_id].name
        raw = self._car_text()
        copy_name = None

        def check_selection() -> None:
            if (
                self._closed or self.run_in_progress or self._root_close is not None
                or self._profile_store_blocked or self.profile_var.get() != current
                or self.profile_display_to_id.get(current) != profile_id
                or self.saved_profiles != expected or self._car_text() != raw
            ):
                raise ValueError("Garage selection or edits changed. Cancel and review the car.")

        store = self.profile_store
        folder = store.path.parent / "centerline_setups"

        def recheck() -> None:
            # Called under the same writer guard as setup publication, after staging.
            check_selection()
            if (self.profile_store is not store or store.path.parent / "centerline_setups" != folder
                    or centerline_setup.review_deletion(folder, profile_id) != reviewed):
                raise ValueError("Centerline setups changed. Cancel and review the car again.")

        def commit() -> None:
            check_selection()
            copy_as = (copy_name, self._read_vehicle_setup()) if copy_name is not None else None
            verified, copy = store.delete_selected(profile_id, expected, copy_as, before_publish=recheck)
            self._set_profile_menus(verified)
            self._select_profile(copy.profile_id if copy is not None else "prius_2026_le")
            self.status_text.set(DELETE_COPY_NOTICE if copy is not None else DELETE_NOTICE)

        self._switching_profile = True
        try:
            reviewed = centerline_setup.review_deletion(folder, profile_id)
            if reviewed.blocked:
                self._show_delete_dependencies(name, reviewed)
                return
            if raw != self._car_baseline:
                choice = self._confirm_profile_switch(None, current, raw, deleting=True)
                if choice is None:
                    return
                if choice[0] == "save":
                    copy_name = choice[1].strip()
                elif choice[0] != "discard":
                    return
            check_selection()
            self._confirm_delete(name, copy_name, commit)
        except (OSError, ValueError, KeyError) as error:
            self.status_text.set(f"Garage could not confirm deletion. {error}")
        finally:
            self._switching_profile = False

    def _show_delete_dependencies(self, name: str, review: centerline_setup.DeletionReview) -> None:
        """Explain why the car must remain, without offering a destructive action."""
        dialog = self.delete_dialog = tk.Toplevel(self.root)
        try:
            dialog.withdraw()
            dialog.title("Keep saved profile")
            dialog.transient(self.root)
            panel = tk.Frame(dialog, padx=14, pady=12)
            panel.pack(fill="both", expand=True)
            cancel = tk.Button(panel, text="Cancel", width=12, command=dialog.destroy)
            self.delete_buttons = {"cancel": cancel}
            cancel.pack(side="bottom", anchor="e", pady=(6, 0))
            self.delete_message = tk.Label(
                panel, text=review.heading(name), font=FONT_BOLD, wraplength=410, justify="left",
            )
            self.delete_message.pack(anchor="w")
            tk.Label(
                panel, text="Deleting the source car prevents setup restore. A new car with the same "
                "name has a different ID. Nothing has changed.", wraplength=410, justify="left",
            ).pack(anchor="w", pady=5)
            self.delete_dependencies = centerline_setup.dependency_list(panel, review)
            dialog.protocol("WM_DELETE_WINDOW", dialog.destroy)
            dialog.bind("<Escape>", lambda _event: dialog.destroy())
            dialog.deiconify()
            dialog.wait_visibility()
            dialog.grab_set()
            cancel.focus_set()
            dialog.wait_window()
        finally:
            self.delete_dialog = None
            if dialog.winfo_exists():
                dialog.destroy()

    def _confirm_delete(
        self, name: str, copy_name: str | None, commit: Callable[[], None],
    ) -> None:
        """Only the explicit Delete button may publish the reviewed change."""
        dialog = self.delete_dialog = tk.Toplevel(self.root)
        try:
            dialog.withdraw()
            dialog.title("Delete saved profile")
            dialog.transient(self.root)
            panel = tk.Frame(dialog, padx=16, pady=14)
            panel.pack(fill="both", expand=True)
            consequence = (
                f"Save the edits as {json.dumps(copy_name, ensure_ascii=False)} and select it."
                if copy_name is not None else "LapSim will select the built-in Prius."
            )
            self.delete_message = tk.Label(
                panel, text=f"Delete {json.dumps(name, ensure_ascii=False)} from this computer?\n"
                f"{consequence}", font=FONT_BOLD, wraplength=410, justify="left",
            )
            self.delete_message.pack(anchor="w")
            tk.Label(
                panel, text="Saved laps and other profiles stay on disk.",
                wraplength=410, justify="left",
            ).pack(anchor="w", pady=6)
            notice = self.delete_notice = tk.StringVar(master=dialog)
            tk.Label(
                panel, textvariable=notice, wraplength=410, justify="left", fg="#993300",
            ).pack(anchor="w", pady=6)
            deciding = False

            def cancel() -> None:
                if not deciding:
                    dialog.destroy()

            def confirm() -> None:
                nonlocal deciding
                if deciding:
                    return
                deciding = True
                try:
                    commit()
                except (ValueError, OSError, KeyError) as error:
                    notice.set(str(error))
                    self.delete_buttons["delete"].configure(state="disabled")
                    deciding = False
                    return
                dialog.destroy()

            actions = tk.Frame(panel)
            actions.pack(fill="x")
            self.delete_buttons = {
                "delete": tk.Button(actions, text="Delete", width=12, command=confirm),
                "cancel": tk.Button(actions, text="Cancel", width=12, command=cancel),
            }
            for button in self.delete_buttons.values():
                button.pack(side="left", padx=3)
            dialog.protocol("WM_DELETE_WINDOW", cancel)
            dialog.bind("<Escape>", lambda _event: cancel())
            dialog.deiconify()
            dialog.wait_visibility()
            dialog.grab_set()
            self.delete_buttons["cancel"].focus_set()
            dialog.wait_window()
        finally:
            self.delete_dialog = None
            if dialog.winfo_exists():
                dialog.destroy()

    def _open_source_browser(self) -> None:
        try:
            selected_id = self.profile_display_to_id.get(self.profile_var.get())
            source_profile = selected_id if selected_id and selected_id.startswith("trev5_") else None
            records = tuple(browse_records(profile_id=source_profile))
        except (OSError, ValueError) as error:
            messagebox.showerror("Source data", str(error), parent=self.root)
            return
        if not records:
            messagebox.showinfo(
                "Source data",
                "No local engineering intake was found. Place the supplied data package "
                "in Downloads to browse its source records.",
                parent=self.root,
            )
            return
        window = tk.Toplevel(self.root)
        window.title("LapSim source parameters")
        window.geometry("1000x650")
        window.minsize(700, 480)
        top = tk.Frame(window, padx=8, pady=8)
        top.pack(fill="x")
        tk.Label(top, text="Search", font=FONT_BOLD).pack(side="left", padx=(0, 6))
        search = tk.StringVar()
        tk.Entry(top, textvariable=search, font=FONT).pack(side="left", fill="x", expand=True)
        tk.Label(
            window,
            text="Select a record to see its value, evidence, source, model use and caveat.",
            anchor="w", padx=8,
        ).pack(fill="x")
        body = tk.Frame(window, padx=8, pady=6)
        body.pack(fill="both", expand=True)
        body.grid_columnconfigure(0, weight=2)
        body.grid_columnconfigure(1, weight=3)
        body.grid_rowconfigure(0, weight=1)
        record_list = tk.Listbox(body, font=("Consolas", 10), exportselection=False)
        record_list.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        details = tk.Text(body, font=("Consolas", 10), wrap="word", state="disabled")
        details.grid(row=0, column=1, sticky="nsew")
        visible: list[dict[str, Any]] = []

        def refresh(*_args: Any) -> None:
            needle = search.get().strip().casefold()
            visible.clear()
            record_list.delete(0, "end")
            for record in records:
                text = " ".join(str(part) for part in record.values())
                if needle not in text.casefold():
                    continue
                visible.append(record)
                record_list.insert(
                    "end",
                    f"{record.get('parameter_id', '?'):15} "
                    f"{str(record.get('name', ''))[:42]}",
                )

        def show_selected(_event: Any) -> None:
            selection = record_list.curselection()
            if not selection:
                return
            record = visible[selection[0]]
            lines = (
                ("Parameter", record.get("name")),
                ("ID", record.get("parameter_id")),
                ("Configuration", record.get("configuration")),
                ("Subsystem", record.get("subsystem")),
                ("Value", record.get("value_text", record.get("value"))),
                ("Unit", record.get("unit")),
                ("Evidence", record.get("evidence")),
                ("Source", record.get("source_id")),
                ("Locator", record.get("source_locator")),
                ("Model use", record.get("model_use")),
                ("Caveat", record.get("caveat")),
            )
            details.configure(state="normal")
            details.delete("1.0", "end")
            details.insert("end", "\n\n".join(f"{label}: {value}" for label, value in lines))
            details.configure(state="disabled")

        search.trace_add("write", refresh)
        record_list.bind("<<ListboxSelect>>", show_selected)
        refresh()
        self._apply_theme()

    def _build_plot(self, parent: tk.Widget) -> None:
        plot_box = tk.LabelFrame(
            parent,
            text="Course and speed",
            font=FONT_BOLD,
            padx=6,
            pady=5,
            bd=1,
            relief="solid",
        )
        plot_box.grid(row=1, column=0, sticky="nsew")
        plot_box.grid_columnconfigure(0, weight=1)
        plot_box.grid_rowconfigure(2, weight=1)

        controls = self.plot_controls = tk.Frame(plot_box)
        controls.grid(row=0, column=0, sticky="ew", pady=(0, 4))
        controls.grid_columnconfigure(4, weight=1)
        tk.Button(controls, text="Fit course", command=self._fit_course, padx=7).grid(
            row=0, column=0, padx=(0, 4)
        )
        tk.Button(controls, text="Zoom +", command=lambda: self._zoom_axes(0.8)).grid(
            row=0, column=1, padx=2
        )
        tk.Button(controls, text="Zoom −", command=lambda: self._zoom_axes(1.25)).grid(
            row=0, column=2, padx=2
        )
        tk.Label(controls, text="Trace").grid(row=0, column=3, padx=(10, 3))
        self.trace_menu = tk.OptionMenu(
            controls, self.trace_var, *TRACE_OPTIONS,
            command=lambda _choice: self._draw_plots(preserve_course_view=True),
        )
        self.trace_menu.configure(relief="raised", bd=1, anchor="w")
        self.trace_menu.grid(row=0, column=4, sticky="ew")
        self.trace_menu.bind("<Configure>", self._fit_menu_text, add="+")
        self.trace_axis_menu = tk.OptionMenu(
            controls, self.trace_axis_var, "Distance", "Time",
            command=lambda _choice: self._draw_plots(preserve_course_view=True),
        )
        self.trace_axis_menu.configure(relief="raised", bd=1, width=8, anchor="w")
        self.trace_axis_menu.grid(row=0, column=5, padx=(4, 0))
        self.plot_hint = tk.Label(
            controls,
            text="Drag map to pan · wheel to zoom",
            anchor="e",
        )
        self.plot_hint.grid(row=1, column=0, columnspan=6, sticky="e")

        self.course_warning_label = tk.Label(
            plot_box,
            text=self._course_notice_text(),
            anchor="w", justify="left", wraplength=780, font=("Segoe UI", 9),
        )
        self.course_warning_label.grid(row=1, column=0, sticky="ew", pady=(0, 5))
        self.course_warning_label.bind("<Configure>", self._wrap_label_to_width, add="+")
        self._compact_options[self.course_warning_label] = {"font": ("Segoe UI", -11)}

        self.figure = Figure(figsize=(9.0, 6.5), dpi=100, constrained_layout=True)
        self.course_ax = self.figure.add_subplot(2, 1, 1)
        self.speed_ax = self.figure.add_subplot(2, 1, 2)
        self.canvas = FigureCanvasTkAgg(self.figure, master=plot_box)
        self.canvas_widget = self.canvas.get_tk_widget()
        self.canvas_widget.grid(row=2, column=0, sticky="nsew")
        self.canvas.mpl_connect("button_press_event", self._pan_start)
        self.canvas.mpl_connect("motion_notify_event", self._pan_move)
        self.canvas.mpl_connect("button_release_event", self._pan_end)
        self.canvas.mpl_connect("scroll_event", self._wheel_zoom)
        self._draw_plots()

    def _build_driver_view(self, parent: tk.Frame) -> None:
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_rowconfigure(1, weight=1)
        heading = tk.Frame(parent)
        heading.grid(row=0, column=0, sticky="ew", pady=(2, 5))
        tk.Label(
            heading,
            text="Driver-centered course view",
            font=FONT_BOLD,
            anchor="w",
        ).pack(side="left")
        self.driver_heading = tk.Label(
            heading,
            textvariable=self.driver_run_label,
            anchor="e", justify="right", wraplength=380,
        )
        self.driver_heading.pack(side="right", fill="x", expand=True, padx=(5, 0))
        self.driver_heading.bind("<Configure>", self._wrap_label_to_width, add="+")

        self.driver_canvas = tk.Canvas(
            parent, highlightthickness=1, bd=0, relief="solid",
        )
        self.driver_canvas.grid(row=1, column=0, sticky="nsew")
        self.driver_canvas.bind("<Configure>", lambda _event: self._draw_driver_view())
        self.driver_canvas.bind("<MouseWheel>", self._zoom_driver_view)

        controls = self.driver_controls = tk.Frame(parent)
        controls.grid(row=2, column=0, sticky="ew", pady=(7, 2))
        controls.grid_columnconfigure(3, weight=1)
        self.driver_play_button = tk.Button(
            controls, text="Play", command=self._toggle_driver_playback,
            state="disabled", width=8,
        )
        self.driver_play_button.grid(row=0, column=0, padx=(0, 4))
        tk.Button(controls, text="Start", command=self._reset_driver_playback).grid(
            row=0, column=1, padx=(0, 8)
        )
        tk.Label(
            controls, textvariable=self.driver_replay_heading, wraplength=120, justify="left",
        ).grid(row=0, column=2, padx=(0, 3))
        self.driver_replay_menu = tk.OptionMenu(
            controls, self.driver_replay_var, "—",
        )
        self.driver_replay_menu.configure(state="disabled")
        self.driver_replay_menu.grid(row=0, column=3, sticky="ew", padx=(0, 8))
        self.driver_replay_menu.bind("<Configure>", self._fit_menu_text, add="+")
        tk.Label(controls, text="Playback").grid(row=0, column=4, padx=(0, 3))
        self.driver_speed_menu = tk.OptionMenu(
            controls, self.driver_speed_var, "0.25×", "0.5×", "1×", "2×", "4×",
        )
        self.driver_speed_menu.grid(row=0, column=5)
        self.driver_progress = tk.Scale(
            parent,
            orient="horizontal",
            from_=0,
            to=1000,
            resolution=1,
            showvalue=False,
            variable=self.driver_progress_var,
            command=self._on_driver_scrub,
            highlightthickness=0,
        )
        self.driver_progress.grid(row=3, column=0, sticky="ew")

        measures = tk.Frame(parent)
        measures.grid(row=4, column=0, sticky="ew", pady=(3, 5))
        for column, (key, title, weight) in enumerate((
            ("time", "TIME (s)", 23),
            ("distance", "STATION (m)", 24),
            ("speed", "SPEED (km/h)", 17),
            ("lateral", "LATERAL (g)", 16),
            ("heading", "MAP HEADING (°)", 20),
        )):
            box = tk.Frame(measures, relief="solid", bd=1, padx=7, pady=5)
            box.grid(row=0, column=column, sticky="nsew", padx=(0, 4))
            measures.grid_columnconfigure(column, weight=weight, uniform="hud")
            title_label = self._driver_readout(box, title, self.driver_values[key])
            if key == "heading":
                self.driver_heading_title_label = title_label
        tk.Label(
            parent, textvariable=self.driver_decision_title,
            font=FONT_BOLD, anchor="w",
        ).grid(row=5, column=0, sticky="ew", pady=(3, 3))
        decision_boxes = tk.Frame(parent)
        decision_boxes.grid(row=6, column=0, sticky="ew")
        for column in range(5):
            decision_boxes.grid_columnconfigure(column, weight=1, uniform="decision")
        for index, (key, title, _scale, _format) in enumerate(DRIVER_CELL_BOXES):
            row, column = divmod(index, 5)
            box = tk.Frame(decision_boxes, relief="solid", bd=1, padx=7, pady=4)
            box.grid(row=row, column=column, sticky="nsew", padx=(0, 4), pady=(0, 4))
            title_label = self._driver_readout(box, title, self.driver_decision_values[key])
            self.driver_decision_title_labels.append(title_label)
        self.driver_notice = tk.Label(
            parent,
            textvariable=self.driver_note_var,
            justify="left",
            anchor="w",
            wraplength=820,
            font=("Segoe UI", 9),
        )
        self.driver_notice.grid(row=7, column=0, sticky="ew", pady=(2, 3))
        self.driver_notice.bind("<Configure>", self._wrap_label_to_width, add="+")
        self._compact_options[self.driver_notice] = {"font": ("Segoe UI", -11)}

    def _driver_readout(self, box: tk.Frame, title: str, value: tk.StringVar) -> tk.Label:
        """Let long units wrap within the card instead of pushing another card off-screen."""
        self._compact_options[box] = {"padx": 2, "pady": 2}
        caption = tk.Label(box, text=title, font=("Segoe UI", 8), anchor="w", justify="left")
        caption.pack(fill="x")
        readout = tk.Label(box, textvariable=value, font=("Consolas", 12), anchor="w", justify="left")
        self._compact_options[readout] = {"font": ("Consolas", -13)}
        readout.pack(side="bottom", fill="x")
        for label in (caption, readout):
            label.bind("<Configure>", self._wrap_label_to_width, add="+")
        return caption

    def _build_timed_sessions_tab(self, parent: tk.Frame) -> None:
        parent.grid_rowconfigure(0, weight=1)
        parent.grid_columnconfigure(0, weight=1)
        canvas = tk.Canvas(parent, highlightthickness=0, bd=0)
        canvas.grid(row=0, column=0, sticky="nsew")
        scrollbar = tk.Scrollbar(parent, orient="vertical", command=canvas.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        canvas.configure(yscrollcommand=scrollbar.set)
        content = tk.Frame(canvas)
        content.grid_columnconfigure(0, weight=1)
        content_window = canvas.create_window((0, 0), window=content, anchor="nw")
        content.bind(
            "<Configure>",
            lambda _event: canvas.configure(scrollregion=canvas.bbox("all")),
        )
        canvas.bind(
            "<Configure>",
            lambda event: canvas.itemconfigure(content_window, width=event.width),
        )
        parent = content
        tk.Label(
            parent,
            text="Timed sessions and ghost · Work in Progress",
            font=FONT_TITLE,
            anchor="w",
        ).grid(row=0, column=0, sticky="ew", pady=(10, 12))
        tk.Label(
            parent,
            text=(
                "Planned teammate workflow: choose a versioned Terps vehicle and "
                "controller, drive a timed session against a ghost, save the "
                "complete run, and generate a comparison report. Recorded control "
                "inputs would then replay through the engineering model with "
                "defined numerical agreement tolerances."
            ),
            justify="left",
            anchor="w",
            wraplength=760,
            font=FONT,
        ).grid(row=1, column=0, sticky="ew", pady=(0, 16))
        tk.Label(
            parent,
            text="Current state",
            font=FONT_BOLD,
            anchor="w",
        ).grid(row=2, column=0, sticky="ew", pady=(0, 5))
        tk.Label(
            parent,
            text=(
                "The desktop app can compare car profiles and save modeled lap "
                "records. Interactive driving, a live ghost, a versioned Terps "
                "controller, and full-session comparison remain unavailable. "
                "The bounded synthetic preview can save its own trace and check "
                "recorded-control replay."
            ),
            justify="left",
            anchor="w",
            wraplength=760,
            font=FONT,
        ).grid(row=3, column=0, sticky="ew", pady=(0, 16))
        tk.Button(
            parent, text="Start timed session (not available)", state="disabled",
            relief="raised", bd=1,
        ).grid(row=4, column=0, sticky="w")
        tk.Label(
            parent,
            text="Bounded driving preview",
            font=FONT_BOLD,
            anchor="w",
        ).grid(row=5, column=0, sticky="ew", pady=(22, 5))
        tk.Label(
            parent,
            text=(
                "Drive 80 m on a synthetic rounded rectangle with a synthetic "
                "four-wheel car. Steering and speed react to modeled pose and "
                "local grip. This separate model has no battery, motor, thermal "
                "system, ghost, or Formula SAE timed-lap result. The 3 m half-width "
                "is an assumption, not measured cone clearance. It uses "
                "Cell size (max) from Calculate; requests above 0.5 m keep the "
                "finer synthetic source grid. An eligible selected AI path can "
                "also be tracked for 80 m by this separate synthetic car; the "
                "pose road condition below is selected independently."
            ),
            justify="left", anchor="w", wraplength=760, font=FONT,
        ).grid(row=6, column=0, sticky="ew", pady=(0, 9))
        scenario_controls = tk.Frame(parent)
        scenario_controls.grid(row=7, column=0, sticky="w", pady=(0, 4))
        tk.Label(scenario_controls, text="Road condition").pack(
            side="left", padx=(0, 6),
        )
        self.pose_scenario_menu = tk.OptionMenu(
            scenario_controls, self.pose_scenario_var,
            POSE_SCENARIO_UNIFORM, POSE_SCENARIO_PATCH,
        )
        self.pose_scenario_menu.configure(relief="raised", bd=1, font=FONT)
        self.pose_scenario_menu.pack(side="left")
        tk.Label(scenario_controls, text="Initial lateral offset (m)").pack(
            side="left", padx=(16, 6),
        )
        self.pose_offset_entry = tk.Entry(
            scenario_controls, textvariable=self.pose_offset_var,
            width=8, relief="sunken", bd=1, font=FONT,
        )
        self.pose_offset_entry.pack(side="left")
        tk.Label(
            parent,
            text=("Optional assumed patch on the first synthetic bend: world "
                  "x 36–55 m, y −3–16 m; road grip 0.3× the base. "
                  "No measured dry or wet-road calibration. Initial offset "
                  f"range: ±{PoseDriverSettings().usable_half_width_m:.1f} m "
                  "from center; positive is left of travel."),
            justify="left", anchor="w", wraplength=760,
        ).grid(row=8, column=0, sticky="ew", pady=(0, 8))
        pose_actions = tk.Frame(parent)
        pose_actions.grid(row=9, column=0, sticky="w")
        self.pose_preview_button = tk.Button(
            pose_actions, text="Run 80 m synthetic pose preview",
            command=self._start_pose_preview,
            relief="raised", bd=1,
        )
        self.pose_preview_button.pack(side="left")
        self.pose_save_button = tk.Button(
            pose_actions, text="Save last synthetic trace…",
            command=self._save_pose_record, state="disabled",
            relief="raised", bd=1,
        )
        self.pose_save_button.pack(side="left", padx=(8, 0))
        self.pose_load_button = tk.Button(
            pose_actions, text="Load synthetic trace…",
            command=self._load_pose_record, relief="raised", bd=1,
        )
        self.pose_load_button.pack(side="left", padx=(8, 0))
        self.pose_ai_preview_button = tk.Button(
            parent, text="Preview selected AI path (80 m)",
            command=lambda: self._start_pose_preview(use_selected_ai_path=True),
            state="disabled", relief="raised", bd=1,
        )
        self.pose_ai_preview_button.grid(row=10, column=0, sticky="w", pady=(7, 0))
        tk.Label(
            parent, textvariable=self.pose_ai_availability,
            justify="left", anchor="w", wraplength=760, font=FONT,
        ).grid(row=11, column=0, sticky="ew", pady=(4, 0))
        tk.Label(
            parent, textvariable=self.pose_preview_status,
            justify="left", anchor="w", wraplength=760, font=FONT,
        ).grid(row=12, column=0, sticky="ew", pady=(8, 0))
        tk.Label(
            parent, textvariable=self.pose_record_status,
            justify="left", anchor="w", wraplength=760, font=FONT,
        ).grid(row=13, column=0, sticky="ew", pady=(4, 0))
        for widget in (canvas, content, *self._walk_widgets(content)):
            widget.bind(
                "<MouseWheel>",
                lambda event: canvas.yview_scroll(-int(event.delta / 120), "units"),
            )
        self._update_pose_ai_preview_availability()

    def _on_pose_scenario_change(self) -> None:
        if self.run_in_progress:
            if self.pose_scenario_var.get() != self._active_pose_scenario:
                self.pose_scenario_var.set(self._active_pose_scenario)
            return
        scenario = self.pose_scenario_var.get()
        if scenario not in (POSE_SCENARIO_UNIFORM, POSE_SCENARIO_PATCH):
            return
        try:
            offset_m = self._read_pose_offset_m()
            offset_label = f" · initial offset {offset_m:+.2f} m"
        except ValueError:
            offset_label = " · check initial offset"
        self.pose_preview_status.set(
            f"Selected {scenario}{offset_label}; run the synthetic 80 m pose preview."
        )
        self._clear_pose_preview_playback(
            f"scenario changed · {scenario}{offset_label}"
        )

    def _read_pose_offset_m(self) -> float:
        try:
            offset_m = float(self.pose_offset_var.get())
        except ValueError as error:
            raise ValueError("Initial lateral offset must be a finite number in meters") from error
        limit_m = PoseDriverSettings().usable_half_width_m
        if not isfinite(offset_m) or abs(offset_m) > limit_m:
            raise ValueError(
                f"Initial lateral offset must be finite and within ±{limit_m:.1f} m"
            )
        return offset_m

    def _eligible_selected_ai_pose_track(self) -> SpatialTrack | None:
        """Only a ranked, completed candidate on the demo can enter pose mode."""

        if (
            self.course_spec.course_id != SYNTHETIC_DEMO_COURSE_ID
            or not self._ai_mode_selected()
            or self._path_comparison is None
            or bool(self.ai_grid_context_text.get())
            or not isinstance(self._selected_path_track, SpatialTrack)
        ):
            return None
        comparison = self._path_comparison[1]
        if (
            comparison.rank_status != "candidate_selected"
            or comparison.selected_mode != "candidate"
            or comparison.baseline_time_s is None
            or comparison.candidate_time_s is None
            or comparison.candidate_run is None
            or not comparison.candidate_run.completed
            or comparison.candidate_path_audit is None
            or not comparison.candidate_path_audit.valid
            or comparison.candidate_track != self._selected_path_track
        ):
            return None
        return self._selected_path_track

    def _update_pose_ai_preview_availability(self) -> None:
        selected = self._eligible_selected_ai_pose_track()
        if self.pose_ai_preview_button is not None:
            self.pose_ai_preview_button.configure(
                state="normal" if selected is not None and not self.run_in_progress
                else "disabled",
            )
        if self.course_spec.course_id != SYNTHETIC_DEMO_COURSE_ID:
            message = "Selected AI path preview is available only on Synthetic loop · AI demo."
        elif not self._ai_mode_selected():
            message = "Select AI racing line and run it to unlock the selected-path preview."
        elif self.ai_grid_context_text.get():
            message = (
                "Finer-grid timing made the original-grid path ranking unresolved. "
                "The selected-path pose preview is unavailable until a stable "
                "finer-grid check or a new eligible AI run."
            )
        elif selected is None:
            message = (
                "Run AI racing line on this course. Only an eligible, faster "
                "selected candidate unlocks this preview; diagnostic paths do not."
            )
        else:
            message = (
                "Eligible selected AI path ready for an 80 m synthetic-car pose "
                "preview. Its pose-model time is separate from the lap comparison."
            )
        self.pose_ai_availability.set(message)

    def _read_pose_grid(
        self, selected_ai_track: SpatialTrack | None = None,
    ) -> tuple[float, SpatialTrack]:
        """Freeze a safe synthetic or sampled-path grid from the shared entry."""

        try:
            requested_m = float(self.inputs["solver_step_m"].get())
        except ValueError as error:
            raise ValueError("Cell size (max) must be a finite number in meters") from error
        if not isfinite(requested_m) or requested_m <= 0.0:
            raise ValueError("Cell size (max) must be finite and above 0 m")
        if selected_ai_track is not None:
            target_m = min(requested_m, POSE_PREVIEW_MAX_CELL_M)
            cell_count = 0
            for length_m in selected_ai_track.cell_length_m:
                ratio = length_m / target_m
                if not isfinite(ratio) or ratio > 5000 - cell_count:
                    raise ValueError(
                        "Pose preview Cell size (max) exceeds the 5,000-cell compute cap"
                    )
                cell_count += ceil(ratio)
            return requested_m, selected_ai_track.refine(target_m)
        source = load_course(SYNTHETIC_DEMO_COURSE_ID)
        try:
            track = solver_track_for_course(
                SYNTHETIC_DEMO_COURSE_ID, source, requested_m,
            )
        except ValueError as error:
            if "5000-cell" in str(error):
                raise ValueError(
                    "Pose preview Cell size (max) exceeds the 5,000-cell compute cap"
                ) from error
            raise
        return requested_m, track

    def _on_pose_offset_change(self) -> None:
        if self.run_in_progress:
            if self.pose_offset_var.get() != f"{self._active_pose_offset_m:g}":
                self.pose_offset_var.set(f"{self._active_pose_offset_m:g}")
            return
        scenario = self.pose_scenario_var.get()
        try:
            offset_m = self._read_pose_offset_m()
            self.pose_preview_status.set(
                f"Selected {scenario} · initial offset {offset_m:+.2f} m; "
                "run the synthetic 80 m pose preview."
            )
            change_label = f"initial offset changed · {scenario} · {offset_m:+.2f} m"
        except ValueError as error:
            self.pose_preview_status.set(str(error))
            change_label = f"initial offset changed · {scenario} · invalid value"
        self._clear_pose_preview_playback(change_label)

    def _clear_pose_preview_playback(self, change_label: str) -> None:
        if not isinstance(self.driver_playback,
                          (PoseDriverPlayback, PoseDriverLivePlayback)):
            return
        self._active_pose_grid_label = ""
        self._active_pose_reference_label = "synthetic centerline (coherent arcs)"
        self._pause_driver_playback()
        self.driver_playback = None
        self._driver_live_mode = False
        self._pose_live_mode = False
        self._driver_stream_active = False
        self._driver_playback_time_s = 0.0
        self.driver_run_label.set(f"Synthetic pose {change_label}")
        self.driver_progress_var.set(0.0)
        self.driver_progress.configure(state="disabled")
        if self.driver_play_button is not None:
            self.driver_play_button.configure(state="disabled")
        for value in self.driver_values.values():
            value.set("—")
        for value in self.driver_decision_values.values():
            value.set("—")
        self._draw_driver_view()

    def _set_driver_run(
        self, name: str, result: Any, *, driving_mode: str = "Centerline",
        path_track: Any = None,
    ) -> None:
        """Load a solved lap for station-aligned reference-path playback.

        Completed workers pass the exact solver grid saved with their runs;
        a manual or legacy caller without ``path_track`` uses the source map.
        This displays x/y with solved telemetry, not an integrated car pose.
        """

        self._pause_driver_playback()
        self._live_decision = None
        self.driver_note_var.set(self._reference_driver_note())
        self._set_driver_box_mode(pose=False)
        self.driver_decision_title.set("Solved cell values")
        self._driver_live_mode = False
        self._pose_live_mode = False
        self._driver_stream_active = False
        self._driver_preview_track = None
        self._driver_live_update_serial += 1
        self._driver_playback_time_s = 0.0
        try:
            if result.telemetry is None:
                raise ValueError("no lap telemetry was recorded")
            self.driver_playback = DriverPlayback(
                path_track if path_track is not None else self.track,
                result.telemetry,
            )
        except ValueError as error:
            self.driver_playback = None
            self.driver_run_label.set(f"Playback unavailable: {error}")
            for value in self.driver_decision_values.values():
                value.set("—")
            if self.driver_play_button is not None:
                self.driver_play_button.configure(state="disabled")
            self._draw_driver_view()
            return
        self.driver_run_label.set(f"{driving_mode} · {name}")
        if self.driver_play_button is not None:
            self.driver_play_button.configure(state="normal")
        self.driver_progress.configure(state="normal")
        self._render_driver_frame()

    def _set_driver_box_mode(self, *, pose: bool) -> None:
        if self.driver_heading_title_label is not None:
            self.driver_heading_title_label.configure(
                text="VEHICLE HEADING (°)" if pose else "MAP HEADING (°)"
            )
        titles = POSE_DRIVER_BOX_TITLES if pose else tuple(
            item[1] for item in DRIVER_CELL_BOXES
        )
        for label, title in zip(self.driver_decision_title_labels, titles, strict=True):
            label.configure(text=title)

    def _active_pose_description(self) -> str:
        description = (
            f"{self._active_pose_scenario} · "
            f"initial offset {self._active_pose_offset_m:+.2f} m · "
            f"reference {self._active_pose_reference_label}"
        )
        if self._active_pose_grid_label:
            description += f" · {self._active_pose_grid_label}"
        return description

    @staticmethod
    def _pose_progress_text(run: PoseDriverRun) -> str:
        """Do not present a stale station as the terminal pose's projection."""

        station = f"{run.samples[-1].progress_m:.1f} m"
        return (station if getattr(run.samples[-1], "projection_valid", True)
                else f"last confirmed progress {station}")

    @staticmethod
    def _pose_road_domain_warning(status: str) -> str:
        if status == "road_domain_invalid":
            return (
                "Local grip may show a base-road fallback outside the declared "
                "road domain; that number is not valid road data."
            )
        return ""

    @staticmethod
    def _pose_reference_note(reference_geometry: str, status: str = "") -> str:
        if reference_geometry == "sampled_polyline":
            note = (
                "Sampled AI-style path reference, driven for 80 m by a separate "
                "synthetic car and controller. Its pose-model time is not a "
                "Prius, TREV, or Formula SAE lap time. " + POSE_DRIVER_NOTE
            )
        else:
            note = POSE_DRIVER_NOTE
        warning = LapSimDesktop._pose_road_domain_warning(status)
        return f"{note} {warning}" if warning else note

    def _activate_pose_preview(self, run: PoseDriverRun) -> None:
        """Show simulated pose while keeping its model separate from lap results."""

        self._pause_driver_playback()
        self._live_decision = None
        self._driver_live_mode = False
        self._pose_live_mode = False
        self._driver_stream_active = False
        self._driver_preview_track = None
        self._driver_live_update_serial += 1
        self._driver_playback_time_s = 0.0
        self.driver_note_var.set(
            self._pose_reference_note(
                getattr(run.settings, "reference_geometry", "coherent_arcs"),
                run.status,
            )
        )
        self._set_driver_box_mode(pose=True)
        self.driver_decision_title.set("Pose model · recorded controls and tracking values")
        self.driver_playback = PoseDriverPlayback(run)
        self.driver_run_label.set(
            f"Synthetic pose model · {self._active_pose_description()} · {run.status} · "
            f"{self._pose_progress_text(run)} / {run.settings.target_progress_m:.0f} m · "
            f"{run.elapsed_pose_model_time_s:.2f} s pose-model time"
        )
        if self.driver_play_button is not None:
            self.driver_play_button.configure(state="normal")
        self.driver_progress.configure(state="normal")
        self._render_driver_frame()
        self._switch_tab("Driver view")
        self._toggle_driver_playback()

    def _set_driver_replay_options(
        self, options: dict[str, tuple[str, Any, str, Any]], *, selected: str,
    ) -> None:
        """Offer already solved laps for playback without running physics again."""

        self._driver_replay_runs = dict(options)
        self._update_driver_replay_heading()
        self.driver_replay_var.set(selected if selected in options else "—")
        if self.driver_replay_menu is None:
            return
        menu = self.driver_replay_menu.nametowidget(self.driver_replay_menu["menu"])
        menu.delete(0, "end")
        for label in options:
            menu.add_command(
                label=label,
                command=lambda choice=label: self._select_driver_replay(choice),
            )
        if not options:
            menu.add_command(label="—", state="disabled")
        self.driver_replay_menu.configure(
            state="normal" if len(options) > 1 else "disabled"
        )

    def _select_driver_replay(self, choice: str) -> None:
        if choice not in self._driver_replay_runs or self.run_in_progress:
            return
        name, result, driving_mode, path_track = self._driver_replay_runs[choice]
        was_playing = self._driver_playing
        self.driver_replay_var.set(choice)
        self._set_driver_run(
            name, result, driving_mode=driving_mode, path_track=path_track,
        )
        if was_playing and self.driver_playback is not None:
            self._toggle_driver_playback()

    def _activate_driver_playback(
        self, name: str, result: Any, *, driving_mode: str = "Centerline",
        path_track: Any = None,
    ) -> None:
        """Show and play a just-completed modeled lap at human viewing speed."""

        self._set_driver_run(
            name, result, driving_mode=driving_mode, path_track=path_track,
        )
        if self.driver_playback is not None:
            self._switch_tab("Driver view")
            self._toggle_driver_playback()

    def _toggle_driver_playback(self) -> None:
        if self.driver_playback is None:
            return
        if self._driver_playing:
            self._pause_driver_playback()
            return
        if self._driver_playback_time_s >= self.driver_playback.duration_s:
            self._driver_playback_time_s = 0.0
        self._driver_playing = True
        self._driver_last_clock_s = time.perf_counter()
        if self.driver_play_button is not None:
            self.driver_play_button.configure(text="Pause")
        self._driver_tick()

    def _pause_driver_playback(self) -> None:
        self._driver_playing = False
        if self._driver_after_id is not None:
            self.root.after_cancel(self._driver_after_id)
            self._owned_after_ids.discard(self._driver_after_id)
            self._driver_after_id = None
        if self.driver_play_button is not None:
            self.driver_play_button.configure(text="Play")

    def _driver_tick(self) -> None:
        self._driver_after_id = None
        if not self._driver_playing or self.driver_playback is None:
            return
        current = time.perf_counter()
        playback_rate = float(self.driver_speed_var.get().replace("×", ""))
        self._driver_playback_time_s = min(
            self.driver_playback.duration_s,
            self._driver_playback_time_s
            + max(current - self._driver_last_clock_s, 0.0) * playback_rate,
        )
        self._driver_last_clock_s = current
        self._render_driver_frame()
        if self._driver_playback_time_s >= self.driver_playback.duration_s:
            self._pause_driver_playback()
        else:
            self._driver_after_id = self._schedule_after(50, self._driver_tick)

    def _reset_driver_playback(self) -> None:
        if self._lap_job is not None and self._lap_job.stepping:
            return  # The live frame belongs to the solver, not playback.
        self._pause_driver_playback()
        self._driver_playback_time_s = 0.0
        self._render_driver_frame()

    def _on_driver_scrub(self, value: str) -> None:
        if (
            self._driver_updating_scale or self.driver_playback is None
            or (self._lap_job is not None and self._lap_job.stepping)
        ):
            return
        self._pause_driver_playback()
        self._driver_playback_time_s = (
            self.driver_playback.duration_s * float(value) / 1000.0
        )
        self._render_driver_frame()

    def _zoom_driver_view(self, event: Any) -> None:
        factor = 0.8 if event.delta > 0 else 1.25
        self._driver_look_ahead_m = min(
            180.0, max(30.0, self._driver_look_ahead_m * factor)
        )
        self._draw_driver_view()

    def _render_driver_frame(self) -> None:
        playback = self.driver_playback
        if playback is None:
            return
        frame = playback.frame_at(self._driver_playback_time_s)
        self.driver_values["time"].set(
            f"{frame.time_s:.2f} elapsed" if self._driver_live_mode
            else f"{frame.time_s:.2f} / {playback.duration_s:.2f}"
        )
        station_available = (
            playback.projection_valid_at(self._driver_playback_time_s)
            if isinstance(playback, (PoseDriverPlayback, PoseDriverLivePlayback))
            else True
        )
        self.driver_values["distance"].set(
            f"{frame.distance_m:.1f} / {playback.track.length_m:.1f}"
            if station_available else "—"
        )
        self.driver_values["speed"].set(f"{frame.speed_mps * 3.6:.1f}")
        self.driver_values["lateral"].set(
            f"{frame.lateral_acceleration_mps2 / 9.80665:+.2f}"
            if np.isfinite(frame.lateral_acceleration_mps2) else "—"
        )
        self.driver_values["heading"].set(
            f"{float(np.degrees(frame.course_heading_rad)):+.1f}"
        )
        if isinstance(playback, (PoseDriverPlayback, PoseDriverLivePlayback)):
            pose_values = playback.control_values_at(self._driver_playback_time_s)
            for index, (key, _title, _scale, _format) in enumerate(DRIVER_CELL_BOXES):
                raw = pose_values[index] if pose_values is not None else None
                self.driver_decision_values[key].set(
                    f"{raw:{POSE_DRIVER_BOX_FORMATS[index]}}"
                    if raw is not None and np.isfinite(raw) else "—"
                )
        else:
            decision = self._live_decision if self._driver_live_mode else frame.decision
            for key, _title, scale, format_spec in DRIVER_CELL_BOXES:
                raw = getattr(decision, key) if decision is not None else None
                self.driver_decision_values[key].set(
                    f"{raw * scale:{format_spec}}"
                    if isinstance(raw, (int, float)) and np.isfinite(raw)
                    else "—"
                )
        self._driver_updating_scale = True
        self.driver_progress_var.set(
            1000.0 * frame.distance_m / playback.track.length_m
            if self._driver_live_mode else
            1000.0 * frame.time_s / playback.duration_s
            if playback.duration_s > 0 else 0.0
        )
        self._driver_updating_scale = False
        self._draw_driver_view()

    def _draw_driver_view(self) -> None:
        canvas = self.driver_canvas
        if canvas is None:
            return
        background, foreground = self._theme_colors()
        canvas.configure(background=background, highlightbackground=foreground)
        canvas.delete("all")
        viewport_w, viewport_h = canvas.winfo_width(), canvas.winfo_height()
        width, height = max(viewport_w, 200), max(viewport_h, 200)
        if self._driver_live_mode and self._driver_preview_track is not None:
            self._draw_driver_static_preview(
                canvas, self._driver_preview_track, width, height, foreground,
            )
            return
        playback = self.driver_playback
        if playback is None:
            canvas.create_text(
                width / 2, height / 2,
                text=("Waiting for the first synthetic pose step..."
                      if self._pose_live_mode else
                      ("Planning path and speed limits..."
                       if self._driver_stream_active else
                       "No accepted model step is available")
                      if self._driver_live_mode else
                      "Run the synthetic pose preview to view this road condition"
                      if POSE_DRIVER_NOTE in self.driver_note_var.get() else
                      "Run a lap, then play its distance-aligned map view"),
                fill=foreground, font=FONT, width=width - 30,
            )
            return
        frame = playback.frame_at(self._driver_playback_time_s)
        job, step = self._lap_job, self._displayed_step
        locate = (
            step is not None and job is not None and job.kind == "single"
            and job.stepping and job.paused and job.accepted is step
            and not job.stop_requested and not job.closing
            and self._driver_live_mode and self._driver_stream_active
            and isinstance(playback, DriverPlayback)
            and frame.time_s == step.elapsed_time_s and frame.distance_m == step.lap_station_m
            and viewport_w >= 560 and viewport_h >= 124
        )
        if locate:
            width, height = viewport_w, viewport_h
        ahead_m = self._driver_look_ahead_m
        behind_m = ahead_m * 0.25
        scale = height * 0.80 / (ahead_m + behind_m)
        origin_x = width / 2.0
        origin_y = height * 0.78
        samples = playback.local_path_m(
            frame, behind_m=behind_m, ahead_m=ahead_m,
            spacing_m=max(0.75, ahead_m / 100.0),
        )
        coords: list[float] = []
        for right_m, forward_m in samples:
            coords.extend((origin_x + right_m * scale, origin_y - forward_m * scale))
        if len(coords) >= 4:
            canvas.create_line(
                *coords, fill=foreground, width=2, smooth=False,
                tags=("driver_live_path",),
            )
        # The triangular marker stays fixed; the displayed course rotates.
        canvas.create_polygon(
            origin_x, origin_y - 13,
            origin_x - 9, origin_y + 11,
            origin_x + 9, origin_y + 11,
            outline=foreground, fill=background, width=2,
        )
        canvas.create_text(
            12, 12, text="FORWARD ↑", anchor="nw", fill=foreground,
            font=FONT_BOLD,
        )
        compact = locate and height < 180
        canvas.create_text(
            12 if compact else width - 12, 36 if compact else 12,
            text=("LIVE SYNTHETIC POSE · ASSUMED PATH"
                  if isinstance(playback, PoseDriverLivePlayback) else
                  ("LIVE MODEL STEP" if self._driver_stream_active
                   else "LAST ACCEPTED STEP") + " · REFERENCE PATH"
                  if self._driver_live_mode else
                  "SYNTHETIC POSE MODEL · EXPERIMENT"
                  if isinstance(playback, PoseDriverPlayback) else
                  "MODEL REFERENCE · NOT POSE"),
            anchor="nw" if compact else "ne", fill=foreground,
            font=("Consolas", 9),
        )
        canvas.create_text(
            12, height - 12,
            text=f"Look-ahead {ahead_m:.0f} m · wheel to zoom",
            anchor="sw", fill=foreground, font=("Consolas", 9),
        )
        if locate and step is not None:
            self._draw_step_map(
                canvas, playback, frame, step, width, height, background, foreground,
            )

    def _clear_step_map(self) -> None:
        if self._displayed_step is not None:
            self._displayed_step = None
            if self.driver_canvas is not None:
                self.driver_canvas.delete("step_map")

    @staticmethod
    def _draw_step_map(
        canvas: tk.Canvas, playback: DriverPlayback, frame: DriverFrame,
        step: LapProgressSnapshot, width: int, height: int, background: str, foreground: str,
    ) -> None:
        """Fit the entire solver grid in fixed map axes, including the closing point."""
        left, right = width - 252, width - 12
        compact = height < 180
        top, bottom = (6, height - 6) if compact else (38, min(height - 10, 272))
        upper, lower = (top + 40, bottom - 50) if compact else (top + 48, bottom - 62)
        xs, ys = playback.track_x, playback.track_y
        xmin, xmax = float(xs.min()), float(xs.max())
        ymin, ymax = float(ys.min()), float(ys.max())
        scale = min(
            (right - left - 44) / (xmax - xmin) if xmax > xmin else float("inf"),
            (lower - upper) / (ymax - ymin) if ymax > ymin else float("inf"),
        )
        if not isfinite(scale) or scale <= 0:
            return
        mid = (left + right) / 2
        # The local path rotates, but this projection always has +Y pointing up.
        map_x = mid + (xs - (xmin + xmax) / 2) * scale
        map_y = (upper + lower) / 2 - (ys - (ymin + ymax) / 2) * scale
        x = mid + (frame.x_m - (xmin + xmax) / 2) * scale
        y = (upper + lower) / 2 - (frame.y_m - (ymin + ymax) / 2) * scale

        def tags(part: str) -> tuple[str, str]:
            return "step_map", "step_map_" + part

        def label(
            part: str, px: float, py: float, text: str,
            anchor: Literal["center", "w", "e"] = "center",
        ) -> None:
            header = part == "title"
            canvas.create_text(
                px, py, text=text, anchor=anchor, tags=tags(part),
                fill=background if header else foreground,
                font=("Segoe UI", -11 if compact else -12, "bold" if header else "normal"),
            )

        canvas.create_rectangle(
            left, top, right, bottom, fill=background, outline=foreground, tags=tags("panel"),
        )
        bar = 16 if compact else 20
        canvas.create_rectangle(
            left, top, right, top + bar, fill=foreground, outline="", tags=tags("bar"),
        )
        label("title", mid, top + bar / 2, f"Fixed course · Cell {step.cell_index + 1}/{step.cell_count}")
        key_y = top + bar + 8
        canvas.create_rectangle(
            left + 8, key_y - 4, left + 16, key_y + 4,
            outline=foreground, fill=background, tags=tags("symbol"),
        )
        label("key", left + 21, key_y, "Start", "w")
        label("axes", right - 8, key_y, "+X →    +Y ↑", "e")
        canvas.create_line(
            *np.column_stack((map_x, map_y)).ravel().tolist(),
            fill=foreground, width=1.5, smooth=False, tags=tags("path"),
        )
        sx, sy = map_x[0], map_y[0]
        canvas.create_rectangle(
            sx - 6, sy - 6, sx + 6, sy + 6,
            outline=foreground, fill=background, tags=tags("start"),
        )
        angle = frame.course_heading_rad
        tip = (x + 15 * cos(angle), y - 15 * sin(angle))
        # An arrow parallel to the road needs contrast against the line itself.
        canvas.create_line(
            x, y, *tip, fill=background, width=4, arrow="last", arrowshape=(8, 9, 4),
            tags=tags("halo"),
        )
        canvas.create_line(
            x, y, *tip, fill=foreground, width=2, arrow="last", arrowshape=(6, 7, 3),
            tags=tags("heading"),
        )
        canvas.create_oval(
            x - 3.5, y - 3.5, x + 3.5, y + 3.5,
            fill=foreground, outline=background, tags=tags("marker"),
        )
        power = step.battery_power_w
        net = f"{power / 1000:+.1f}" if power is not None and isfinite(power) else "—"
        label("position", mid, bottom - (24 if compact else 30),
              f"X {frame.x_m:+.1f} m    Y {frame.y_m:+.1f} m")
        label("values", mid, bottom - (9 if compact else 12),
              f"{step.speed_mps * 3.6:.1f} km/h · {net} kW net")

    def _draw_driver_static_preview(
        self, canvas: tk.Canvas, track: Any, width: int, height: int,
        foreground: str,
    ) -> None:
        """Fit the source map while no accepted solver cell is being shown."""

        x_m = np.asarray(track.x_m, dtype=float)
        y_m = np.asarray(track.y_m, dtype=float)
        if x_m.size > 1500:
            indices = np.linspace(0, x_m.size - 1, 1500, dtype=int)
            x_m = x_m[indices]
            y_m = y_m[indices]
        x_center = 0.5 * (float(np.min(x_m)) + float(np.max(x_m)))
        y_center = 0.5 * (float(np.min(y_m)) + float(np.max(y_m)))
        x_span = float(np.max(x_m) - np.min(x_m))
        y_span = float(np.max(y_m) - np.min(y_m))
        scale = min(
            (width - 60.0) / max(x_span, 1.0),
            (height - 90.0) / max(y_span, 1.0),
        )
        coords: list[float] = []
        for x, y in zip(x_m, y_m, strict=True):
            coords.extend((
                width / 2.0 + (float(x) - x_center) * scale,
                height / 2.0 - (float(y) - y_center) * scale,
            ))
        if len(coords) >= 4:
            canvas.create_line(
                *coords, fill=foreground, width=2, smooth=False,
                tags=("driver_preview_path",),
            )
        start_x, start_y = coords[:2]
        canvas.create_oval(
            start_x - 4, start_y - 4, start_x + 4, start_y + 4,
            outline=foreground, width=2, tags=("driver_preview_start",),
        )
        canvas.create_text(
            12, 12, text="STATIC SOURCE COURSE · NO VEHICLE POSE",
            anchor="nw", fill=foreground, font=FONT_BOLD,
        )
        canvas.create_text(
            12, height - 12,
            text="Start marked · waiting for accepted model cells",
            anchor="sw", fill=foreground, font=("Consolas", 9),
        )

    def _theme_colors(self) -> tuple[str, str]:
        return ("#000000", "#ffffff") if self.is_dark.get() else ("#ffffff", "#000000")

    def _draw_calculation_progress(self) -> None:
        """Draw one plain bar; percentages describe only accepted cells in a pass."""

        canvas = self.calculation_progress_bar
        background, foreground = self._theme_colors()
        canvas.configure(background=background)
        canvas.delete("all")
        # Before layout, options can be Tk screen distances such as "10c".
        # Use Tk's requested pixel size until the actual geometry is available.
        width, height = canvas.winfo_width(), canvas.winfo_height()
        if width <= 1:
            width = max(canvas.winfo_reqwidth(), 2)
        if height <= 1:
            height = max(canvas.winfo_reqheight(), 2)
        interior_width = max(width - 2, 0)
        if self._calculation_progress_mode in {"determinate", "complete"}:
            fill_width = round(interior_width * self._calculation_progress_fraction)
            if fill_width:
                canvas.create_rectangle(
                    1, 1, 1 + fill_width, height - 1,
                    fill=foreground, outline="",
                )
        elif self._calculation_progress_mode == "indeterminate":
            segment_width = min(interior_width, max(12, round(interior_width * 0.18)))
            span = max(interior_width - segment_width, 0)
            phase = (self._calculation_progress_tick * 8) % max(2 * span, 1)
            left = 1 + (phase if phase <= span else 2 * span - phase)
            canvas.create_rectangle(
                left, 1, left + segment_width, height - 1,
                fill=foreground, outline="",
            )

    def _animate_calculation_progress(self) -> None:
        self._calculation_progress_after_id = None
        if self._closed or not self.run_in_progress or self._calculation_progress_mode != "indeterminate":
            return
        self._calculation_progress_tick += 1
        self._draw_calculation_progress()
        self._calculation_progress_after_id = self._schedule_after(
            80, self._animate_calculation_progress,
        )

    def _set_calculation_progress(
        self, mode: str, description: str, *, fraction: float = 0.0,
    ) -> None:
        if self._calculation_progress_after_id is not None:
            try:
                self.root.after_cancel(self._calculation_progress_after_id)
            except tk.TclError:
                pass
            self._owned_after_ids.discard(self._calculation_progress_after_id)
            self._calculation_progress_after_id = None
        self._calculation_progress_mode = mode
        self._calculation_progress_fraction = min(1.0, max(0.0, fraction))
        self.calculation_progress_text.set(description)
        if mode == "indeterminate":
            self._calculation_progress_tick = 0
            if self.run_in_progress:
                self._calculation_progress_after_id = self._schedule_after(
                    80, self._animate_calculation_progress,
                )
        self._draw_calculation_progress()

    def _walk_widgets(
        self, parent: tk.Widget | tk.Tk | tk.Toplevel, *, exclude: tk.Widget | None = None,
    ):
        for child in parent.winfo_children():
            if child is exclude:
                continue
            yield child
            yield from self._walk_widgets(child, exclude=exclude)

    def _apply_theme(self) -> None:
        background, foreground = self._theme_colors()
        self.root.configure(background=background)
        for widget in self._walk_widgets(self.root):
            options: dict[str, str] = {}
            if widget.winfo_class() == "Scrollbar":
                options = {
                    "background": background,
                    "activebackground": foreground,
                    "troughcolor": background,
                    "highlightbackground": foreground,
                }
            elif widget.winfo_class() in {"Frame", "Canvas", "Toplevel"}:
                options["background"] = background
            else:
                options["background"] = background
                options["foreground"] = foreground
            if widget.winfo_class() in {"Button", "Labelframe", "Entry", "Checkbutton", "Menubutton"}:
                options["highlightbackground"] = foreground
                options["highlightcolor"] = foreground
            if widget.winfo_class() == "Entry":
                options["insertbackground"] = foreground
                options["selectbackground"] = foreground
                options["selectforeground"] = background
                options["disabledbackground"] = background
                options["disabledforeground"] = foreground
            if widget.winfo_class() in {"Button", "Checkbutton"}:
                options["activebackground"] = foreground
                options["activeforeground"] = background
            if widget.winfo_class() == "Button":
                options["disabledforeground"] = foreground
            if widget.winfo_class() == "Checkbutton":
                options["selectcolor"] = background
            if widget.winfo_class() == "Scale":
                options["troughcolor"] = background
                options["activebackground"] = foreground
                options["highlightbackground"] = foreground
            if widget.winfo_class() in {"Listbox", "Text"}:
                options["selectbackground"] = foreground
                options["selectforeground"] = background
            if widget.winfo_class() == "Text":
                options["insertbackground"] = foreground
            if widget.winfo_class() in {"Menu", "Menubutton"}:
                options["activebackground"] = foreground
                options["activeforeground"] = background
            try:
                widget.configure(**options)
            except tk.TclError:
                pass
        self._switch_tab(self._active_tab)
        self._draw_plots(preserve_course_view=True)
        self._draw_driver_view()
        self._draw_calculation_progress()

    def _draw_plots(self, *, preserve_course_view: bool = False) -> None:
        if self.figure is None or self.canvas is None:
            return
        background, foreground = self._theme_colors()
        previous_xlim = self.course_ax.get_xlim() if preserve_course_view else None
        previous_ylim = self.course_ax.get_ylim() if preserve_course_view else None

        self.figure.set_facecolor(background)
        self.course_ax.clear()
        self.speed_ax.clear()
        for axis in (self.course_ax, self.speed_ax):
            axis.set_facecolor(background)
            axis.tick_params(axis="both", colors=foreground, labelsize=9)
            for spine in axis.spines.values():
                spine.set_color(foreground)

        x = np.asarray(self.track.x_m, dtype=float)
        y = np.asarray(self.track.y_m, dtype=float)
        if self._selected_path_track is None:
            self.course_ax.plot(x, y, color=foreground, linewidth=1.4)
        else:
            selected_x = np.asarray(self._selected_path_track.x_m, dtype=float)
            selected_y = np.asarray(self._selected_path_track.y_m, dtype=float)
            self.course_ax.plot(
                x, y, color=foreground, linewidth=1.0, linestyle="--",
                label="Reference course",
            )
            self.course_ax.plot(
                selected_x, selected_y, color=foreground, linewidth=1.7,
                label="Selected model path",
            )
            self.course_ax.legend(
                frameon=False, labelcolor=foreground, facecolor=background,
                fontsize=8,
            )
        if self._displayed_ai_road is not None:
            patch = self._displayed_ai_road.patches[0]
            self.course_ax.add_patch(Rectangle(
                (patch.x_min_m, patch.y_min_m),
                patch.x_max_m - patch.x_min_m,
                patch.y_max_m - patch.y_min_m,
                fill=False, edgecolor=foreground, linewidth=1.1,
                linestyle=":", label="Assumed low-grip rectangle",
            ))
            self.course_ax.legend(
                frameon=False, labelcolor=foreground, facecolor=background,
                fontsize=8,
            )
        self.course_ax.plot(
            [x[0]],
            [y[0]],
            marker="s",
            markersize=6,
            markerfacecolor=background,
            markeredgecolor=foreground,
            linestyle="none",
        )
        course_title = self.course_ax.set_title(
            (f"Top-down {self.course_spec.label} · {self.track.length_m:.0f} m"
             if self._selected_path_track is None else
             f"Top-down model path ({self.course_spec.label}) · "
             f"{self._selected_path_track.length_m:.0f} m"),
            color=foreground,
            loc="left",
            fontsize=11,
        )
        # Equal aspect can put the left spine near the middle of a narrow plot.
        # Keep the existing title artist but center its text over the map.
        course_title.set_x(0.5)
        course_title.set_horizontalalignment("center")
        self.course_ax.set_xlabel("Map X (m)", color=foreground, fontsize=9)
        self.course_ax.set_ylabel("Map Y (m)", color=foreground, fontsize=9)
        self.course_ax.set_aspect("equal", adjustable="box")
        self.course_ax.grid(False)
        if previous_xlim and previous_ylim:
            self.course_ax.set_xlim(previous_xlim)
            self.course_ax.set_ylim(previous_ylim)
        else:
            self._fit_course()

        trace_label = self.trace_var.get()
        trace_channel, scale, unit = TRACE_OPTIONS[trace_label]
        horizontal_label = self.trace_axis_var.get()
        horizontal_channel = (
            "vehicle.time_s" if horizontal_label == "Time" else "vehicle.distance_m"
        )
        runs = (
            self._comparison_results
            if self._comparison_results is not None
            else (("Current run", self._last_result),)
            if self._last_result is not None
            else ()
        )
        plotted = 0
        for (name, result), line_style in zip(runs, ("-", "--"), strict=False):
            if result.telemetry is None:
                continue
            try:
                horizontal = np.asarray(
                    result.telemetry[horizontal_channel], dtype=float
                )
                values = np.asarray(result.telemetry[trace_channel], dtype=float) * scale
            except KeyError:
                continue
            if horizontal.shape != values.shape or horizontal.size == 0:
                continue
            self.speed_ax.plot(
                horizontal, values, color=foreground, linestyle=line_style,
                linewidth=1.2, label=name,
            )
            plotted += 1
        if self._comparison_results is not None and plotted:
            self.speed_ax.legend(
                frameon=False, labelcolor=foreground, facecolor=background,
                fontsize=8,
            )
        if not plotted:
            self.speed_ax.text(
                0.5,
                0.5,
                "Run a lap to display this trace" if not runs else "Trace unavailable",
                color=foreground,
                ha="center",
                va="center",
                transform=self.speed_ax.transAxes,
            )
        self.speed_ax.set_title(
            f"{trace_label} by {horizontal_label.lower()}", color=foreground,
            loc="left", fontsize=11,
        )
        self.speed_ax.set_xlabel(
            "Time (s)" if horizontal_label == "Time" else "Distance (m)",
            color=foreground, fontsize=9,
        )
        axis_text = f"{trace_label} ({unit})"
        if len(axis_text) > 20:
            axis_text = axis_text.replace(" ", "\n", 1)
        self.speed_ax.set_ylabel(axis_text, color=foreground, fontsize=9)
        self.speed_ax.grid(False)
        self.canvas.draw_idle()

    def _fit_course(self) -> None:
        if self.course_ax is None:
            return
        x = np.asarray(self.track.x_m, dtype=float)
        y = np.asarray(self.track.y_m, dtype=float)
        span = max(float(np.ptp(x)), float(np.ptp(y)), 1.0)
        margin = max(span * 0.04, 2.0)
        # Tall, narrow courses still need room for map ticks and a pan target.
        # Padding only X retains the height-limited scale and the full course.
        x_margin = margin + max(0.0, (span - float(np.ptp(x))) / 2)
        self.course_ax.set_xlim(float(np.min(x)) - x_margin, float(np.max(x)) + x_margin)
        self.course_ax.set_ylim(float(np.min(y)) - margin, float(np.max(y)) + margin)
        self.course_ax.set_aspect("equal", adjustable="box")
        if self.canvas is not None:
            self.canvas.draw_idle()

    def _zoom_axes(self, factor: float) -> None:
        xlim = self.course_ax.get_xlim()
        ylim = self.course_ax.get_ylim()
        xcenter = sum(xlim) / 2.0
        ycenter = sum(ylim) / 2.0
        self.course_ax.set_xlim(
            xcenter + (xlim[0] - xcenter) * factor,
            xcenter + (xlim[1] - xcenter) * factor,
        )
        self.course_ax.set_ylim(
            ycenter + (ylim[0] - ycenter) * factor,
            ycenter + (ylim[1] - ycenter) * factor,
        )
        self.canvas.draw_idle()

    def _pan_start(self, event: Any) -> None:
        if event.inaxes is not self.course_ax or event.button != 1:
            return
        self._pan_origin = (
            event.x,
            event.y,
            self.course_ax.get_xlim(),
            self.course_ax.get_ylim(),
        )

    def _pan_move(self, event: Any) -> None:
        if self._pan_origin is None or event.inaxes is not self.course_ax:
            return
        start_x, start_y, xlim, ylim = self._pan_origin
        bounds = self.course_ax.bbox
        dx = -(event.x - start_x) / bounds.width * (xlim[1] - xlim[0])
        dy = -(event.y - start_y) / bounds.height * (ylim[1] - ylim[0])
        self.course_ax.set_xlim(xlim[0] - dx, xlim[1] - dx)
        self.course_ax.set_ylim(ylim[0] - dy, ylim[1] - dy)
        self.canvas.draw_idle()

    def _pan_end(self, _event: Any) -> None:
        self._pan_origin = None

    def _wheel_zoom(self, event: Any) -> None:
        if event.inaxes is not self.course_ax or event.xdata is None or event.ydata is None:
            return
        factor = 0.8 if event.button == "up" else 1.25
        xlim, ylim = self.course_ax.get_xlim(), self.course_ax.get_ylim()
        self.course_ax.set_xlim(
            event.xdata + (xlim[0] - event.xdata) * factor,
            event.xdata + (xlim[1] - event.xdata) * factor,
        )
        self.course_ax.set_ylim(
            event.ydata + (ylim[0] - event.ydata) * factor,
            event.ydata + (ylim[1] - event.ydata) * factor,
        )
        self.canvas.draw_idle()

    def _watch_run_inputs(self) -> None:
        """Retire displayed runs after a user changes their defining inputs."""

        self.driving_mode_var.trace_add("write", lambda *_: self._sync_step_controls())
        variables = (
            *self.inputs.values(), self.profile_var, self.driving_mode_var,
            self.ai_half_width_var, self.ai_vehicle_width_var, self.ai_margin_var,
            self.ai_road_condition_var, *self.ai_patch_vars.values(),
            self.compare_a_var, self.compare_b_var,
        )
        for variable in variables:
            variable.trace_add("write", self._schedule_input_invalidation)

    def _run_input_signature(self) -> tuple[str, ...]:
        return (
            self.course_spec.course_id, self.profile_var.get(),
            self.driving_mode_var.get(), self.compare_a_var.get(),
            self.compare_b_var.get(),
            *(value.get() for value in self.inputs.values()),
            self.ai_half_width_var.get(), self.ai_vehicle_width_var.get(),
            self.ai_margin_var.get(), self.ai_road_condition_var.get(),
            *(value.get() for value in self.ai_patch_vars.values()),
        )

    def _schedule_input_invalidation(self, *_change: str) -> None:
        if self.run_in_progress or self._pending_input_invalidation:
            return
        self._pending_input_invalidation = True
        self._update_ai_grid_check_button()
        # One idle callback observes the final values after a profile or
        # course selector has populated several StringVars programmatically.
        generation = self._result_generation
        self._schedule_after(None,
            lambda: self._invalidate_stale_result(expected_generation=generation)
        )

    def _invalidate_stale_result(
        self, *, force: bool = False, expected_generation: int | None = None,
    ) -> None:
        self._pending_input_invalidation = False
        if expected_generation is not None and expected_generation != self._result_generation:
            return
        if not self.run_in_progress and self._calculation_progress_mode in {"complete", "stopped"}:
            self._set_calculation_progress("idle", "Inputs changed · run again")
        if self.run_in_progress:
            return
        self._active_pose_grid_label = ""
        self._active_pose_reference_label = "synthetic centerline (coherent arcs)"
        if not force and not any((
            self._last_result is not None,
            self._comparison_results is not None,
            self._path_comparison is not None,
            self.driver_playback is not None,
            bool(self._displayed_run_records),
        )):
            return
        self._pause_driver_playback()
        self.driver_playback = None
        self._live_decision = None
        self._driver_live_mode = False
        self._pose_live_mode = False
        self._driver_stream_active = False
        self._last_result = None
        self._set_displayed_run_records(())
        self._displayed_road_grip_multiplier = None
        self._displayed_ai_road = None
        self._comparison_results = None
        self._path_comparison = None
        self._clear_ai_grid_check()
        self._selected_path_track = None
        self._set_driver_replay_options({}, selected="—")
        self._update_pose_ai_preview_availability()
        self._driver_playback_time_s = 0.0
        self.driver_progress_var.set(0.0)
        self.driver_progress.configure(state="disabled")
        if self.driver_play_button is not None:
            self.driver_play_button.configure(state="disabled")
        self.driver_run_label.set("Inputs changed · run a lap to load playback")
        self.driver_decision_title.set("Solved cell values")
        for value in self.driver_values.values():
            value.set("—")
        for value in self.driver_decision_values.values():
            value.set("—")
        for value in self.output_values.values():
            value.configure(text="—")
        for value in self.ai_output_values.values():
            value.configure(text="—")
        self.ai_result_text.set("Inputs changed · run the optional AI mode again.")
        if self.ai_compare_button is not None:
            self.ai_compare_button.configure(state="disabled")
        # A switch may have just confirmed a verified Garage save.
        if self.status_text.get() not in (
            PROFILE_COPY_NOTICE, DELETE_COPY_NOTICE, DELETE_NOTICE, SAVE_NOTICE, RELOAD_NOTICE, SETUP_NOTICE,
        ):
            self.status_text.set("Inputs changed · run again")
        self._draw_plots(preserve_course_view=True)
        self._draw_driver_view()

    def _read_road_grip_multiplier(self) -> float:
        try:
            grip_percent = float(self.inputs["road_grip_percent"].get())
        except ValueError as error:
            raise ValueError("Enter a numeric assumed road grip percent.") from error
        if not np.isfinite(grip_percent) or grip_percent <= 0.0:
            raise ValueError("Assumed road grip must be finite and above 0%.")
        return grip_percent / 100.0

    def _read_run_settings(self) -> tuple[float, float]:
        try:
            torque_fraction = float(self.inputs["torque_request_percent"].get()) / 100.0
            solver_step_m = float(self.inputs["solver_step_m"].get())
        except ValueError as error:
            raise ValueError("Enter numeric driver request and Cell size (max) values.") from error
        if not np.isfinite(torque_fraction) or not 0.0 <= torque_fraction <= 1.0:
            raise ValueError("Driver request must be between 0 and 100%.")
        if not np.isfinite(solver_step_m) or not 0.0 < solver_step_m <= self.track.length_m:
            raise ValueError("Cell size (max) must be finite and within the course length.")
        if solver_cell_count_for_course(
            self.course_spec.course_id, self.track, solver_step_m,
        ) > 5000:
            raise ValueError("This Cell size (max) would exceed the 5000-cell compute cap.")
        return torque_fraction, solver_step_m

    def _read_run_inputs(self) -> tuple[VehicleSetup | None, float, float]:
        torque_fraction, solver_step_m = self._read_run_settings()
        profile_id = self.profile_display_to_id[self.profile_var.get()]
        if profile_id != "prius_2026_le" and profile_id not in self.saved_profiles:
            return None, solver_step_m, torque_fraction
        return self._read_vehicle_setup(torque_fraction), solver_step_m, torque_fraction

    def _read_vehicle_setup(self, torque_fraction: float = 1.0) -> VehicleSetup:
        values = {}
        for label, key, unit in CAR_FIELDS:
            field_name = label if unit == "—" else f"{label} ({unit})"
            message = f"{field_name} must be a finite, positive number."
            try:
                value = float(self.inputs[key].get())
            except (ValueError, TypeError, OverflowError) as error:
                raise ValueError(message) from error
            if not isfinite(value) or value <= 0.0:
                raise ValueError(message)
            values[key] = value
        return VehicleSetup(**values, torque_request_fraction=torque_fraction)

    def _ai_mode_selected(self) -> bool:
        return self.driving_mode_var.get() == "AI racing line (experimental)"

    def _on_driving_mode_change(self) -> None:
        self._sync_step_controls()
        state = "normal" if self._ai_mode_selected() and not self.run_in_progress else "disabled"
        for entry in self.ai_entries:
            entry.configure(state=state)
        if self.ai_road_menu is not None:
            self.ai_road_menu.configure(state=state)
        patch_state = (
            state if self.ai_road_condition_var.get() == AI_ROAD_PATCH else "disabled"
        )
        for entry in self.ai_patch_entries:
            entry.configure(state=patch_state)
        if not self._ai_mode_selected() and self.ai_output_box is not None:
            self.ai_output_box.pack_forget()
        self._update_cell_count_hint()
        self._update_pose_ai_preview_availability()

    def _read_ai_road(self) -> PlanarRoad | None:
        """Read one explicit assumed rectangle; None retains uniform physics."""

        scenario = self.ai_road_condition_var.get()
        if scenario == AI_ROAD_UNIFORM:
            return None
        if scenario != AI_ROAD_PATCH:
            raise ValueError("Choose a listed AI trial surface.")
        try:
            values = {key: float(variable.get()) for key, variable in self.ai_patch_vars.items()}
        except ValueError as error:
            raise ValueError("Enter numeric rectangular-patch coordinates and grip.") from error
        if not all(np.isfinite(value) for value in values.values()):
            raise ValueError("Rectangular-patch coordinates and grip must be finite.")
        percent = values.pop("grip_percent_of_base")
        if not 0.0 < percent <= 100.0:
            raise ValueError("Patch grip must be above 0% and at most 100% of base.")
        x_span = values["x_max_m"] - values["x_min_m"]
        y_span = values["y_max_m"] - values["y_min_m"]
        if not all(np.isfinite(span) and span > 0.0 for span in (x_span, y_span)):
            raise ValueError("Patch bounds must have finite, positive X and Y spans.")
        try:
            self.track.validate_coherent_arcs()
        except ValueError as error:
            raise ValueError(
                "A world-fixed patch needs a coherent, closed course. "
                "Choose a synthetic course or a validated imported course. "
                f"Current course: {error}"
            ) from error
        return PlanarRoad(patches=(RectangularGripPatch(
            values["x_min_m"], values["x_max_m"],
            values["y_min_m"], values["y_max_m"], percent / 100.0,
            material_id="user_assumed_rectangular_low_grip",
        ),))

    def _read_ai_assumptions(self) -> tuple[float, float, float]:
        try:
            half_width = float(self.ai_half_width_var.get())
            vehicle_width = float(self.ai_vehicle_width_var.get())
            margin = float(self.ai_margin_var.get())
        except ValueError as error:
            raise ValueError("Enter numeric AI corridor and vehicle-width assumptions.") from error
        if not all(np.isfinite(value) for value in (half_width, vehicle_width, margin)):
            raise ValueError("AI corridor assumptions must be finite.")
        if half_width <= 0 or vehicle_width <= 0 or margin < 0:
            raise ValueError("AI half-width and vehicle width must be positive; margin cannot be negative.")
        if half_width <= 0.5 * vehicle_width + margin:
            raise ValueError("Assumed half-width must exceed half the vehicle width plus margin.")
        return half_width, vehicle_width, margin

    def _set_busy(self, busy: bool) -> None:
        self.run_in_progress = busy
        self._clear_step_map()
        state = "disabled" if busy else "normal"
        self.run_button.configure(state=state)
        if self.stop_lap_button is not None:
            self.stop_lap_button.configure(state="disabled")
        if self.verify_lap_button is not None:
            self.verify_lap_button.configure(state=state)
        if self.open_comparison_button is not None:
            self.open_comparison_button.configure(state=state)
        if self.pose_preview_button is not None:
            self.pose_preview_button.configure(state=state)
        if self.pose_ai_preview_button is not None:
            self.pose_ai_preview_button.configure(
                state=state if self._eligible_selected_ai_pose_track() is not None
                else "disabled",
            )
        if self.pose_save_button is not None:
            self.pose_save_button.configure(
                state="disabled" if busy or self._latest_pose_run is None else "normal"
            )
        if self.pose_load_button is not None:
            self.pose_load_button.configure(state=state)
        if self.pose_scenario_menu is not None:
            self.pose_scenario_menu.configure(state=state)
        if self.pose_offset_entry is not None:
            self.pose_offset_entry.configure(state=state)
        if self.saved_runs_button is not None:
            self.saved_runs_button.configure(
                state="disabled" if busy or not self._displayed_run_records else "normal"
            )
        self.compare_button.configure(state=state)
        self.profile_menu.configure(state=state)
        self.compare_a_menu.configure(state=state)
        self.compare_b_menu.configure(state=state)
        profile_state = "disabled" if self._profile_store_blocked else state
        if self.reload_profile_button is not None:
            self.reload_profile_button.configure(state=state)
        for button in (self.save_setup_button, self.restore_setup_button):
            if button is not None:
                button.configure(state=state)
        self.save_profile_button.configure(state=profile_state)
        self.delete_profile_button.configure(state=profile_state)
        self.course_menu.configure(state=state)
        self.import_course_button.configure(state=state)
        self.driving_mode_menu.configure(state=state)
        editable = (
            self.profile_display_to_id.get(self.profile_var.get()) == "prius_2026_le"
            or self.profile_display_to_id.get(self.profile_var.get()) in self.saved_profiles
        )
        for key, entry in self.entry_by_key.items():
            entry.configure(
                state="disabled" if busy or (key in CAR_INPUT_KEYS and not editable) else "normal"
            )
        self._on_driving_mode_change()
        self._update_ai_grid_check_button()

    def _begin_live_calculation(
        self, name: str, *, preparing: str = "Preparing course and speed limits",
    ) -> None:
        """Clear old results before accepted model cells arrive."""

        self.progress_queue = queue.Queue(maxsize=1)
        self._set_calculation_progress(
            "indeterminate", f"{preparing} · pass progress unavailable",
        )
        self._last_result = None
        self._set_displayed_run_records(())
        self._displayed_road_grip_multiplier = None
        self._displayed_ai_road = None
        self._comparison_results = None
        self._selected_path_track = None
        self._path_comparison = None
        self._clear_ai_grid_check()
        self._update_pose_ai_preview_availability()
        if self.ai_compare_button is not None:
            self.ai_compare_button.configure(state="disabled")
        self._draw_plots(preserve_course_view=True)
        self._set_driver_replay_options({}, selected="—")
        self._pause_driver_playback()
        self.driver_playback = None
        self._live_decision = None
        self.driver_note_var.set(REFERENCE_DRIVER_NOTE)
        self._set_driver_box_mode(pose=False)
        self.driver_decision_title.set("Last accepted cell · model values")
        self._driver_playback_time_s = 0.0
        self._driver_live_mode = True
        self._pose_live_mode = False
        self._driver_stream_active = True
        self._driver_preview_track = self.track
        self._driver_live_update_serial += 1
        self.driver_progress_var.set(0.0)
        for value in self.driver_values.values():
            value.set("—")
        for value in self.driver_decision_values.values():
            value.set("—")
        for value in self.output_values.values():
            value.configure(text="—")
        for value in self.ai_output_values.values():
            value.configure(text="—")
        self.driver_run_label.set(f"Preparing {name} · path and speed limits")
        if self.driver_play_button is not None:
            self.driver_play_button.configure(state="disabled")
        self.driver_progress.configure(state="disabled")
        self._switch_tab("Driver view")

    def _queue_live_progress(
        self, name: str, phase: str, track: Any, snapshot: Any,
    ) -> None:
        """Keep only the newest accepted cell when the UI draws more slowly."""

        update = (name, phase, track, snapshot)
        job = getattr(self, "_lap_job", None)
        if job is not None and not job.stepping:
            job = None
        with job._decision if job is not None else nullcontext():
            if job is not None:
                if job.worker is not None and current_thread() is not job.worker:
                    return
                if job.paused and (snapshot is not job.accepted or job.step_update is not None):
                    return
            try:
                self.progress_queue.put_nowait(update)
            except queue.Full:
                try:
                    self.progress_queue.get_nowait()
                except queue.Empty:
                    pass
                try:
                    self.progress_queue.put_nowait(update)
                except queue.Full:
                    pass
            if job is not None and job.paused:
                job.step_update = update

    def _poll_live_progress(self) -> None:
        latest = None
        while True:
            try:
                latest = self.progress_queue.get_nowait()
            except queue.Empty:
                break
        if not self.run_in_progress:
            return
        job = self._lap_job
        if job is not None and job.stop_requested:
            return
        if job is not None and job.stepping and job.paused:
            # Compare by identity before any HUD, plot or progress mutation.
            # The slot may be empty, stale or even carry an equal-valued copy.
            latest = job.step_update
            if (
                latest is None or latest[3] is not job.accepted
                or self._displayed_step is job.accepted
            ):
                return
        if latest is None:
            return
        name, phase, track, snapshot = latest
        if isinstance(snapshot, (PathConstraintProgressSnapshot, SpeedPeriodicPhaseSnapshot)):
            # Constraint preparation and unrecorded seam-speed probes have no
            # accepted vehicle pose or trustworthy overall percentage.
            self._driver_live_update_serial += 1
            self.driver_playback = None
            self._live_decision = None
            self._driver_playback_time_s = 0.0
            self._driver_preview_track = self.track
            for value in self.driver_values.values():
                value.set("—")
            for value in self.driver_decision_values.values():
                value.set("—")
            if isinstance(snapshot, SpeedPeriodicPhaseSnapshot):
                if snapshot.phase == "speed_seam_probe":
                    description = (
                        f"{name}: {phase} · speed-seam probe pass "
                        f"{snapshot.pass_number} (limit {snapshot.maximum_passes}); "
                        "cell progress unavailable"
                    )
                else:
                    description = (
                        f"{name}: {phase} · final lap pass "
                        f"{snapshot.pass_number} (limit {snapshot.maximum_passes}); "
                        "waiting for first accepted cell"
                    )
                self._set_calculation_progress("indeterminate", description)
                self.driver_run_label.set(
                    f"{name} · {phase} · model pass preparing · no vehicle pose"
                )
            elif snapshot.phase == "local_limits":
                fraction = snapshot.completed_cells / snapshot.cell_count
                description = (
                    f"{name}: {phase} · local speed limits · "
                    f"{snapshot.completed_cells}/{snapshot.cell_count} cells "
                    f"({fraction:.0%} of this phase)"
                )
                self._set_calculation_progress(
                    "determinate", description, fraction=fraction,
                )
                self.driver_run_label.set(
                    f"{name} · preparing path speed limits · no vehicle pose"
                )
            else:
                description = (
                    f"{name}: {phase} · cyclic braking pass "
                    f"{snapshot.pass_number} · "
                    f"{snapshot.completed_cells}/{snapshot.cell_count} cells; "
                    "convergence pending"
                )
                self._set_calculation_progress("indeterminate", description)
                self.driver_run_label.set(
                    f"{name} · preparing path speed limits · no vehicle pose"
                )
            self._draw_driver_view()
            return
        try:
            playback = DriverPlayback(
                track,
                {
                    "vehicle.time_s": (snapshot.elapsed_time_s,),
                    "vehicle.distance_m": (snapshot.lap_station_m,),
                    "vehicle.speed_mps": (snapshot.speed_mps,),
                    "vehicle.lateral_acceleration_mps2": (
                        snapshot.lateral_acceleration_mps2,
                    ),
                },
            )
        except ValueError:
            # A malformed progress snapshot must never interrupt the physics
            # worker in continuous mode. A step cannot await an unseen frame.
            if self._lap_job is not None and self._lap_job.stepping:
                raise
            return
        self.driver_playback = playback
        self._driver_preview_track = None
        self._driver_live_update_serial += 1
        update_serial = self._driver_live_update_serial
        self._live_decision = DriverCellDecision(**{
            key: getattr(snapshot, key, None)
            for key, _title, _scale, _format in DRIVER_CELL_BOXES
        })
        self._driver_playback_time_s = snapshot.elapsed_time_s
        self.driver_run_label.set(
            f"{name} · {phase} · accepted cell "
            f"{snapshot.cell_index + 1}/{snapshot.cell_count} · reference path"
        )
        cell_number = snapshot.cell_index + 1
        cell_count = snapshot.cell_count
        if cell_count > 0 and 1 <= cell_number <= cell_count:
            fraction = cell_number / cell_count
            self._set_calculation_progress(
                "determinate",
                f"Current pass · {name}: {phase} · "
                f"{cell_number}/{cell_count} cells ({fraction:.0%})",
                fraction=fraction,
            )
        held = job is not None and job.paused and job.accepted is snapshot
        if held:
            self._displayed_step = snapshot
        self._render_driver_frame()
        if held:
            self.status_text.set(
                f"Paused at cell {cell_number}/{cell_count} · Next cell, Resume lap or Stop lap."
            )
            self._sync_step_controls()
            return  # An intentional pause is not a stalled calculation.
        phase_complete = snapshot.cell_index + 1 == snapshot.cell_count
        # A completed AI trial may start a dry seam-speed pass.  A longer
        # interval without accepted cells may also mean slow or failed model
        # work; in either case do not leave a stale car-fixed frame on screen.
        self._schedule_after(
            100 if phase_complete else 500,
            lambda: self._show_driver_preview_after_phase(
                update_serial, name, phase, phase_complete=phase_complete,
            ),
        )

    def _show_driver_preview_after_phase(
        self, update_serial: int, name: str, phase: str,
        *, phase_complete: bool = True,
    ) -> None:
        if (
            not self.run_in_progress or not self._driver_live_mode
            or update_serial != self._driver_live_update_serial
            or (self._lap_job is not None and self._lap_job.paused)
        ):
            return
        self._driver_preview_track = self.track
        self.driver_run_label.set(
            f"{name} · {phase} complete · model work continuing"
            if phase_complete else
            f"{name} · last accepted {phase} step · waiting for model"
        )
        self._set_calculation_progress(
            "indeterminate",
            (
                f"{name}: {phase} pass complete · preparing next work"
                if phase_complete else
                f"{name}: {phase} · waiting for next accepted cell"
            ),
        )
        self._draw_driver_view()

    def _vehicle_for_profile(
        self, profile_id: str, setup: VehicleSetup | None
    ) -> tuple[Any, Any]:
        if profile_id == "prius_2026_le" or profile_id.startswith("user:"):
            if setup is None:
                raise ValueError("A saved Prius setup is required")
            _, manifest = build_vehicle("prius_2026_le")
            return make_prius_benchmark(setup), manifest
        return build_vehicle(profile_id)

    def _save_run_record(
        self, *, result: Any, vehicle: Any, manifest: Any,
        solver_track: Any, profile_id: str, profile_name: str,
        setup: VehicleSetup | None, step_m: float, torque_fraction: float,
        road_grip_multiplier: float = 1.0,
        cell_road_grip_multiplier: tuple[float, ...] | None = None,
        track_id: str | None = None,
        path_planning: dict[str, Any] | None = None,
        starting_speed_mps: float | None = None,
        receipt_sink: Callable[[RunSaveReceipt], None] | None = None,
    ) -> str:
        """Persist the exact effective setup and aligned lap telemetry."""

        settings = LapRunSettings.from_track(
            solver_track,
            track_id=track_id or self.course_spec.course_id,
            solver_step_m=step_m,
            solver_settings=path_solver_settings(vehicle),
            torque_request_fraction=torque_fraction,
            road_grip_multiplier=road_grip_multiplier,
            cell_road_grip_multiplier=cell_road_grip_multiplier,
            endurance_config=replace(
                endurance_run_config(vehicle),
                starting_speed_mps=starting_speed_mps,
            ),
            profile_id=profile_id,
            profile_label=profile_name,
            source_course=json.loads(self.course_source_json),
            path_planning=path_planning,
        )
        default_prius = VehicleSetup(torque_request_fraction=torque_fraction)
        overrides = (
            asdict(setup)
            if setup is not None and (
                profile_id.startswith("user:") or setup != default_prius
            )
            else None
        )
        record = capture_lap_run(
            result, manifest, settings, actual_vehicle=vehicle,
            user_overrides=overrides,
        )
        path = default_run_directory() / f"{record.run_id}.json"
        if receipt_sink is None:
            record.save(path)
        else:
            receipt_sink(record.save_with_receipt(path))
        return record.run_id

    @staticmethod
    def _fit_menu_text(event: tk.Event) -> None:
        """Leave room for the native menu indicator without truncating the choice."""
        if not isinstance(event.widget, tk.Menubutton):
            return
        if event.width > 80:
            width = event.width - 46
            if event.widget.winfo_pixels(event.widget.cget("wraplength")) != width:
                event.widget.configure(wraplength=width, justify="left")

    @staticmethod
    def _wrap_label_to_width(event: tk.Event) -> None:
        if not isinstance(event.widget, tk.Label):
            return
        if event.width > 40:
            width = event.width - 8
            if event.widget.winfo_pixels(event.widget.cget("wraplength")) != width:
                event.widget.configure(wraplength=width)

    def _open_simulator_map(self) -> None:
        from lapsim.resources import open_simulator_map

        try:
            if not open_simulator_map():
                raise OSError("No browser could open the simulator map. Open docs/simulator_flowchart/index.html from the team ZIP.")
        except (OSError, ValueError) as error:
            messagebox.showerror("Could not open simulator map", str(error), parent=self.root)

    def _open_basic_dynamics(self) -> None:
        if self._launch_or_close_blocked():
            return
        from .basic_dynamics import BasicDynamicsLab

        BasicDynamicsLab(self.root)

    def _open_dynamics_lab(self) -> None:
        self._new_lab()

    def _new_lab(
        self, draft: tuple[str, ManeuverSettings] | tuple[str | None, dict[str, str | bool]] | None = None,
    ) -> bool:
        if self._launch_or_close_blocked():
            return False
        from .dynamics_lab import DynamicsLab

        self._opening_lab = True
        try:
            # A copied setup is a sibling, never a child of the history
            # window. Both labs keep their own worker and root-close ticket.
            lab = DynamicsLab(self.root, dark=self.is_dark.get())
            self._dynamics_labs += (lab,)
            lab.open_draft = self._new_lab
            if draft is not None:
                try:
                    source, setup = draft
                    if isinstance(setup, dict):
                        lab.restore_draft(source, setup)
                    elif source is not None:
                        lab.populate_draft(source, setup)
                    else:
                        raise ValueError("Missing comparison source.")
                except Exception:
                    # An incomplete new window has no user edits.
                    lab._draft_baseline = None
                    lab.close()
                    raise
            return True
        finally:
            self._opening_lab = False

    def _start_pose_preview(self, *, use_selected_ai_path: bool = False) -> None:
        """Run a bounded synthetic control experiment outside the lap model."""

        if self._launch_or_close_blocked() or self.run_in_progress:
            return
        selected_ai_track = (
            self._eligible_selected_ai_pose_track() if use_selected_ai_path else None
        )
        if use_selected_ai_path and selected_ai_track is None:
            self._update_pose_ai_preview_availability()
            messagebox.showerror(
                "Selected AI path unavailable", self.pose_ai_availability.get(),
                parent=self.root,
            )
            return
        scenario = self.pose_scenario_var.get()
        if scenario not in (POSE_SCENARIO_UNIFORM, POSE_SCENARIO_PATCH):
            raise ValueError(f"Unknown synthetic pose scenario: {scenario!r}")
        try:
            offset_m = self._read_pose_offset_m()
            requested_cell_m, pose_track = self._read_pose_grid(selected_ai_track)
        except ValueError as error:
            messagebox.showerror("Check pose preview inputs", str(error), parent=self.root)
            return
        reference_geometry = (
            "sampled_polyline" if use_selected_ai_path else "coherent_arcs"
        )
        self._active_pose_scenario = scenario
        self._active_pose_offset_m = offset_m
        self._active_pose_reference_label = (
            "eligible selected AI path (sampled polyline)"
            if use_selected_ai_path else "synthetic centerline (coherent arcs)"
        )
        self._active_pose_grid_label = (
            f"requested Cell size (max) {requested_cell_m:g} m · "
            f"effective pose grid {pose_track.cell_count:,} cells, "
            f"max {max(pose_track.cell_length_m):.3g} m"
        )
        self._latest_pose_run = None
        self.pose_record_status.set("Current synthetic trace has not been saved.")
        description = self._active_pose_description()
        self.progress_queue = queue.Queue(maxsize=1)
        self.pose_progress_queue = queue.Queue(maxsize=1)
        self._set_busy(True)
        self._set_driver_replay_options({}, selected="—")
        self._pause_driver_playback()
        self.driver_playback = None
        self._live_decision = None
        self._driver_playback_time_s = 0.0
        self._driver_live_mode = True
        self._pose_live_mode = True
        self._driver_stream_active = True
        self._driver_preview_track = None
        self._driver_live_update_serial += 1
        self.driver_note_var.set(self._pose_reference_note(reference_geometry))
        self._set_driver_box_mode(pose=True)
        self.driver_decision_title.set("Live pose and tracking · controls after replay")
        self.driver_run_label.set(
            f"Synthetic pose model · {description} · preparing 80 m preview"
        )
        self.driver_progress_var.set(0.0)
        self.driver_progress.configure(state="disabled")
        if self.driver_play_button is not None:
            self.driver_play_button.configure(state="disabled")
        for value in self.driver_values.values():
            value.set("—")
        for value in self.driver_decision_values.values():
            value.set("—")
        self._set_calculation_progress(
            "indeterminate",
            f"Synthetic pose preview · {description} · preparing four-wheel model",
        )
        self.pose_preview_status.set(
            f"Running 80 m synthetic pose preview · {description}; "
            "engineering lap outputs are separate."
        )
        self.run_started_at = time.perf_counter()
        self._switch_tab("Driver view")
        self._draw_driver_view()
        threading.Thread(
            target=self._calculate_pose_preview,
            args=(scenario, offset_m, pose_track, reference_geometry), daemon=True,
        ).start()

    def _calculate_pose_preview(
        self, scenario: str, offset_m: float, track: SpatialTrack | None = None,
        reference_geometry: str = "coherent_arcs",
    ) -> None:
        try:
            if track is None:
                track = load_course(SYNTHETIC_DEMO_COURSE_ID)
            environment = _pose_preview_environment(scenario)

            def on_progress(sample: PoseDriverSample, state: PlanarState) -> None:
                latest = (track, sample, state)
                try:
                    self.pose_progress_queue.put_nowait(latest)
                except queue.Full:
                    try:
                        self.pose_progress_queue.get_nowait()
                    except queue.Empty:
                        pass
                    try:
                        self.pose_progress_queue.put_nowait(latest)
                    except queue.Full:
                        pass

            run = run_pose_driver(
                track=track, environment=environment,
                settings=PoseDriverSettings(
                    initial_lateral_offset_m=offset_m,
                    reference_geometry=reference_geometry,
                ),
                progress_callback=on_progress,
            )
            self.result_queue.put(("pose_preview", run, None))
        except Exception as error:
            self.result_queue.put(("pose_preview", None, error))

    def _save_pose_record(self) -> None:
        """Save the last frozen synthetic trace, never an endurance lap."""

        if (
            self._launch_or_close_blocked() or self.run_in_progress
            or self._latest_pose_run is None
        ):
            return
        record_directory = default_pose_run_directory()
        record_directory.mkdir(parents=True, exist_ok=True)
        path = filedialog.asksaveasfilename(
            parent=self.root, title="Save synthetic pose trace",
            initialdir=str(record_directory),
            initialfile="synthetic_pose_trace.json",
            defaultextension=".json",
            filetypes=(("JSON record", "*.json"),),
        )
        if self._launch_or_close_blocked() or not path:
            return
        run = self._latest_pose_run
        self._set_busy(True)
        self.pose_record_status.set("Checking dynamics and controller; saving trace…")
        self._set_calculation_progress(
            "indeterminate", "Saving synthetic pose trace · checking controls",
        )
        threading.Thread(
            target=self._write_pose_record, args=(run, Path(path)), daemon=True,
        ).start()

    def _write_pose_record(self, run: PoseDriverRun, path: Path) -> None:
        try:
            record = PoseRunRecord.capture(run)
            record.save(path)
            controller_report = getattr(record, "controller_report", None)
            checked_controls = (
                controller_report.checked_controls
                if controller_report is not None else None
            )
            self.result_queue.put((
                "pose_record_saved", (path, record.content_id, checked_controls), None,
            ))
        except Exception as error:
            self.result_queue.put(("pose_record_saved", None, error))

    @staticmethod
    def _pose_controller_check_label(checked_controls: int | None) -> str:
        if checked_controls is None:
            return "legacy controller decisions not checked"
        if checked_controls == 0:
            return "no driven controls; no controller decisions to check"
        return f"declared controller agrees on {checked_controls:,} controls"

    def _load_pose_record(self) -> None:
        if self._launch_or_close_blocked() or self.run_in_progress:
            return
        record_directory = default_pose_run_directory()
        path = filedialog.askopenfilename(
            parent=self.root, title="Load synthetic pose trace",
            initialdir=str(record_directory if record_directory.is_dir() else Path.home()),
            filetypes=(("JSON record", "*.json"),),
        )
        if self._launch_or_close_blocked() or not path:
            return
        self._set_busy(True)
        self.pose_record_status.set("Loading and checking synthetic trace…")
        self._set_calculation_progress(
            "indeterminate", "Loading synthetic pose trace · checking controls",
        )
        threading.Thread(
            target=self._read_pose_record, args=(Path(path),), daemon=True,
        ).start()

    def _read_pose_record(self, path: Path) -> None:
        try:
            record = PoseRunRecord.load(path)
            self.result_queue.put(("pose_record_loaded", (path, record), None))
        except Exception as error:
            self.result_queue.put(("pose_record_loaded", None, error))

    def _poll_pose_progress(self) -> None:
        latest = None
        while True:
            try:
                latest = self.pose_progress_queue.get_nowait()
            except queue.Empty:
                break
        if latest is None or not self.run_in_progress or not self._pose_live_mode:
            return
        track, sample, state = latest
        target_m = 80.0
        fraction = min(max(sample.progress_m / target_m, 0.0), 1.0)
        self._set_calculation_progress(
            "determinate",
            f"Synthetic pose preview · {self._active_pose_description()} · "
            f"{sample.progress_m:.1f}/{target_m:.0f} m "
            f"({fraction:.0%} of target distance) · "
            f"{sample.time_s:.2f} s pose-model time",
            fraction=fraction,
        )
        self.driver_playback = PoseDriverLivePlayback(track, sample, state)
        self._driver_playback_time_s = sample.time_s
        self.driver_run_label.set(
            f"Synthetic pose model · {self._active_pose_description()} · live · "
            f"{sample.progress_m:.1f}/{target_m:.0f} m · "
            f"{sample.time_s:.2f} s pose-model time"
        )
        self._render_driver_frame()

    def _post_lap_result(
        self, event: tuple[str, Any, BaseException | None],
    ) -> None:
        job = self._lap_job
        if job is not None and job.worker is not None and current_thread() is job.worker:
            if job.terminal is not None:
                return
            # Bind exactly one queue object to this worker, even on retries
            # with the same inputs, run ID or thread identifier.
            job.terminal = event
        elif self._has_retired_lap or (job is not None and self.run_in_progress):
            # Preserve direct non-busy calls on a fresh reader. A managed
            # run accepts only its worker, even as it finishes.
            return
        self.result_queue.put(event)

    def _start_lap_worker(
        self, kind: str, *, target: Callable[..., None], args: tuple[Any, ...],
        stepping: bool = False,
    ) -> None:
        """Give one launch either to its worker or to startup error recovery."""
        job = self._lap_job = _LapJob(kind, stepping=stepping and kind == "single")

        def startup_failure(error: Exception) -> None:
            job.terminal = (kind, None, error)
            self.result_queue.put(job.terminal)

        try:
            lock = Lock()
            worker = threading.Thread(target=target, args=args, daemon=True)
            job.worker = worker
            pending: Callable[[], None] | None = worker.run
        except Exception as error:
            startup_failure(error)
            return

        def claim() -> Callable[[], None] | None:
            nonlocal pending
            with lock:
                run, pending = pending, None
                return run

        def run_once() -> None:
            run = claim()
            if run is not None:
                run()

        try:
            # Guard Thread.run so the target and its arguments stay unchanged.
            worker.run = run_once
            worker.start()
        except Exception as error:
            # A late run cannot enter after recovery. An entered worker owns its result.
            if claim() is not None:
                startup_failure(error)

    def _sync_step_controls(self) -> None:
        if self.step_lap_button is None or self.resume_lap_button is None:
            return
        job = self._lap_job
        idle = not self.run_in_progress and job is None and not self._ai_mode_selected()
        ready = (
            job is not None and job.paused and not job.prompting and not job.closing
            and self._displayed_step is not None and self._displayed_step is job.accepted
        )
        self.step_lap_button.configure(
            text="Next cell" if job is not None and job.stepping else "Step lap",
            state="normal" if idle or ready else "disabled",
        )
        self.resume_lap_button.configure(state="normal" if ready else "disabled")

    def _step_lap(self) -> None:
        if self._lap_job is None:
            self._start_run(stepping=True)
        else:
            self._advance_lap(resume=False)

    def _resume_lap(self) -> None:
        self._advance_lap(resume=True)

    def _advance_lap(self, *, resume: bool) -> None:
        job = self._lap_job
        if (
            self._launch_or_close_blocked() or job is None or not job.stepping
            or self._displayed_step is None or self._displayed_step is not job.accepted
            or not job.advance(resume=resume)
        ):
            return
        self._clear_step_map()
        self._sync_step_controls()
        self.status_text.set("Resuming lap…" if resume else "Calculating next cell…")

    def _start_run(self, *, stepping: bool = False) -> None:
        if self._launch_or_close_blocked() or self.run_in_progress:
            return
        if stepping and self._ai_mode_selected():
            return
        try:
            setup, step_m, torque_fraction = self._read_run_inputs()
            road_grip_multiplier = self._read_road_grip_multiplier()
            ai_assumptions = self._read_ai_assumptions() if self._ai_mode_selected() else None
            ai_road = self._read_ai_road() if ai_assumptions is not None else None
        except ValueError as error:
            messagebox.showerror("Check vehicle inputs", str(error), parent=self.root)
            return
        profile_id = self.profile_display_to_id[self.profile_var.get()]
        profile_name = self.profile_id_to_display[profile_id]
        if ai_assumptions is not None:
            self._path_comparison = None
            self.ai_result_text.set(
                "Evaluating geometric centerline and bounded AI path trials…"
            )
            if self.ai_compare_button is not None:
                self.ai_compare_button.configure(state="disabled")
        self._active_run_input_signature = self._run_input_signature()
        self._set_busy(True)
        self._begin_live_calculation(
            profile_name,
            preparing=(
                "Planning AI path and preparing model"
                if ai_assumptions else "Preparing course and speed limits"
            ),
        )
        self.run_started_at = time.perf_counter()
        self.status_text.set(
            f"Calculating {profile_name}"
            + (" with experimental AI path…" if ai_assumptions else f" with Cell size (max) {step_m:g} m…")
        )
        self._start_lap_worker(
            "ai_single" if ai_assumptions else "single",
            target=self._calculate_ai_single if ai_assumptions else self._calculate_single,
            args=(profile_id, profile_name, setup, step_m, torque_fraction)
                 + ((ai_assumptions,) if ai_assumptions else ())
                 + (road_grip_multiplier,)
                 + ((ai_road,) if ai_assumptions else ()),
            **({"stepping": True} if stepping else {}),
        )
        if stepping:
            self._sync_step_controls()
        if ai_assumptions is None and self.stop_lap_button is not None:
            self.stop_lap_button.configure(state="normal")

    def _stop_lap(self) -> None:
        job = self._lap_job
        if job is None or job.kind != "single" or job.prompting or job.closing:
            return
        if self.stop_lap_button is not None:
            self.stop_lap_button.configure(state="disabled")
        if job.request_stop():
            self._clear_step_map()
            self._sync_step_controls()
            self._driver_live_update_serial += 1
            self._set_calculation_progress("stopped", "Stop requested · waiting for worker")
            self.status_text.set("Stopping at the next model boundary…")
        elif job.saving:
            self.status_text.set("Saving has started. Waiting for the result.")

    def _start_comparison(self) -> None:
        if self._launch_or_close_blocked() or self.run_in_progress:
            return
        try:
            torque_fraction, step_m = self._read_run_settings()
            road_grip_multiplier = self._read_road_grip_multiplier()
            if CHOOSE_CAR in (self.compare_a_var.get(), self.compare_b_var.get()):
                raise ValueError("Choose both comparison cars again after the Garage change.")
            first_id = self.profile_display_to_id[self.compare_a_var.get()]
            second_id = self.profile_display_to_id[self.compare_b_var.get()]
            if first_id == second_id:
                raise ValueError("Choose two different car profiles to compare.")
        except (ValueError, KeyError) as error:
            messagebox.showerror("Check comparison", str(error), parent=self.root)
            return
        plans = []
        for profile_id in (first_id, second_id):
            saved = self.saved_profiles.get(profile_id)
            setup = saved.setup(torque_fraction) if saved else (
                VehicleSetup(torque_request_fraction=torque_fraction)
                if profile_id == "prius_2026_le" else None
            )
            plans.append((profile_id, self.profile_id_to_display[profile_id], setup))
        self._active_run_input_signature = self._run_input_signature()
        self._set_busy(True)
        self._begin_live_calculation(
            "Car comparison", preparing="Preparing two cars and common speed limits",
        )
        self.run_started_at = time.perf_counter()
        self.status_text.set(
            f"Comparing two cars on the same course with Cell size (max) {step_m:g} m…"
        )
        self._start_lap_worker(
            "comparison",
            target=self._calculate_comparison,
            args=(tuple(plans), step_m, torque_fraction, road_grip_multiplier),
        )

    def _calculate_single(
        self,
        profile_id: str,
        profile_name: str,
        setup: VehicleSetup | None,
        step_m: float,
        torque_fraction: float,
        road_grip_multiplier: float = 1.0,
    ) -> None:
        job = getattr(self, "_lap_job", None)
        if job is not None and job.worker is not current_thread():
            job = None  # Direct, synchronous readers do not own a managed lap.
        try:
            if job is not None:
                job.check_stop()
            solver_track = solver_track_for_course(
                self.course_spec.course_id, self.track, step_m,
            )
            vehicle, manifest = self._vehicle_for_profile(profile_id, setup)
            apply_uniform_road_grip(vehicle, road_grip_multiplier)
            last_progress_post_s = float("-inf")

            def on_constraints(snapshot: Any) -> None:
                self._queue_live_progress(profile_name, "Centerline model", None, snapshot)
                if job is not None:
                    job.check_stop()

            def on_progress(snapshot: Any) -> None:
                nonlocal last_progress_post_s
                if job is not None and job.stepping and snapshot.cell_index + 1 < snapshot.cell_count:
                    job.wait_at_cell(snapshot, lambda: self._queue_live_progress(
                        profile_name, "Centerline model", solver_track, snapshot,
                    ))
                    job.check_stop()
                    return
                now = time.perf_counter()
                if (
                    now - last_progress_post_s >= 0.1
                    or snapshot.cell_index + 1 == snapshot.cell_count
                ):
                    self._queue_live_progress(
                        profile_name, "Centerline model", solver_track, snapshot
                    )
                    last_progress_post_s = now
                # Check every accepted cell, independent of the display throttle.
                if job is not None:
                    job.accepted = snapshot
                    job.check_stop()

            result = run_one_lap(
                vehicle,
                solver_track,
                torque_request_fraction=torque_fraction,
                progress_callback=on_progress,
                constraint_progress_callback=on_constraints,
            )
            if job is not None:
                job.check_stop(before_save=True)
            if result.completed:
                summarize_lap(result, self.track.length_m)
            receipts: list[RunSaveReceipt] = []
            run_id = self._save_run_record(
                result=result, vehicle=vehicle, manifest=manifest,
                solver_track=solver_track, profile_id=profile_id,
                profile_name=profile_name, setup=setup, step_m=step_m,
                torque_fraction=torque_fraction,
                road_grip_multiplier=road_grip_multiplier,
                receipt_sink=receipts.append,
            )
            self._post_lap_result(
                ("single", (
                    profile_name, step_m, result, run_id, solver_track,
                    road_grip_multiplier, *receipts,
                ), None)
            )
        except Exception as error:
            self._post_lap_result(("single", None, error))

    def _calculate_ai_single(
        self,
        profile_id: str,
        profile_name: str,
        setup: VehicleSetup | None,
        step_m: float,
        torque_fraction: float,
        assumptions: tuple[float, float, float],
        road_grip_multiplier: float = 1.0,
        road: PlanarRoad | None = None,
    ) -> None:
        """Compare geometry-derived paths without changing the default lap."""

        try:
            # Lazy import keeps the centerline button free of optimization work.
            from lapsim.optimization.racing_line import (
                RacingLinePlanner, TrackCorridor, compare_lines_with_lap_model,
            )

            if road is not None and len(road.patches) != 1:
                raise ValueError("Desktop AI road scenario needs exactly one rectangle")

            half_width_m, vehicle_width_m, safety_margin_m = assumptions
            vehicle, manifest = self._vehicle_for_profile(profile_id, setup)
            apply_uniform_road_grip(vehicle, road_grip_multiplier)
            # Freeze the exact effective pre-run car for optional sensitivity QA.
            grid_check_vehicle = deepcopy(vehicle)
            corridor = TrackCorridor.constant(
                self.track,
                left_width_m=half_width_m,
                right_width_m=half_width_m,
                vehicle_width_m=vehicle_width_m,
                safety_margin_m=safety_margin_m,
                source="user-assumed uniform half-width; no surveyed boundaries",
            )
            planner = RacingLinePlanner(maximum_cell_length_m=step_m)
            plan = planner.plan(self.track, corridor)
            last_progress_post_s = float("-inf")
            last_progress_phase = ""
            phase_labels = {
                "baseline": "Geometric centerline",
                "full": "Full AI line",
                "half": "Half AI line",
                "three_quarter": "Three-quarter AI line",
                "adaptive": "Car-adaptive AI line",
                "grip_detour": "Grip-aware detour",
            }

            def on_progress(phase: str, phase_track: Any, snapshot: Any) -> None:
                nonlocal last_progress_post_s, last_progress_phase
                now = time.perf_counter()
                if phase != last_progress_phase:
                    last_progress_post_s = float("-inf")
                    last_progress_phase = phase
                if (
                    now - last_progress_post_s >= 0.1
                    or snapshot.cell_index + 1 == snapshot.cell_count
                ):
                    label = phase_labels.get(phase, phase)
                    self._queue_live_progress(
                        profile_name, label, phase_track, snapshot
                    )
                    last_progress_post_s = now

            comparison = compare_lines_with_lap_model(
                vehicle, plan, torque_request_fraction=torque_fraction,
                progress_callback=on_progress,
                constraint_progress_callback=lambda phase, snapshot: self._queue_live_progress(
                    profile_name, phase_labels.get(phase, phase), None, snapshot,
                ),
                phase_progress_callback=lambda phase, snapshot: self._queue_live_progress(
                    profile_name, phase_labels.get(phase, phase), None, snapshot,
                ),
                speed_periodic=True,
                minimum_selection_gain_s=AI_SELECTION_MARGIN_S,
                road=road,
                maximum_detour_cell_length_m=step_m,
            )
            selected_mode = comparison.selected_mode
            selected_run = comparison.selected_run
            selected_track = comparison.selected_track
            baseline_valid = comparison.baseline_time_s is not None
            if (
                not baseline_valid
                and comparison.candidate_run is not None
                and comparison.candidate_time_s is not None
            ):
                # Show the completed candidate, but never call it a time gain.
                selected_mode = "candidate_only_baseline_failed"
                selected_run = comparison.candidate_run
                selected_track = comparison.candidate_track
            if selected_run is None:
                # Preserve a failed attempt for diagnosis when the simulator
                # returned a run object for at least one path.
                selected_run = next(
                    (
                        run for run in (
                            comparison.baseline_run, comparison.candidate_run
                        )
                        if run is not None and run.completed
                    ),
                    None,
                ) or comparison.baseline_run or comparison.candidate_run
                selected_track = (
                    plan.baseline_track if selected_run is comparison.baseline_run
                    else comparison.candidate_track
                )
                selected_mode = "no_comparable_path"
            if selected_run is None:
                raise ValueError(
                    "Neither geometric path returned a lap record: "
                    f"centerline={comparison.baseline_error}; "
                    f"candidate={comparison.candidate_error}"
                )
            source_geometry = {
                "distance_m": self.track.distance_m,
                "x_m": self.track.x_m,
                "y_m": self.track.y_m,
                "curvature_per_m": self.track.curvature_per_m,
            }
            source_hash = sha256(
                json.dumps(source_geometry, sort_keys=True, separators=(",", ":"),
                           allow_nan=False).encode("utf-8")
            ).hexdigest()
            ai_track_id = (
                "team_endurance_xy_derived_assumed_corridor"
                if self.course_spec.course_id == DEFAULT_COURSE_ID else
                f"{self.course_spec.course_id}_xy_derived_assumed_corridor"
            )
            if road is None:
                road_condition = {"mode": "assumed_uniform_surface"}
            else:
                from lapsim.optimization.road_grip_schedule import (
                    ROAD_GRIP_SCHEDULE_MAPPING_VERSION,
                )

                road_condition = {
                    "mode": "assumed_world_fixed_low_grip_rectangle",
                    "mapping_version": ROAD_GRIP_SCHEDULE_MAPPING_VERSION,
                    "base_material_id": road.base_material_id,
                    "base_friction_multiplier": road.base_friction_multiplier,
                    "patches": [asdict(patch) for patch in road.patches],
                    "policy": "minimum_nominal_wheel_contact_grip_for_whole_cell",
                    "contact_resolution_m": 0.01,
                    "measured": False,
                }
            path_planning = {
                "mode": "experimental_racing_line",
                "algorithm": "periodic_cubic_minimum_curvature_slsqp_v7_continuous_scalar_clearance",
                "fourth_strength_policy": "eligible_quadratic_or_certified_clearance_probe_v3_fallback_0.75",
                "record_role": "selected_result",
                "source_course_id": self.course_spec.course_id,
                "source_course_label": self.course_spec.label,
                "source_course_description": self.course_spec.description,
                "synthetic_course": self.course_spec.synthetic,
                "road_condition": road_condition,
                "lap_start_policy": "speed_only_periodic_fixed_initial_vehicle_state",
                "speed_seam_tolerance_mps": 0.005,
                "maximum_lap_passes_per_trial": 2,
                "selected_mode": selected_mode,
                "diagnostic_only": selected_mode in (
                    "no_comparable_path", "candidate_only_baseline_failed"
                ),
                "rank_status": comparison.rank_status,
                "selection_margin_s": comparison.selection_margin_s,
                "candidate_strategy": comparison.candidate_strategy,
                "selected_strategy": (
                    comparison.candidate_strategy
                    if selected_mode.startswith("candidate")
                    else "geometric_centerline" if selected_mode == "centerline"
                    else None
                ),
                "candidate_offset_strength": comparison.candidate_strength,
                "selected_offset_strength": (
                    comparison.candidate_strength
                    if selected_mode.startswith("candidate")
                    else 0.0 if selected_mode == "centerline" else None
                ),
                "candidate_trials": [
                    {
                        "strategy": trial.strategy,
                        "offset_strength": trial.strength,
                        "path_length_m": trial.path_length_m,
                        "lap_time_s": trial.lap_time_s,
                        "diagnostic_lap_time_s": trial.diagnostic_lap_time_s,
                        "sampled_path_audit": (
                            asdict(trial.path_audit)
                            if trial.path_audit is not None else None
                        ),
                        "error": trial.error,
                        "reduced_grip_cells": (
                            sum(value < road_grip_multiplier
                                for value in trial.cell_road_grip_multiplier)
                            if trial.cell_road_grip_multiplier is not None else None
                        ),
                    }
                    for trial in comparison.trials
                ],
                "grip_detour_search": {
                    "version": "bounded_c2_two_sides_three_amplitudes_v1",
                    "status": comparison.grip_detour_status,
                    "reason": comparison.grip_detour_reason,
                    "side": comparison.grip_detour_side,
                    "maximum_offset_m": comparison.grip_detour_max_offset_m,
                    "baseline_weighted_exposure_m": (
                        comparison.grip_detour_baseline_exposure_m
                    ),
                    "candidate_weighted_exposure_m": (
                        comparison.grip_detour_candidate_exposure_m
                    ),
                    "constructed_geometry_count": (
                        comparison.grip_detour_candidate_count
                    ),
                    "mapped_geometry_count": (
                        comparison.grip_detour_mapped_candidate_count
                    ),
                    "compute_time_s": comparison.grip_detour_compute_time_s,
                    "extra_lap_model_trials_cap": 1,
                } if road is not None else None,
                "comparison_is_valid": (
                    baseline_valid and comparison.candidate_time_s is not None
                ),
                "source_geometry_sha256": source_hash,
                "source_geometry_audit": asdict(self.course_geometry_audit),
                "processed_baseline_geometry_audit": asdict(
                    plan.baseline_track.geometry_audit()
                ),
                "selected_solver_geometry_audit": asdict(
                    selected_track.geometry_audit()
                ),
                "user_requested_centerline_step_m": step_m,
                "user_requested_maximum_cell_length_m": step_m,
                "planner_sample_spacing_m": planner.sample_spacing_m,
                "planner_actual_sample_count": len(plan.offset_m),
                "planner_actual_sample_spacing_m": (
                    self.track.length_m / len(plan.offset_m)
                ),
                "actual_maximum_cell_length_m": max(selected_track.cell_length_m),
                "planner_control_count": planner.control_count,
                "planner_smoothing_m": planner.smoothing_m,
                "planner_maximum_iterations": planner.maximum_iterations,
                "planner_length_penalty": planner.length_penalty,
                "corridor": {
                    "source": corridor.source,
                    "left_half_width_m": half_width_m,
                    "right_half_width_m": half_width_m,
                    "vehicle_width_m": vehicle_width_m,
                    "safety_margin_m": safety_margin_m,
                },
                "baseline_lap_time_s": comparison.baseline_time_s,
                "candidate_lap_time_s": comparison.candidate_time_s,
                "baseline_diagnostic_lap_time_s": (
                    comparison.baseline_diagnostic_time_s
                ),
                "candidate_diagnostic_lap_time_s": (
                    comparison.candidate_diagnostic_time_s
                ),
                "baseline_sampled_path_audit": (
                    asdict(comparison.baseline_path_audit)
                    if comparison.baseline_path_audit is not None else None
                ),
                "candidate_sampled_path_audit": (
                    asdict(comparison.candidate_path_audit)
                    if comparison.candidate_path_audit is not None else None
                ),
                "baseline_error": comparison.baseline_error,
                "candidate_error": comparison.candidate_error,
                "baseline_length_m": plan.baseline_track.length_m,
                "candidate_length_m": comparison.candidate_track.length_m,
                "max_abs_offset_m": plan.max_abs_offset_m,
                "selected_max_abs_offset_m": (
                    plan.max_abs_offset_m * comparison.candidate_strength
                    if selected_mode.startswith("candidate")
                    and comparison.candidate_strength is not None
                    else comparison.grip_detour_max_offset_m
                    if selected_mode.startswith("candidate")
                    and comparison.candidate_strategy == "grip_detour"
                    else 0.0 if selected_mode == "centerline" else None
                ),
                "max_constraint_violation_m": plan.max_constraint_violation_m,
                "corridor_fold_ratio_max": plan.corridor_fold_ratio_max,
                "source_closure_error_m": plan.source_closure_error_m,
                "source_vs_processed_length_m": plan.source_vs_processed_length_m,
                "source_vs_processed_length_fraction": plan.source_vs_processed_length_fraction,
                "processing_shift_max_m": plan.processing_shift_max_m,
                "planner_status": plan.status,
                "planner_message": plan.message,
                "planner_objective_evaluations": plan.objective_evaluations,
                "planner_compute_time_s": plan.compute_time_s,
                "lap_comparison_compute_time_s": comparison.compute_time_s,
            }
            if selected_run is comparison.baseline_run:
                counterpart_run = comparison.candidate_run
                counterpart_track = comparison.candidate_track
                counterpart_role = "candidate_trial"
                counterpart_strength = comparison.candidate_strength
                counterpart_strategy = comparison.candidate_strategy
            else:
                counterpart_run = comparison.baseline_run
                counterpart_track = plan.baseline_track
                counterpart_role = "geometric_centerline"
                counterpart_strength = 0.0
                counterpart_strategy = "geometric_centerline"
            # Keep every returned trial on its exact solver grid. Save the
            # selected run last so its content-addressed record can link to
            # the other records without a self-referential content hash.
            saved_trial_ids: dict[int, str] = {}

            def cell_grip_for_result(result: Any) -> tuple[float, ...] | None:
                if result is None:
                    return None
                if result is comparison.baseline_run:
                    schedule = comparison.baseline_cell_road_grip_multiplier
                else:
                    schedule = next(
                    (trial.cell_road_grip_multiplier for trial in comparison.trials
                     if trial.run is result),
                    None,
                )
                if road is not None and schedule is None:
                    raise ValueError(
                        "A patch-mode AI model run has no matching cell grip schedule"
                    )
                return schedule

            def save_other_path(
                result: Any, track: Any, *, role: str, strength: float | None,
                strategy: str | None,
                audit: Any, eligible_time_s: float | None,
                diagnostic_time_s: float | None, trial_error: str | None,
            ) -> str | None:
                if result is None or result is selected_run or track is None:
                    return None
                if not result.completed and result is not counterpart_run:
                    # An aborted extra probe may have no accepted-cell trace.
                    # Keep its failure in candidate_trials, not a replay file.
                    return None
                existing = saved_trial_ids.get(id(result))
                if existing is not None:
                    return existing
                record_role = (
                    "comparison_counterpart"
                    if result is counterpart_run else role
                )
                saved_id = self._save_run_record(
                    result=result, vehicle=vehicle, manifest=manifest,
                    solver_track=track, profile_id=profile_id,
                    profile_name=profile_name, setup=setup,
                    step_m=step_m,
                    torque_fraction=torque_fraction,
                    road_grip_multiplier=road_grip_multiplier,
                    cell_road_grip_multiplier=cell_grip_for_result(result),
                    track_id=ai_track_id,
                    path_planning={
                        "mode": "experimental_racing_line",
                        "algorithm": path_planning["algorithm"],
                        "fourth_strength_policy": path_planning["fourth_strength_policy"],
                        "record_role": record_role,
                        "source_course_id": self.course_spec.course_id,
                        "source_course_label": self.course_spec.label,
                        "source_course_description": self.course_spec.description,
                        "synthetic_course": self.course_spec.synthetic,
                        "road_condition": road_condition,
                        "comparison_role": role,
                        "strategy": strategy,
                        "offset_strength": strength,
                        "user_requested_maximum_cell_length_m": step_m,
                        "actual_maximum_cell_length_m": max(track.cell_length_m),
                        "lap_start_policy": path_planning["lap_start_policy"],
                        "speed_seam_tolerance_mps": path_planning["speed_seam_tolerance_mps"],
                        "maximum_lap_passes_per_trial": path_planning["maximum_lap_passes_per_trial"],
                        "rank_status": comparison.rank_status,
                        "comparison_rank_status": comparison.rank_status,
                        "eligible_lap_time_s": eligible_time_s,
                        "diagnostic_lap_time_s": diagnostic_time_s,
                        "trial_error": trial_error,
                        "comparable_with_baseline": (
                            eligible_time_s is not None
                            and comparison.baseline_time_s is not None
                        ),
                        "diagnostic_only": (
                            eligible_time_s is None
                            or comparison.baseline_time_s is None
                        ),
                        "selection_margin_s": comparison.selection_margin_s,
                        "sampled_path_audit": (
                            asdict(audit) if audit is not None else None
                        ),
                        "source_geometry_sha256": source_hash,
                        "source_geometry_audit": asdict(self.course_geometry_audit),
                        "solver_geometry_audit": asdict(
                            track.geometry_audit()
                        ),
                        "corridor": path_planning["corridor"],
                    },
                    starting_speed_mps=result.starting_speed_mps,
                )
                saved_trial_ids[id(result)] = saved_id
                return saved_id

            counterpart_trial = next(
                (trial for trial in comparison.trials
                 if trial.run is counterpart_run and counterpart_run is not None),
                None,
            )
            if counterpart_track is plan.baseline_track:
                counterpart_audit = comparison.baseline_path_audit
                counterpart_eligible_time = comparison.baseline_time_s
                counterpart_diagnostic_time = comparison.baseline_diagnostic_time_s
                counterpart_error = comparison.baseline_error
            else:
                counterpart_audit = comparison.candidate_path_audit
                counterpart_eligible_time = (
                    counterpart_trial.lap_time_s
                    if counterpart_trial is not None else comparison.candidate_time_s
                )
                counterpart_diagnostic_time = (
                    counterpart_trial.diagnostic_lap_time_s
                    if counterpart_trial is not None
                    else comparison.candidate_diagnostic_time_s
                )
                counterpart_error = (
                    counterpart_trial.error
                    if counterpart_trial is not None else comparison.candidate_error
                )
            counterpart_run_id = save_other_path(
                counterpart_run, counterpart_track, role=counterpart_role,
                strength=counterpart_strength,
                strategy=counterpart_strategy,
                audit=counterpart_audit,
                eligible_time_s=counterpart_eligible_time,
                diagnostic_time_s=counterpart_diagnostic_time,
                trial_error=counterpart_error,
            )
            for trial, trial_row in zip(
                comparison.trials, path_planning["candidate_trials"], strict=True,
            ):
                trial_run = getattr(trial, "run", None)
                trial_track = getattr(trial, "track", None)
                trial_id = save_other_path(
                    trial_run, trial_track, role="candidate_trial",
                    strength=trial.strength, strategy=trial.strategy,
                    audit=trial.path_audit,
                    eligible_time_s=trial.lap_time_s,
                    diagnostic_time_s=trial.diagnostic_lap_time_s,
                    trial_error=trial.error,
                )
                trial_row["run_id"] = trial_id
                if trial_run is selected_run:
                    trial_row["record_role"] = "selected_result"
                elif trial_run is counterpart_run and trial_run is not None:
                    trial_row["record_role"] = "comparison_counterpart"
                elif trial_id is not None:
                    trial_row["record_role"] = "candidate_trial"
                elif trial_run is not None:
                    trial_row["record_role"] = "unsaved_incomplete"
                else:
                    trial_row["record_role"] = "no_run"
                trial_row["model_run_completed"] = (
                    trial_run.completed if trial_run is not None else None
                )
            baseline_run_id = save_other_path(
                comparison.baseline_run, plan.baseline_track,
                role="geometric_centerline", strength=0.0,
                strategy="geometric_centerline",
                audit=comparison.baseline_path_audit,
                eligible_time_s=comparison.baseline_time_s,
                diagnostic_time_s=comparison.baseline_diagnostic_time_s,
                trial_error=comparison.baseline_error,
            )
            if comparison.baseline_run is selected_run:
                baseline_record_role = "selected_result"
            elif comparison.baseline_run is counterpart_run and counterpart_run is not None:
                baseline_record_role = "comparison_counterpart"
            elif comparison.baseline_run is None:
                baseline_record_role = "no_run"
            else:
                baseline_record_role = "geometric_centerline"
            path_planning["baseline_record"] = {
                "run_id": baseline_run_id,
                "record_role": baseline_record_role,
                "model_run_completed": (
                    comparison.baseline_run.completed
                    if comparison.baseline_run is not None else None
                ),
            }
            path_planning["trial_record_manifest_version"] = 1
            path_planning["comparison_counterpart_run_id"] = counterpart_run_id
            path_planning["comparison_counterpart_role"] = (
                counterpart_role if counterpart_run_id is not None else None
            )
            run_id = self._save_run_record(
                result=selected_run, vehicle=vehicle, manifest=manifest,
                solver_track=selected_track, profile_id=profile_id,
                profile_name=profile_name, setup=setup,
                step_m=step_m,
                torque_fraction=torque_fraction,
                road_grip_multiplier=road_grip_multiplier,
                cell_road_grip_multiplier=cell_grip_for_result(selected_run),
                track_id=ai_track_id,
                path_planning=path_planning,
                starting_speed_mps=selected_run.starting_speed_mps,
            )
            self._post_lap_result((
                "ai_single",
                (profile_name, selected_run, selected_track, selected_mode,
                 plan, comparison, assumptions, run_id, road_grip_multiplier,
                 road, grid_check_vehicle, torque_fraction),
                None,
            ))
        except Exception as error:
            self._post_lap_result(("ai_single", None, error))

    def _calculate_comparison(
        self,
        plans: tuple[tuple[str, str, VehicleSetup | None], ...],
        step_m: float,
        torque_fraction: float,
        road_grip_multiplier: float = 1.0,
    ) -> None:
        try:
            solver_track = solver_track_for_course(
                self.course_spec.course_id, self.track, step_m,
            )
            prepared = []
            for profile_id, name, setup in plans:
                vehicle, manifest = self._vehicle_for_profile(profile_id, setup)
                apply_uniform_road_grip(vehicle, road_grip_multiplier)
                constraints = prepare_one_lap_constraints(
                    vehicle, solver_track,
                    constraint_progress_callback=lambda snapshot, label=name:
                        self._queue_live_progress(
                            label, "Centerline comparison", None, snapshot,
                        ),
                )
                prepared.append((
                    profile_id, name, setup, vehicle, manifest, constraints,
                ))
            common_start_mps = min(
                constraints.braking_speed_ceiling_mps[0]
                for _, _, _, _, _, constraints in prepared
            )
            outcomes = []
            run_ids = []
            for profile_id, name, setup, vehicle, manifest, constraints in prepared:
                last_progress_post_s = float("-inf")

                def on_progress(snapshot: Any) -> None:
                    nonlocal last_progress_post_s
                    now = time.perf_counter()
                    if (
                        now - last_progress_post_s >= 0.1
                        or snapshot.cell_index + 1 == snapshot.cell_count
                    ):
                        self._queue_live_progress(
                            name, "Centerline comparison", solver_track, snapshot
                        )
                        last_progress_post_s = now

                result = run_one_lap(
                    vehicle, solver_track,
                    torque_request_fraction=torque_fraction,
                    constraints=constraints,
                    starting_speed_mps=common_start_mps,
                    progress_callback=on_progress,
                )
                run_id = self._save_run_record(
                    result=result, vehicle=vehicle, manifest=manifest,
                    solver_track=solver_track, profile_id=profile_id,
                    profile_name=name, setup=setup, step_m=step_m,
                    torque_fraction=torque_fraction,
                    road_grip_multiplier=road_grip_multiplier,
                    starting_speed_mps=common_start_mps,
                )
                if not result.completed:
                    raise ValueError(
                        f"{name} did not complete: {result.failure_reason}. "
                        f"Saved run {run_id[:12]}"
                    )
                summarize_lap(result, self.track.length_m)
                outcomes.append((name, result))
                run_ids.append(run_id)
            self._post_lap_result((
                "comparison", (
                    step_m, torque_fraction, tuple(outcomes), tuple(run_ids),
                    solver_track, road_grip_multiplier,
                ),
                None,
            ))
        except Exception as error:
            self._post_lap_result(("comparison", None, error))

    @staticmethod
    def _saved_lap_complete(kind: str, payload: Any) -> bool:
        """Check the worker's existing save evidence without reopening files."""
        def digest(value: Any) -> bool:
            return (
                isinstance(value, str) and len(value) == 64
                and all(c in "0123456789abcdef" for c in value)
            )

        if kind == "single":
            if len(payload) != 7 or not isinstance(payload[6], RunSaveReceipt):
                raise ValueError("The lap save receipt is missing.")
            receipt = payload[6]
            if (
                receipt.run_id != payload[3] or not digest(receipt.file_sha256)
                or receipt.byte_count <= 0
                or receipt.path.name != f"{receipt.run_id}.json"
            ):
                raise ValueError("The save receipt does not match the lap.")
            if not digest(receipt.run_id):
                raise ValueError("The lap has no valid saved run ID.")
            return payload[2].completed
        if kind == "ai_single":
            if not digest(payload[7]):
                raise ValueError("The selected path has no valid saved run ID.")
            return payload[1].completed and payload[3] in ("candidate", "centerline")
        if kind == "comparison":
            results = tuple(result for _, result in payload[2])
            ids = payload[3]
            if len(results) != 2 or len(ids) != 2:
                raise ValueError("Both comparison saves must finish.")
            if not all(digest(value) for value in ids):
                raise ValueError("A comparison record has no valid saved run ID.")
            if not all(result.completed for result in results):
                raise ValueError("One of the comparison laps did not complete.")
            return True
        raise ValueError("Unknown lap result.")

    def _poll_result(self) -> None:
        if self._closed or self._handling_result:
            return
        self._handling_result = True
        try:
            if self._root_close is None:
                self._retire_closed_labs()
                self._process_result()
            else:
                self._advance_root_close()
                if self._root_close is None:
                    # A draft prompt aborted shutdown after an earlier tick
                    # retired the worker. Present its saved result exactly once.
                    held, self._held_lap = self._held_lap, None
                    if held is not None:
                        job, event = held
                        job.closing = False
                        self._dispatch_result(job, event)
                    else:
                        self._schedule_after(100, self._poll_result)
            # Successful lap closure returns before the usual reschedule.
            # Keep the same single Tk chain while a lab still owns a result.
            if not self._closed and self._root_close in ("requesting", "waiting"):
                self._schedule_after(100, self._poll_result)
        finally:
            self._handling_result = False

    def _process_result(self) -> None:
        previous_step = self._displayed_step
        try:
            self._poll_live_progress()
        except Exception:
            if self._lap_job is None or not self._lap_job.abort_steps():
                raise
            self._clear_step_map()
            self._lap_job.preview_failed = True
        self._poll_pose_progress()
        job = self._lap_job
        if job is not None and (
            job.prompting or (job.worker is not None and job.worker.is_alive())
        ):
            # A rapid Next click just after a new frame should not wait a full
            # idle poll. Use one short follow-up on this same chain. Leaving a
            # cell on screen returns to the ordinary interval, with no advance.
            step = self._displayed_step
            fresh_hold = (
                step is not None and step is not previous_step and step is job.accepted
                and job.stepping and job.paused and not job.prompting
                and not job.closing and not job.stop_requested
            )
            # Even a posted save receipt does not mean Thread.run has returned.
            self._schedule_after(25 if fresh_hold else 100, self._poll_result)
            return
        try:
            event = self.result_queue.get_nowait()
        except queue.Empty:
            event = None

        if job is not None:
            if job.terminal is not None and event is not None and event is not job.terminal:
                # The shared queue can contain an older operation. Drain one
                # entry per tick without unlocking the current run's controls.
                self._schedule_after(100, self._poll_result)
                return
            # A started thread retains its ident after exit. Unstarted direct
            # calls can still use the legacy display path, never a pending close.
            started = job.worker is not None and job.worker.ident is not None
            if (started or job.closing or job.terminal is not None) and (
                event is None or event is not job.terminal or event[0] != job.kind
            ):
                event = (job.kind, None, RuntimeError(
                    "The worker exited without a matching lap result. Check saved runs."
                ))
            if event is not None:
                self._has_retired_lap = True
                self._lap_job = None

        if event is None:
            self._schedule_after(100, self._poll_result)
            return
        self._dispatch_result(job, event)

    def _dispatch_result(
        self, job: _LapJob | None, event: tuple[str, Any, BaseException | None],
    ) -> None:
        """Handle one queue result after the worker and ticket checks."""
        kind, payload, error = event
        if kind == "verify_comparison":
            try:
                if job is not None and job.kind == kind:
                    self._set_busy(False)
                    view = self._comparison_view
                    if view is not None and view.window.winfo_exists():
                        view.busy(False)
                        if error is None:
                            view.finish(payload, None)
                            self.status_text.set("Comparison verified. See Open comparison for results.")
                        else:
                            reason = str(error) if isinstance(error, ValueError) else (
                                "Replay could not finish. Retry or check the local installation."
                            )
                            view.finish(None, reason)
                            self.status_text.set("Comparison not verified. Check the selected runs.")
            finally:
                self._schedule_after(100, self._poll_result)
            return
        if kind == "verify_receipt":
            if job is not None and job.kind == kind:
                self._set_busy(False)
                self.status_text.set(
                    payload if error is None else
                    "Replay failed · choose a local receipt from Saved run details, "
                    "or retry if the worker could not start."
                )
            self._schedule_after(100, self._poll_result)
            return
        if job is None and self._has_retired_lap and kind in (
            "single", "ai_single", "comparison",
        ):
            # A later tuple may already have been queued behind the terminal.
            # Ignore only orphaned lap events, one per existing polling tick.
            self._schedule_after(100, self._poll_result)
            return

        if kind == "ai_grid_check":
            serial, comparison, report = payload
            if (
                serial != self._ai_grid_check_serial
                or self._path_comparison is None
                or self._path_comparison[1] is not comparison
            ):
                self._schedule_after(100, self._poll_result)
                return
            self._result_generation += 1
            self._set_busy(False)
            stale_inputs = (
                self._active_run_input_signature != self._run_input_signature()
            )
            self._active_run_input_signature = None
            if stale_inputs:
                self._set_calculation_progress("idle", "Inputs changed · run again")
                self._invalidate_stale_result(force=True)
            elif error is not None:
                self._set_calculation_progress("stopped", "Finer-grid check failed")
                self.ai_grid_check_text.set(f"Finer-grid check failed: {error}")
                self.status_text.set(
                    "Finer-grid retry failed; prior grid-sensitive finding remains; "
                    "original-grid path displayed"
                    if self.ai_grid_context_text.get() else
                    "Finer-grid check failed; displayed runs are unchanged"
                )
            else:
                self.ai_grid_check_text.set(self._ai_grid_check_summary(
                    report, world_road=self._displayed_ai_road is not None,
                ))
                grid_sensitive = (
                    report.status == "completed"
                    and (report.sign_stable is False
                         or report.selection_margin_stable is False)
                )
                if report.status == "completed":
                    self._set_ai_grid_sensitive(grid_sensitive)
                self._set_calculation_progress(
                    "complete" if report.status == "completed" else "stopped",
                    ("Finer-grid check finished" if report.status == "completed"
                     else "Finer-grid check could not compare both paths"),
                    fraction=1.0 if report.status == "completed" else 0.0,
                )
                self.status_text.set(
                    "Finer-grid fixed pair is grid-sensitive; ranking unresolved; "
                    "original-grid path remains displayed"
                    if grid_sensitive else
                    "Finer-grid fixed-pair threshold unchanged; other AI trials "
                    "not rerun; best-trial ordering untested"
                    if report.status == "completed" else
                    "Finer-grid retry unavailable; prior grid-sensitive finding "
                    "remains; original-grid path displayed"
                    if self.ai_grid_context_text.get() else
                    "Finer-grid sensitivity unavailable; displayed runs unchanged"
                )
            self._update_ai_grid_check_button()
            self._schedule_after(100, self._poll_result)
            return

        if kind in ("pose_record_saved", "pose_record_loaded"):
            if kind == "pose_record_loaded" and error is None:
                self._latest_pose_run = payload[1].run
            self._set_busy(False)
            if error is not None:
                action = "save" if kind == "pose_record_saved" else "load"
                self._set_calculation_progress(
                    "stopped", f"Synthetic pose trace · {action} failed",
                )
                self.pose_record_status.set(
                    f"Could not {action} synthetic trace: {error}"
                )
                self.status_text.set(f"Synthetic trace {action} failed: {error}")
            elif kind == "pose_record_saved":
                path, content_id, checked_controls = payload
                self._set_calculation_progress(
                    "complete", "Synthetic pose trace saved and checked",
                    fraction=1.0,
                )
                self.pose_record_status.set(
                    f"Saved {path.name} · ID {content_id[:12]} · numerical replay passed · "
                    f"{self._pose_controller_check_label(checked_controls)}"
                )
                self.status_text.set("Synthetic pose trace saved and checked")
            else:
                path, record = payload
                run = record.run
                road_warning = self._pose_road_domain_warning(run.status)
                scenario = next((
                    name for name in (POSE_SCENARIO_UNIFORM, POSE_SCENARIO_PATCH)
                    if run.environment == _pose_preview_environment(name)
                ), "Recorded custom synthetic road")
                if scenario in (POSE_SCENARIO_UNIFORM, POSE_SCENARIO_PATCH):
                    self.pose_scenario_var.set(scenario)
                self.pose_offset_var.set(f"{run.settings.initial_lateral_offset_m:g}")
                self._active_pose_scenario = scenario
                self._active_pose_offset_m = run.settings.initial_lateral_offset_m
                reference_geometry = getattr(
                    run.settings, "reference_geometry", "coherent_arcs",
                )
                self._active_pose_reference_label = (
                    "recorded sampled polyline"
                    if reference_geometry == "sampled_polyline" else
                    "synthetic centerline (coherent arcs)"
                )
                recorded_track = getattr(run, "track", None)
                self._active_pose_grid_label = (
                    f"recorded pose grid {recorded_track.cell_count:,} cells, "
                    f"max {max(recorded_track.cell_length_m):.3g} m"
                    if isinstance(recorded_track, SpatialTrack) else ""
                )
                self._set_calculation_progress(
                    "complete", "Synthetic pose trace loaded and checked",
                    fraction=1.0,
                )
                controller_report = getattr(record, "controller_report", None)
                self.pose_record_status.set(
                    f"Loaded {path.name} · ID {record.content_id[:12]} · "
                    "numerical replay passed · "
                    + self._pose_controller_check_label(
                        controller_report.checked_controls
                        if controller_report is not None else None
                    )
                    + (f" · {road_warning}" if road_warning else "")
                )
                self.pose_preview_status.set(
                    f"Recorded {self._active_pose_description()} · {run.status}: "
                    f"{self._pose_progress_text(run)} in "
                    f"{run.elapsed_pose_model_time_s:.2f} s pose-model time. "
                    "This is not an engineering lap time."
                    + (f" {road_warning}" if road_warning else "")
                )
                self.status_text.set(
                    "Synthetic pose trace loaded and checked"
                    + (f" · {road_warning}" if road_warning else "")
                )
                if len(run.states) > 1:
                    self._activate_pose_preview(run)
                else:
                    self._pause_driver_playback()
                    self.driver_playback = None
                    self._live_decision = None
                    self._driver_live_mode = False
                    self._pose_live_mode = False
                    self._driver_stream_active = False
                    self._driver_preview_track = None
                    self._driver_live_update_serial += 1
                    self._driver_playback_time_s = 0.0
                    self.driver_note_var.set(
                        self._pose_reference_note(reference_geometry, run.status)
                    )
                    self._set_driver_box_mode(pose=True)
                    self.driver_decision_title.set("Pose model · no driven controls")
                    self.driver_progress_var.set(0.0)
                    self.driver_progress.configure(state="disabled")
                    if self.driver_play_button is not None:
                        self.driver_play_button.configure(state="disabled")
                    for value in self.driver_values.values():
                        value.set("—")
                    for value in self.driver_decision_values.values():
                        value.set("—")
                    self.driver_run_label.set(
                        f"Synthetic pose model · {self._active_pose_description()} · "
                        f"{run.status} · no driven step"
                    )
                    self._switch_tab("Driver view")
                    self._draw_driver_view()
            self._schedule_after(100, self._poll_result)
            return

        if kind == "pose_preview":
            self._latest_pose_run = payload if error is None else None
            self._set_busy(False)
            self._pose_live_mode = False
            self._driver_stream_active = False
            description = self._active_pose_description()
            if error is not None:
                self._driver_live_mode = False
                self.driver_playback = None
                self.driver_run_label.set(
                    f"Synthetic pose preview · {description} · failed"
                )
                self._draw_driver_view()
                self._set_calculation_progress(
                    "stopped",
                    f"Synthetic pose preview · {description} · stopped",
                )
                self.pose_preview_status.set(
                    f"Pose preview · {description} · failed: {error}"
                )
                self.status_text.set(f"Pose preview · {description} · failed: {error}")
            else:
                run: PoseDriverRun = payload
                completed = run.completed
                road_warning = self._pose_road_domain_warning(run.status)
                slack_text = (
                    f"minimum assumed footprint slack "
                    f"{run.minimum_assumed_boundary_slack_m:.2f} m"
                    if getattr(run.samples[-1], "projection_valid", True) else
                    "assumed footprint slack unavailable after projection loss"
                )
                self._set_calculation_progress(
                    "complete" if completed else "stopped",
                    (f"Synthetic pose preview · {description} · finished"
                     if completed else
                     f"Synthetic pose preview · {description} · "
                     f"stopped: {run.status}"),
                    fraction=1.0 if completed else min(
                        max(run.samples[-1].progress_m / run.settings.target_progress_m,
                            0.0), 1.0,
                    ),
                )
                self.pose_preview_status.set(
                    f"{description} · {run.status}: "
                    f"{self._pose_progress_text(run)} in "
                    f"{run.elapsed_pose_model_time_s:.2f} s pose-model time; "
                    f"maximum center error {run.maximum_absolute_cross_track_error_m:.2f} m; "
                    f"{slack_text}. "
                    "This is not an engineering lap time."
                    + (f" {road_warning}" if road_warning else "")
                )
                self.status_text.set(
                    f"Synthetic pose preview · {description} · "
                    f"{run.status} · separate four-wheel model"
                    + (f" · {road_warning}" if road_warning else "")
                )
                if len(run.states) > 1:
                    self._activate_pose_preview(run)
                else:
                    self._driver_live_mode = False
                    self.driver_playback = None
                    self.driver_run_label.set(
                        f"Synthetic pose model · {description} · "
                        f"{run.status} · no driven step"
                    )
                    self.driver_note_var.set(self._pose_reference_note(
                        getattr(run.settings, "reference_geometry", "coherent_arcs"),
                        run.status,
                    ))
                    self._draw_driver_view()
            self._schedule_after(100, self._poll_result)
            return

        completed_input_signature = self._active_run_input_signature
        closing = job is not None and job.closing
        stale_inputs = (
            completed_input_signature != self._run_input_signature()
            if completed_input_signature is not None else closing
        )
        if closing and not stale_inputs and error is None:
            try:
                complete = self._saved_lap_complete(kind, payload)
            except (AttributeError, IndexError, KeyError, TypeError, ValueError) as exc:
                error = exc
            else:
                if complete:
                    self._advance_root_close()
                    if self._root_close is not None:
                        if self._root_close == "waiting" and job is not None:
                            self._held_lap = job, event
                        return
                    # Cancel during the same tick. A modal dialog may have
                    # changed the active lap inputs before returning.
                    closing = False
                    stale_inputs = completed_input_signature != self._run_input_signature()
                # Keep diagnostic and incomplete records available for inspection.
        self._result_generation += 1
        self._set_busy(False)
        self._active_run_input_signature = None
        if job is not None and job.stop_requested and isinstance(error, _LapStopped):
            self._invalidate_stale_result(force=True)
            self._driver_preview_track = None
            self._driver_live_update_serial += 1
            last = job.accepted
            where = (
                f"at cell {last.cell_index + 1}/{last.cell_count} ({last.elapsed_time_s:.3f} s)"
                if last is not None else "before the first cell"
            )
            self._set_calculation_progress("stopped", f"Lap stopped {where}")
            self.driver_run_label.set("Lap stopped · no playback")
            self.status_text.set(
                "Could not display the next cell. Lap stopped. Nothing saved."
                if job.preview_failed else
                "Lap stopped. Nothing saved. Run one lap to start again."
            )
            self._schedule_after(100, self._poll_result)
            return
        if stale_inputs:
            self._set_calculation_progress("idle", "Inputs changed · run again")
            self._invalidate_stale_result(force=True)
            if closing:
                detail = str(error) if error is not None else "The run inputs changed."
                self.status_text.set(f"LapSim stayed open. {detail}")
                messagebox.showerror("LapSim stayed open", detail, parent=self.root)
            else:
                self.status_text.set(
                    "Inputs changed during calculation · saved run is not displayed; run again"
                )
            self._schedule_after(100, self._poll_result)
            return
        if self._driver_live_mode:
            self._driver_stream_active = False
            self._driver_preview_track = None
            self._driver_live_update_serial += 1
            if self.driver_playback is None:
                self.driver_run_label.set("No accepted model step · calculation ended")
            else:
                self.driver_run_label.set(
                    f"Last accepted step · {self.driver_run_label.get()}"
                )
            self._draw_driver_view()
        elapsed_s = time.perf_counter() - self.run_started_at
        if error is not None or (
            kind == "single" and not payload[2].completed
        ) or (
            kind == "ai_single" and not payload[1].completed
        ) or (
            kind == "comparison"
            and any(not result.completed for _, result in payload[2])
        ):
            self._set_calculation_progress("stopped", "Calculation stopped · see status")
        else:
            self._set_calculation_progress(
                "complete", "Calculation finished", fraction=1.0,
            )
        if error is not None:
            self._set_driver_replay_options({}, selected="—")
            self._set_displayed_run_records(())
            self.status_text.set(f"Calculation failed: {error}")
            messagebox.showerror("Lap calculation failed", str(error), parent=self.root)
        elif kind == "single":
            profile_name, step_m, result, run_id, solver_track, *grip_setting = payload
            receipt = grip_setting[1] if len(grip_setting) == 2 else None
            self._set_displayed_run_records((("Lap result", run_id),), receipt=receipt)
            road_grip_multiplier = grip_setting[0] if grip_setting else 1.0
            self._set_driver_replay_options({}, selected="—")
            if result.completed:
                self._displayed_road_grip_multiplier = road_grip_multiplier
                self._comparison_results = None
                self._last_result = result
                self._selected_path_track = None
                self._show_result(result)
                self._activate_driver_playback(
                    profile_name, result, path_track=solver_track,
                )
                self.status_text.set(
                    f"{profile_name} completed in {elapsed_s:.1f} s wall time · "
                    f"requested Cell size (max) {step_m:g} m · assumed grip "
                    f"{road_grip_multiplier * 100:g}% · saved run {run_id[:12]}"
                )
            else:
                self.status_text.set(
                    f"Lap did not complete: {result.failure_reason} · "
                    f"saved run {run_id[:12]}"
                )
                messagebox.showerror(
                    "Lap did not complete", str(result.failure_reason), parent=self.root
                )
        elif kind == "ai_single":
            (profile_name, result, selected_track, selected_mode,
             plan, comparison, assumptions, run_id, *grip_setting) = payload
            candidate_strategy = getattr(comparison, "candidate_strategy", None)
            self._set_displayed_run_records((("AI result", run_id),))
            road_grip_multiplier = grip_setting[0] if grip_setting else 1.0
            self._displayed_road_grip_multiplier = road_grip_multiplier
            self._displayed_ai_road = grip_setting[1] if len(grip_setting) > 1 else None
            self._path_comparison = (plan, comparison, assumptions)
            self._ai_grid_check_inputs = (
                (grip_setting[2], grip_setting[3])
                if len(grip_setting) >= 4 else None
            )
            self._ai_grid_source_signature = completed_input_signature
            self.ai_grid_check_text.set(
                ("Optional finer-grid check is available; the assumed world "
                 "patch will be remapped on each fixed path."
                 if self._displayed_ai_road is not None else
                 "Optional finer-grid check is available for eligible paths.")
                if self._ai_grid_check_eligible() else
                "Finer-grid check requires two eligible completed paths."
            )
            self._update_ai_grid_check_button()
            if self.ai_compare_button is not None:
                self.ai_compare_button.configure(
                    state=("normal" if comparison.baseline_time_s is not None
                           and comparison.candidate_time_s is not None else "disabled")
                )
            if self.ai_output_box is not None and not self.ai_output_box.winfo_manager():
                self.ai_output_box.pack(fill="x", pady=(0, 8))
            baseline_time = comparison.baseline_time_s
            candidate_time = comparison.candidate_time_s
            baseline_diagnostic_time = comparison.baseline_diagnostic_time_s
            candidate_diagnostic_time = comparison.candidate_diagnostic_time_s

            def time_box(valid_time: float | None, diagnostic_time: float | None) -> str:
                if valid_time is not None:
                    return f"{valid_time:.3f}"
                if diagnostic_time is not None:
                    return f"{diagnostic_time:.3f}*"
                return "—"

            values = {
                "baseline": time_box(baseline_time, baseline_diagnostic_time),
                "candidate": time_box(
                    candidate_time if baseline_time is not None else None,
                    candidate_diagnostic_time if baseline_time is not None
                    else candidate_time or candidate_diagnostic_time,
                ),
                "difference": (
                    f"{candidate_time - baseline_time:+.3f}"
                    if baseline_time is not None and candidate_time is not None else "—"
                ),
                "length": f"{selected_track.length_m:.1f}",
            }
            for key, value in values.items():
                self.ai_output_values[key].configure(text=value)
            half_width_m, vehicle_width_m, margin_m = assumptions
            if (
                selected_mode == "no_comparable_path"
                and comparison.rank_status == "invalid_candidate_path"
            ):
                selection = (
                    "No eligible path is selected: the modeled AI path fails "
                    "the modeled-path clearance or closure check, and the geometric "
                    "centerline did not produce an eligible timed lap. Starred "
                    "times are diagnostic only."
                )
            elif comparison.rank_status == "invalid_processed_baseline":
                selection = (
                    "AI paths cannot be ranked: the modeled geometric centerline "
                    "fails the modeled-path clearance or closure check. "
                    "Starred times are diagnostic only."
                )
            elif comparison.rank_status == "invalid_candidate_path":
                selection = (
                    "The modeled AI path fails the modeled-path clearance or "
                    "closure check; geometric centerline selected. "
                    "A starred candidate time is diagnostic only."
                )
            elif comparison.rank_status == "path_audit_unavailable":
                selection = (
                    "AI paths cannot be ranked because the modeled-path audit "
                    "could not run. Starred times are diagnostic only."
                )
            elif selected_mode == "no_comparable_path":
                selection = "Neither geometric path produced a valid timed lap. A diagnostic run was saved."
            elif selected_mode == "candidate":
                selection = (
                    "Faster grip-aware detour selected after full-model timing."
                    if candidate_strategy == "grip_detour"
                    else f"Faster AI path selected at {comparison.candidate_strength:g}× "
                         "of the proposed offset."
                )
            elif selected_mode == "candidate_only_baseline_failed":
                selection = (
                    "Grip-aware detour completed; geometric centerline failed, "
                    "so no time gain is established."
                    if candidate_strategy == "grip_detour"
                    else f"AI path at {comparison.candidate_strength:g}× offset completed; "
                         "geometric centerline failed, so no time gain is established."
                )
            elif comparison.rank_status == "unresolved_close_gain":
                selection = (
                    "Best tested AI path was numerically faster, but its gain is "
                    f"at most the {comparison.selection_margin_s:.2f} s provisional "
                    "selection margin. Geometric centerline selected; a finer-grid "
                    "study is needed before ranking these paths."
                )
            elif candidate_time is not None:
                selection = "Best tested AI path was slower; geometric centerline selected."
            else:
                selection = "No valid faster AI candidate; geometric centerline selected."
            if (
                baseline_time is not None and candidate_time is not None
                and comparison.rank_status == "candidate_not_faster"
                and abs(candidate_time - baseline_time) <= comparison.selection_margin_s
            ):
                selection += (
                    " This small difference does not establish a reliable "
                    "time ranking; a finer-grid study is needed."
                )
            audit_notes = []
            for label, audit in (
                ("centerline", comparison.baseline_path_audit),
                ("AI path", comparison.candidate_path_audit),
            ):
                if audit is not None and not audit.valid:
                    audit_notes.append(
                        f"{label}: sampled excess "
                        f"{audit.maximum_corridor_excess_m:.3f} m, "
                        f"seam gap {audit.seam_position_error_m:.3f} m"
                    )
            audit_text = (
                " Modeled-path audit: " + "; ".join(audit_notes) + "."
                if audit_notes else ""
            )
            comparison_note = (
                "Compare only eligible x/y-derived times."
                if baseline_time is not None and candidate_time is not None
                else "Diagnostic numbers do not establish a path ranking."
            )
            source_curvature_note = (
                " The default lap uses different source curvature."
                if not self.course_spec.synthetic else ""
            )
            surface_error_note = ""
            if self._displayed_ai_road is not None:
                surface_errors = tuple(dict.fromkeys(
                    message for message in (
                        comparison.baseline_error if baseline_time is None else None,
                        comparison.candidate_error if candidate_time is None else None,
                    ) if message is not None
                ))
                if surface_errors:
                    surface_error_note = " Trial error: " + "; ".join(surface_errors) + "."
                if getattr(comparison, "grip_detour_status", None) is not None:
                    surface_error_note += (
                        f" Grip detour: {comparison.grip_detour_status}."
                    )
            self.ai_result_text.set(
                (f"SYNTHETIC COURSE: {self.course_spec.label}. "
                 if self.course_spec.synthetic else "")
                + f"{selection} Assumed ±{half_width_m:g} m corridor, "
                f"{vehicle_width_m:g} m car, {margin_m:g} m margin. "
                f"{_ai_road_label(self._displayed_ai_road, road_grip_multiplier)} "
                f"Proposed max offset {plan.max_abs_offset_m:.2f} m; "
                f"{len(comparison.trials)} candidate trial(s). "
                f"source map length differs by {plan.source_vs_processed_length_fraction:+.1%}."
                f"{audit_text}{surface_error_note} {comparison_note}{source_curvature_note} "
                "A trial receives a comparison time only when "
                "its rolling-start speed closes within 0.005 m/s and its "
                "modeled path passes its continuous scalar-clearance and closure "
                "checks. This is not a swept-body collision proof. "
                "This uses a fixed initial car and pack state; other states "
                "need not be periodic."
            )
            if result.completed:
                eligible_selection = selected_mode not in (
                    "no_comparable_path", "candidate_only_baseline_failed"
                )
                runs = []
                if comparison.baseline_time_s is not None and comparison.baseline_run is not None:
                    runs.append(("Geometric centerline", comparison.baseline_run))
                if comparison.candidate_time_s is not None and comparison.candidate_run is not None:
                    runs.append(("Best tested AI path", comparison.candidate_run))
                self._comparison_results = (
                    tuple(runs) if eligible_selection and len(runs) == 2 else None
                )
                self._selected_path_track = selected_track if eligible_selection else None
                self._last_result = result if eligible_selection else None
                if eligible_selection:
                    self._show_result(result, track_length_m=selected_track.length_m)
                else:
                    self._draw_plots(preserve_course_view=True)
                self._activate_driver_playback(
                    profile_name, result,
                    driving_mode=(
                        "Diagnostic reference · path not cleared"
                        if not eligible_selection else
                        "AI path" if selected_mode.startswith("candidate")
                        else "Geometric centerline"
                    ),
                    path_track=selected_track,
                )
                replay_options: dict[str, tuple[str, Any, str, Any]] = {}
                baseline_replay_label = (
                    "Geometric centerline" if comparison.baseline_time_s is not None
                    else "Geometric centerline · diagnostic"
                )
                candidate_replay_label = "Best tested AI path"
                candidate_replay_label += (
                    " · grip-aware detour"
                    if candidate_strategy == "grip_detour"
                    else f" · {comparison.candidate_strength:g}x offset"
                    if comparison.candidate_strength is not None else ""
                )
                if (
                    comparison.baseline_time_s is None
                    or comparison.candidate_time_s is None
                ):
                    candidate_replay_label += " · diagnostic"
                if comparison.baseline_run is not None and comparison.baseline_run.completed:
                    replay_options[baseline_replay_label] = (
                        profile_name, comparison.baseline_run,
                        baseline_replay_label, plan.baseline_track,
                    )
                if comparison.candidate_run is not None and comparison.candidate_run.completed:
                    replay_options[candidate_replay_label] = (
                        profile_name, comparison.candidate_run,
                        candidate_replay_label, comparison.candidate_track,
                    )
                for trial in comparison.trials:
                    trial_run = getattr(trial, "run", None)
                    trial_track = getattr(trial, "track", None)
                    if (
                        trial_run is None or not trial_run.completed
                        or trial_track is None
                        or trial_run is comparison.candidate_run
                    ):
                        continue
                    trial_label = _ai_trial_label(
                        getattr(trial, "strategy", None),
                        getattr(trial, "strength", None), ascii_x=True,
                    )
                    if comparison.baseline_time_s is None or trial.lap_time_s is None:
                        trial_label += " · diagnostic"
                    replay_options[trial_label] = (
                        profile_name, trial_run, trial_label, trial_track,
                    )
                self._set_driver_replay_options(
                    replay_options,
                    selected=(
                        candidate_replay_label
                        if result is comparison.candidate_run
                        else baseline_replay_label
                    ),
                )
                self.status_text.set(
                    f"Experimental path calculation: {selection} "
                    f"{elapsed_s:.1f} s · saved run {run_id[:12]}"
                )
            else:
                self._set_driver_replay_options({}, selected="—")
                detail = (
                    comparison.baseline_error or comparison.candidate_error
                    or result.failure_reason or "No valid timed lap"
                )
                self.status_text.set(
                    f"Experimental path had no valid timed lap: {detail} · saved run {run_id[:12]}"
                )
                messagebox.showerror("No valid timed lap", str(detail), parent=self.root)
        else:
            step_m, torque_fraction, outcomes, run_ids, solver_track, *grip_setting = payload
            self._set_displayed_run_records((
                ("Car A", run_ids[0]), ("Car B", run_ids[1]),
            ))
            road_grip_multiplier = grip_setting[0] if grip_setting else 1.0
            self._displayed_road_grip_multiplier = road_grip_multiplier
            self._comparison_results = outcomes
            self._last_result = outcomes[0][1]
            self._selected_path_track = None
            self._show_result(outcomes[0][1])
            self._set_driver_run(
                outcomes[0][0], outcomes[0][1], path_track=solver_track,
            )
            replay_options = {
                f"{letter} · {name}": (name, result, "Centerline", solver_track)
                for letter, (name, result) in zip("AB", outcomes, strict=True)
            }
            self._set_driver_replay_options(
                replay_options, selected=next(iter(replay_options)),
            )
            self._show_comparison(
                outcomes, step_m, torque_fraction, run_ids,
                road_grip_multiplier=road_grip_multiplier,
            )
            self.status_text.set(
                f"Comparison completed in {elapsed_s:.1f} s · "
                f"assumed grip {road_grip_multiplier * 100:g}% · "
                f"saved A {run_ids[0][:10]}, B {run_ids[1][:10]}"
            )
        self._update_pose_ai_preview_availability()
        self._schedule_after(100, self._poll_result)

    def _show_result(self, result: Any, *, track_length_m: float | None = None) -> None:
        summary = summarize_lap(
            result, self.track.length_m if track_length_m is None else track_length_m
        )
        values = {
            "lap_time": f"{summary.lap_time_s:.2f}",
            "peak_speed": f"{summary.peak_speed_kph:.1f}",
            "average_speed": f"{summary.average_speed_kph:.1f}",
            "distance": f"{summary.distance_m:.0f}",
            "energy": f"{summary.pack_energy_kwh:.5f}",
            "lateral_g": f"{summary.peak_lateral_g:.2f}",
            "entry_speed": (
                f"{result.starting_speed_mps * 3.6:.1f}"
                if result.starting_speed_mps is not None else "—"
            ),
            "exit_speed": (
                f"{result.ending_speed_mps * 3.6:.1f}"
                if result.ending_speed_mps is not None else "—"
            ),
        }
        for key, value in values.items():
            self.output_values[key].configure(text=value)
        self._draw_plots(preserve_course_view=True)

    def _ai_grid_check_eligible(self) -> bool:
        if (
            not self._ai_mode_selected()
            or self._path_comparison is None
            or self._ai_grid_check_inputs is None
            or self._pending_input_invalidation
            or self._ai_grid_source_signature is None
            or self._ai_grid_source_signature != self._run_input_signature()
        ):
            return False
        plan, comparison, _assumptions = self._path_comparison
        return bool(
            isinstance(plan.baseline_track, SpatialTrack)
            and isinstance(comparison.candidate_track, SpatialTrack)
            and comparison.baseline_time_s is not None
            and comparison.candidate_time_s is not None
            and comparison.baseline_run is not None
            and comparison.baseline_run.completed
            and comparison.candidate_run is not None
            and comparison.candidate_run.completed
            and comparison.baseline_path_audit is not None
            and comparison.baseline_path_audit.valid
            and comparison.candidate_path_audit is not None
            and comparison.candidate_path_audit.valid
        )

    def _update_ai_grid_check_button(self) -> None:
        if self.ai_grid_check_button is not None:
            self.ai_grid_check_button.configure(
                state=("normal" if not self.run_in_progress
                       and self._ai_grid_check_eligible() else "disabled"),
            )

    def _reference_driver_note(self) -> str:
        context = (
            self.ai_grid_context_text.get()
            if self._path_comparison is not None else ""
        )
        return f"{REFERENCE_DRIVER_NOTE} {context}" if context else REFERENCE_DRIVER_NOTE

    def _update_driver_replay_heading(self) -> None:
        self.driver_replay_heading.set(
            "Replay original grid · rank unresolved"
            if self.ai_grid_context_text.get() and self._driver_replay_runs
            else "Replay lap"
        )

    def _window_ai_grid_context(self, window: tk.Toplevel) -> tk.StringVar:
        context = tk.StringVar(master=window, value=self.ai_grid_context_text.get())
        # Keep the variable alive after a new result detaches this window.
        window._ai_grid_warning_var = context
        self._ai_grid_window_contexts.append(context)
        return context

    def _set_ai_grid_sensitive(self, sensitive: bool) -> None:
        """Qualify current UI views without changing runs, replay targets, or JSON."""

        current_result = self.ai_result_text.get()
        if sensitive and not current_result.startswith(AI_GRID_SENSITIVE_PREFIX):
            self.ai_result_text.set(AI_GRID_SENSITIVE_PREFIX + current_result)
        elif not sensitive and current_result.startswith(AI_GRID_SENSITIVE_PREFIX):
            self.ai_result_text.set(current_result[len(AI_GRID_SENSITIVE_PREFIX):])
        context = AI_GRID_SENSITIVE_CONTEXT if sensitive else ""
        self.ai_grid_context_text.set(context)
        for window_context in self._ai_grid_window_contexts:
            window_context.set(context)
        self._update_driver_replay_heading()
        self._update_pose_ai_preview_availability()
        # A completed synthetic pose trace remains the same recorded trace,
        # but its original-grid AI reference must not read as a settled rank.
        pose_prefix = "GRID-SENSITIVE · original-grid AI rank unresolved. "
        selected_pose_visible = (
            isinstance(self.driver_playback, PoseDriverPlayback)
            and self._active_pose_reference_label.startswith(
                "eligible selected AI path"
            )
        )
        for view_text in (self.driver_run_label, self.pose_preview_status):
            current = view_text.get()
            bare = (
                current[len(pose_prefix):]
                if current.startswith(pose_prefix) else current
            )
            updated = (
                pose_prefix + bare if sensitive and selected_pose_visible else bare
            )
            if updated != current:
                view_text.set(updated)
        if (
            not self._pose_live_mode
            and not isinstance(
                self.driver_playback, (PoseDriverPlayback, PoseDriverLivePlayback),
            )
        ):
            self.driver_note_var.set(self._reference_driver_note())

    def _clear_ai_grid_check(self) -> None:
        self._ai_grid_check_serial += 1
        self._ai_grid_check_inputs = None
        self._ai_grid_source_signature = None
        self.ai_grid_check_text.set("")
        # Old comparison windows keep the warning beside their frozen numbers.
        self._ai_grid_window_contexts.clear()
        self._set_ai_grid_sensitive(False)
        self._update_ai_grid_check_button()

    def _start_ai_grid_check(self) -> None:
        """Optionally test fixed eligible paths at a finer numerical grid."""

        if (
            self._launch_or_close_blocked() or self.run_in_progress
            or not self._ai_grid_check_eligible()
        ):
            return
        assert self._path_comparison is not None
        assert self._ai_grid_check_inputs is not None
        assert self._ai_grid_source_signature is not None
        plan, comparison, _assumptions = self._path_comparison
        vehicle, torque_fraction = self._ai_grid_check_inputs
        self._ai_grid_check_serial += 1
        serial = self._ai_grid_check_serial
        self._active_run_input_signature = self._ai_grid_source_signature
        self._set_busy(True)
        self._set_calculation_progress(
            "indeterminate",
            "Finer-grid check · two fixed paths · pass progress unavailable",
        )
        road = deepcopy(self._displayed_ai_road)
        self.ai_grid_check_text.set(
            "Checking two fixed paths with the world patch remapped on each finer path…"
            if road is not None else
            "Checking numerical sensitivity on the same fixed paths…"
        )
        self.status_text.set("Checking eligible AI path times on a finer grid…")
        threading.Thread(
            target=self._calculate_ai_grid_check,
            args=(
                serial, comparison, deepcopy(vehicle), plan.baseline_track,
                comparison.candidate_track, comparison.baseline_time_s,
                comparison.candidate_time_s, torque_fraction,
                comparison.selection_margin_s, road,
            ),
            daemon=True,
        ).start()

    def _calculate_ai_grid_check(
        self, serial: int, comparison: Any, vehicle: Any,
        baseline_track: SpatialTrack, candidate_track: SpatialTrack,
        baseline_time_s: float, candidate_time_s: float,
        torque_fraction: float, selection_margin_s: float,
        road: PlanarRoad | None,
    ) -> None:
        try:
            from lapsim.optimization.grid_stability import diagnose_paired_grid_stability

            report = diagnose_paired_grid_stability(
                vehicle, baseline_track, candidate_track,
                original_baseline_time_s=baseline_time_s,
                original_candidate_time_s=candidate_time_s,
                torque_request_fraction=torque_fraction,
                speed_periodic=True,
                selection_margin_s=selection_margin_s,
                road=road,
            )
            self.result_queue.put(("ai_grid_check", (serial, comparison, report), None))
        except Exception as error:
            self.result_queue.put(("ai_grid_check", (serial, comparison, None), error))

    @staticmethod
    def _ai_grid_check_summary(
        report: Any, *, world_road: bool = False,
    ) -> str:
        if report.status != "completed":
            return (
                f"Finer-grid check {report.status.replace('_', ' ')}: "
                f"{report.failure_reason or 'no refined comparison available'}. "
                "Displayed path is unchanged."
            )
        sign = "yes" if report.sign_stable else "no"
        margin = "yes" if report.selection_margin_stable else "no"
        road_note = (
            "World-fixed patch remapped on each refined path. "
            if world_road else "Uniform road held fixed. "
        )
        return (
            "Fixed-path grid sensitivity: candidate − centerline "
            f"{report.original_candidate_minus_baseline_s:+.3f} s original, "
            f"{report.refined_candidate_minus_baseline_s:+.3f} s at "
            f"max {report.maximum_refined_cell_length_m:.3g} m "
            f"({report.refined_baseline_cells:,}/{report.refined_candidate_cells:,} cells). "
            f"Sign stable: {sign}; fixed candidate − centerline "
            f"{report.selection_margin_s:.2f} s threshold crossing unchanged: "
            f"{margin}. {road_note}Other AI trials were not rerun; "
            "best-trial ordering untested. Displayed path is unchanged. One refinement "
            "does not certify convergence, corridor clearance, or real-car time."
        )

    def _show_path_comparison(self) -> None:
        if self._path_comparison is None:
            return
        plan, comparison, assumptions = self._path_comparison
        if (
            comparison.baseline_time_s is None
            or comparison.candidate_time_s is None
            or comparison.baseline_run is None
            or not comparison.baseline_run.completed
            or comparison.candidate_run is None or not comparison.candidate_run.completed
        ):
            return
        baseline = summarize_lap(
            comparison.baseline_run, plan.baseline_track.length_m
        )
        candidate = summarize_lap(
            comparison.candidate_run, comparison.candidate_track.length_m
        )
        course_label = self.course_spec.label
        synthetic_course = self.course_spec.synthetic
        window = tk.Toplevel(self.root)
        window.title("LapSim path comparison")
        window.geometry("800x575")
        body = tk.Frame(window, padx=12, pady=12)
        body.pack(fill="both", expand=True)
        tk.Label(body, text="Experimental path comparison", font=FONT_TITLE).grid(
            row=0, column=0, columnspan=4, sticky="w", pady=(0, 5)
        )
        tk.Label(
            body, textvariable=self._window_ai_grid_context(window), font=FONT_BOLD,
            anchor="w", justify="left", wraplength=755,
        ).grid(row=1, column=0, columnspan=4, sticky="ew", pady=(0, 5))
        tk.Label(
            body,
            text=(f"Course: {course_label}. One car, one geometric source, "
                  f"assumed ±{assumptions[0]:g} m "
                  f"corridor. {_ai_road_label(self._displayed_ai_road, self._displayed_road_grip_multiplier or 1.0)} "
                  + (
                      "Best tested AI path is a grip-aware detour. "
                      if getattr(comparison, "candidate_strategy", None) == "grip_detour"
                      else f"Best tested AI path uses {comparison.candidate_strength:g}× proposed offset. "
                  )
                  + "Candidate − centerline; negative lap-time Δ is faster."),
            anchor="w", justify="left", wraplength=755,
        ).grid(row=2, column=0, columnspan=4, sticky="ew", pady=(0, 10))
        for column, heading in enumerate((
            "Measure", "Geometric centerline", "Best tested AI path", "Δ candidate − centerline",
        )):
            tk.Label(
                body, text=heading, font=FONT_BOLD, anchor="w", wraplength=180,
            ).grid(row=3, column=column, sticky="ew", padx=3, pady=3)
        rows = (
            ("Lap time (s)", "lap_time_s", 3),
            ("Path length (m)", "distance_m", 1),
            ("Peak speed (km/h)", "peak_speed_kph", 1),
            ("Average speed (km/h)", "average_speed_kph", 1),
            ("Equivalent energy (kWh)", "pack_energy_kwh", 3),
            ("Peak lateral (g)", "peak_lateral_g", 2),
        )
        for row, (label, field, places) in enumerate(rows, start=4):
            base_value = getattr(baseline, field)
            candidate_value = getattr(candidate, field)
            cells = (
                label, f"{base_value:.{places}f}",
                f"{candidate_value:.{places}f}",
                f"{candidate_value - base_value:+.{places}f}",
            )
            for column, value in enumerate(cells):
                tk.Label(
                    body, text=value, anchor="w" if column == 0 else "e",
                    relief="solid", bd=1, padx=6, pady=5,
                    font=FONT if column == 0 else ("Consolas", 10),
                ).grid(row=row, column=column, sticky="ew", padx=3, pady=2)
        for row, label, baseline_speed, candidate_speed in (
            (10, "Rolling start speed (km/h)",
             comparison.baseline_run.starting_speed_mps,
             comparison.candidate_run.starting_speed_mps),
            (11, "Finish speed (km/h)",
             comparison.baseline_run.ending_speed_mps,
             comparison.candidate_run.ending_speed_mps),
            (12, "Seam speed Δ (km/h)",
             comparison.baseline_run.seam_speed_delta_mps,
             comparison.candidate_run.seam_speed_delta_mps),
        ):
            speed_format = "+.1f" if row == 12 else ".1f"
            speed_cells = (
                label,
                f"{baseline_speed * 3.6:{speed_format}}"
                if baseline_speed is not None else "—",
                f"{candidate_speed * 3.6:{speed_format}}"
                if candidate_speed is not None else "—",
                f"{(candidate_speed - baseline_speed) * 3.6:+.1f}"
                if baseline_speed is not None and candidate_speed is not None else "—",
            )
            for column, value in enumerate(speed_cells):
                tk.Label(
                    body, text=value, anchor="w" if column == 0 else "e",
                    relief="solid", bd=1, padx=6, pady=5,
                    font=FONT if column == 0 else ("Consolas", 10),
                ).grid(row=row, column=column, sticky="ew", padx=3, pady=2)
        for column in range(4):
            body.grid_columnconfigure(column, weight=1)
        tk.Label(
            body,
            text=(
                "Widths and vehicle envelope are assumptions. This synthetic "
                "course demonstrates the model and optimizer; it is not a "
                "surveyed Formula SAE course or a validated Terps prediction. "
                if synthetic_course else
                "Widths and vehicle envelope are assumptions. The source x/y "
                "map and recorded curvature disagree; these are model "
                "scenarios, not validated Terps lap predictions. "
            ) + (
                "Rolling start speed is solved separately for each path by "
                "speed-seam shooting; starts may differ. The effective "
                "vehicle configuration, initial pack state, and torque "
                "request are the same for both paths. Seam speed Δ is finish "
                "minus start; the timed AI trials close it within 0.005 m/s."
            ),
            anchor="w", justify="left", wraplength=755,
        ).grid(row=13, column=0, columnspan=4, sticky="ew", pady=(10, 0))
        self._apply_theme()

    def _show_comparison(
        self, outcomes: tuple[tuple[str, Any], ...], step_m: float,
        torque_fraction: float, run_ids: tuple[str, ...],
        road_grip_multiplier: float = 1.0,
    ) -> None:
        first_name, first_result = outcomes[0]
        second_name, second_result = outcomes[1]
        first = summarize_lap(first_result, self.track.length_m)
        second = summarize_lap(second_result, self.track.length_m)
        window = tk.Toplevel(self.root)
        window.title("LapSim car comparison")
        window.geometry("760x585")
        box = tk.Frame(window, padx=12, pady=12)
        box.pack(fill="both", expand=True)
        tk.Label(box, text="Same course, run settings and rolling start", font=FONT_TITLE).grid(
            row=0, column=0, columnspan=4, sticky="w", pady=(0, 5)
        )
        tk.Label(
            box,
            text=f"Course: {self.course_spec.label} · Cell size (max): {step_m:g} m · driver request: "
                 f"{torque_fraction * 100:g}% · assumed uniform road grip: "
                 f"{road_grip_multiplier * 100:g}% · "
                 "Δ = B − A; positive lap-time Δ is slower",
            anchor="w", justify="left", wraplength=720,
        ).grid(row=1, column=0, columnspan=4, sticky="ew", pady=(0, 12))
        headings = (
            "Measure",
            f"A · {first_name.removeprefix('Built-in: ').removeprefix('Saved: ')}",
            f"B · {second_name.removeprefix('Built-in: ').removeprefix('Saved: ')}",
            "Δ B − A",
        )
        for column, heading in enumerate(headings):
            tk.Label(
                box, text=heading, font=FONT_BOLD, anchor="w",
                justify="left", wraplength=180,
            ).grid(
                row=2, column=column, sticky="ew", padx=4, pady=4
            )
        rows = (
            ("Lap time (s)", "lap_time_s", 2),
            ("Peak speed (km/h)", "peak_speed_kph", 1),
            ("Average speed (km/h)", "average_speed_kph", 1),
            ("Distance (m)", "distance_m", 0),
            ("Net energy* (kWh)", "pack_energy_kwh", 5),
            ("Peak lateral (g)", "peak_lateral_g", 2),
        )
        for row_number, (label, field, places) in enumerate(rows, start=3):
            a_value = getattr(first, field)
            b_value = getattr(second, field)
            for column, value in enumerate((label, f"{a_value:.{places}f}", f"{b_value:.{places}f}", f"{b_value - a_value:+.{places}f}")):
                tk.Label(
                    box, text=value, anchor="w" if column == 0 else "e",
                    relief="solid", bd=1, padx=6, pady=5,
                    font=("Consolas", 10) if column else FONT,
                ).grid(row=row_number, column=column, sticky="ew", padx=2, pady=2)
        for row_number, label, a_speed, b_speed in (
            (9, "Shared start speed (km/h)", first_result.starting_speed_mps,
             second_result.starting_speed_mps),
            (10, "Finish speed (km/h)", first_result.ending_speed_mps,
             second_result.ending_speed_mps),
        ):
            speed_cells = (
                label,
                f"{a_speed * 3.6:.1f}" if a_speed is not None else "—",
                f"{b_speed * 3.6:.1f}" if b_speed is not None else "—",
                f"{(b_speed - a_speed) * 3.6:+.1f}"
                if a_speed is not None and b_speed is not None else "—",
            )
            for column, value in enumerate(speed_cells):
                tk.Label(
                    box, text=value, anchor="w" if column == 0 else "e",
                    relief="solid", bd=1, padx=6, pady=5,
                    font=("Consolas", 10) if column else FONT,
                ).grid(row=row_number, column=column, sticky="ew", padx=2, pady=2)
        first_seam = first_result.seam_speed_delta_mps
        second_seam = second_result.seam_speed_delta_mps
        seam_cells = (
            "Seam speed Δ (km/h)",
            f"{first_seam * 3.6:+.1f}" if first_seam is not None else "—",
            f"{second_seam * 3.6:+.1f}" if second_seam is not None else "—",
            f"{(second_seam - first_seam) * 3.6:+.1f}"
            if first_seam is not None and second_seam is not None else "—",
        )
        for column, value in enumerate(seam_cells):
            tk.Label(
                box, text=value, anchor="w" if column == 0 else "e",
                relief="solid", bd=1, padx=6, pady=5,
                font=("Consolas", 10) if column else FONT,
            ).grid(row=11, column=column, sticky="ew", padx=2, pady=2)
        for column in range(4):
            box.grid_columnconfigure(column, weight=1)
        tk.Label(
            box,
            text="*Equivalent pack-model energy. Seam speed Δ = finish minus start; "
                 "a nonzero value means a single initial-condition lap, not "
                 "a periodic steady-state lap. These are "
                 + ("synthetic course model comparisons." if self.course_spec.synthetic
                    else "model comparisons on the selected source course."),
            anchor="w", justify="left", wraplength=720,
        ).grid(row=12, column=0, columnspan=4, sticky="ew", pady=(10, 0))
        tk.Label(
            box,
            text=f"Saved records: A {run_ids[0][:16]} · B {run_ids[1][:16]}",
            anchor="w", font=("Consolas", 9),
        ).grid(row=13, column=0, columnspan=4, sticky="ew", pady=(5, 0))
        self._apply_theme()


def main() -> None:
    root = tk.Tk()
    LapSimDesktop(root)
    root.mainloop()
