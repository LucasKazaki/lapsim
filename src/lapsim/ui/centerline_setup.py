"""Content-addressed local Centerline settings. No results or executable paths."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
from math import isfinite
import os
from pathlib import Path
import re
import stat
from tempfile import TemporaryDirectory
import tkinter as tk
from typing import TYPE_CHECKING, Any

from lapsim import desktop
from lapsim.courses.course_bundle import course_geometry_sha256
from lapsim.courses.solver_grid import MAXIMUM_SOLVER_CELLS
from lapsim.courses.spatial_track import SpatialTrack
from lapsim.experiments import default_run_directory
from lapsim.profiles.adapter import snapshot_vehicle_config

from .course_catalog import (
    IMPORTED_COURSE_PREFIX, ImportedCourseError, check_course_copy,
    course_source_metadata, load_course, solver_cell_count_for_course, solver_track_for_course,
)
from .garage import CAR_INPUT_KEYS
from .presets import VehicleSetup
from .simulation import apply_uniform_road_grip, endurance_run_config, path_solver_settings

if TYPE_CHECKING:
    from .app import LapSimDesktop


RUN_KEYS = ("solver_step_m", "torque_request_percent", "road_grip_percent")
MODE = "Centerline (default)"
_LIMIT = 64 * 1024
Setup = dict[str, Any]
Choice = tuple[Path, str, Setup]


def _encode(value: Any) -> bytes:
    return (json.dumps(value, sort_keys=True, allow_nan=False, indent=2) + "\n").encode("utf-8")


def _digest(value: Any) -> str:
    return sha256(_encode(value)).hexdigest()


def _course(app: LapSimDesktop, course_id: str):
    bundle = app.imported_courses.get(course_id)
    if course_id.startswith(IMPORTED_COURSE_PREFIX):
        check_course_copy(default_run_directory().parent / "courses", course_id, bundle)
    spec = next((c for c in app.course_options if c.course_id == course_id), None)
    if spec is None:
        raise ValueError("The course is no longer available.")
    track = bundle.track if bundle is not None else load_course(course_id)
    source = course_source_metadata(spec, track, bundle=bundle)
    if app.course_spec.course_id == course_id and (
        app.track != track or json.loads(app.course_source_json) != source
    ):
        raise ValueError("The current course source changed. Reopen the course.")
    # The initial import and its portable copy may have different whitespace.
    # Bind the validated bundle content, not formatting of the original file.
    source.pop("loaded_bundle_file_sha256", None)
    return spec, track, source


class RunEntryError(ValueError):
    """Correctable in the active form, with focus returned to the entry."""

    key: str


class DriverRequestError(RunEntryError):
    key = "torque_request_percent"


class CellSizeError(RunEntryError):
    key = "solver_step_m"


def _check_text(key: str, text: object) -> None:
    if isinstance(text, str) and 1 <= len(text) <= 512 and text.isprintable():
        return
    if key == "torque_request_percent":
        raise DriverRequestError("Use 1 to 512 printable characters for driver request.")
    if key == "solver_step_m":
        raise CellSizeError("Use 1 to 512 printable characters for Cell size (max).")
    if key == "road_grip_percent":
        raise ValueError("Use 1 to 512 printable characters for road grip.")
    raise ValueError("Use 1 to 512 printable characters for each car input.")


def driver_request_fraction(text: str) -> float:
    """Bound the entered percentage exactly and retain the solver's float conversion."""
    _check_text("torque_request_percent", text)
    try:
        fraction = float(text) / 100.0
        entered = Decimal(text)
    except (ValueError, InvalidOperation) as error:
        raise DriverRequestError("Finish the driver request entry.") from error
    if not isfinite(fraction):
        raise DriverRequestError("Enter a finite driver request.")
    # A value outside the range can round to an endpoint. A nonzero value
    # can also vanish during either float conversion or division by 100.
    if not 0 <= entered <= 100 or (fraction == 0 and not entered.is_zero()):
        raise DriverRequestError("Driver request must be representable from 0 to 100%.")
    return fraction


def road_grip_multiplier(text: str) -> float:
    _check_text("road_grip_percent", text)
    try:
        multiplier = float(text) / 100.0
    except ValueError as error:
        raise ValueError("Enter a numeric assumed road grip percent.") from error
    if not isfinite(multiplier) or multiplier <= 0.0:
        raise ValueError("Assumed road grip must be finite and above 0%.")
    return multiplier


def cell_size_m(text: str) -> float:
    """Read the shared entry before applying Centerline or pose-specific grid limits."""
    _check_text("solver_step_m", text)
    try:
        step = float(text)
    except ValueError as error:
        raise CellSizeError("Enter a number for Cell size (max).") from error
    if not isfinite(step) or step <= 0:
        raise CellSizeError("Cell size (max) must be finite and above 0 m.")
    return step


def grid_request(text: str, course_id: str, track: SpatialTrack) -> tuple[float, int]:
    """Validate the requested and effective Centerline grid before allocation."""
    step = cell_size_m(text)
    if step > track.length_m:
        raise CellSizeError("Cell size (max) must be within the course length.")
    limit = f"This Cell size (max) would exceed the {MAXIMUM_SOLVER_CELLS}-cell compute cap."
    try:
        count = solver_cell_count_for_course(course_id, track, step)
    except ValueError as error:
        # The count policy can reject an excessive ratio before counting arcs.
        if "5000-cell compute cap" not in str(error):
            raise
        raise CellSizeError(limit) from error
    if count > MAXIMUM_SOLVER_CELLS:
        raise CellSizeError(limit)
    return step, count


def vehicle_setup(inputs: dict[str, str], request: float) -> VehicleSetup:
    """Read just the seven editable values, independent of other run controls."""
    from .app import CAR_FIELDS

    values = {}
    for label, key, unit in CAR_FIELDS:
        name = label if unit == "—" else f"{label} ({unit})"
        message = f"{name} must be a finite, positive number."
        text = inputs[key]
        try:
            _check_text(key, text)
        except ValueError as error:
            raise ValueError(f"{message} {error}") from error
        try:
            value = float(text)
        except ValueError as error:
            raise ValueError(message) from error
        if not isfinite(value) or value <= 0:
            raise ValueError(message)
        values[key] = value
    return VehicleSetup(**values, torque_request_fraction=request)


def _check_inputs(inputs: Any, editable: bool) -> None:
    keys = (*CAR_INPUT_KEYS, *RUN_KEYS) if editable else RUN_KEYS
    if not isinstance(inputs, dict) or inputs.keys() != set(keys):
        raise ValueError("Expected complete, single-line Centerline inputs.")
    for key in keys:
        _check_text(key, inputs[key])


def _resolve(app: LapSimDesktop, profile_id: str, course_id: str, inputs: dict[str, str]) -> Setup:
    """Rebuild every derived setting with the same course and car adapters as Run."""
    if not isinstance(profile_id, str) or profile_id not in app.profile_id_to_display:
        raise ValueError("The source car is unavailable. Review saved cars.")
    if not isinstance(course_id, str):
        raise ValueError("Invalid course ID.")
    saved = app.saved_profiles.get(profile_id)
    if profile_id.startswith("user:"):
        current = next((c for c in app.profile_store.list_profiles() if c.profile_id == profile_id), None)
        if saved is None or current != saved or app._profile_store_blocked:
            raise ValueError("The source car changed or was removed. Review saved cars.")
    editable = saved is not None or profile_id == "prius_2026_le"
    _check_inputs(inputs, editable)
    spec, track, source = _course(app, course_id)
    step, _ = grid_request(inputs["solver_step_m"], course_id, track)
    request = driver_request_fraction(inputs["torque_request_percent"])
    grip = road_grip_multiplier(inputs["road_grip_percent"])
    car = vehicle_setup(inputs, request) if editable else None
    vehicle, manifest = app._vehicle_for_profile(profile_id, car)
    apply_uniform_road_grip(vehicle, grip)
    grid = solver_track_for_course(course_id, track, step)
    return {
        "mode": MODE, "profile_id": profile_id, "profile_label": app.profile_id_to_display[profile_id],
        "saved_car_sha256": _digest(asdict(saved)) if saved else None,
        "base_profile_sha256": manifest.profile_sha256,
        "effective_vehicle_sha256": _digest(snapshot_vehicle_config(vehicle)),
        "course_id": course_id, "course_label": spec.label, "course_sha256": _digest(source),
        "grid_sha256": course_geometry_sha256(grid), "cells": grid.cell_count,
        "inputs": inputs, "torque_request_fraction": request, "road_grip_multiplier": grip,
        "solver": path_solver_settings(vehicle), "run": asdict(endurance_run_config(vehicle)),
    }


def validate_current_run(app: LapSimDesktop) -> None:
    app._read_run_settings()
    app._read_road_grip_multiplier()


def capture(app: LapSimDesktop) -> Setup:
    if app.driving_mode_var.get() != MODE:
        raise ValueError("Choose Centerline before saving a setup.")
    profile_id = app.profile_display_to_id[app.profile_var.get()]
    editable = profile_id == "prius_2026_le" or profile_id in app.saved_profiles
    keys = (*CAR_INPUT_KEYS, *RUN_KEYS) if editable else RUN_KEYS
    try:
        return _resolve(app, profile_id, app.course_spec.course_id, {k: app.inputs[k].get() for k in keys})
    except ArithmeticError as error:
        raise ValueError("Vehicle or run settings are outside the model range.") from error


def _directory(folder: Path) -> None:
    info = folder.lstat()
    if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("Expected a local setup folder.")


def _snapshot(path: Path) -> bytes:
    _directory(path.parent)
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError("Expected a single local setup file.")
    raw, _ = desktop._retained_bytes(path, _LIMIT)
    after = path.lstat()
    if after.st_nlink != 1 or not os.path.samestat(info, after):
        raise ValueError("The setup changed while opening.")
    return raw


def _document(name: str, setup: Setup) -> bytes:
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 80 or not name.isprintable():
        raise ValueError("Choose a setup name of 1–80 printable characters.")
    data = _encode({"format": "lapsim.centerline.v1", "name": name.strip(), "setup": setup})
    if len(data) > _LIMIT:
        raise ValueError("The setup exceeds 64 KiB.")
    return data


def save(folder: Path, name: str, setup: Setup) -> Path:
    """Publish one complete, immutable snapshot. Identical content cannot overwrite."""
    raw = _document(name, setup)
    destination = folder / (sha256(raw).hexdigest() + ".json")
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    _directory(folder)
    with TemporaryDirectory(dir=folder, prefix=".setup-") as work:
        stage = Path(work) / "settings"
        with stage.open("xb") as stream:
            owner = os.fstat(stream.fileno())
            if stream.write(raw) != len(raw):
                raise OSError("Incomplete setup write.")
            stream.flush()
            os.fsync(stream.fileno())
        if _snapshot(stage) != raw or not os.path.samestat(owner, stage.lstat()):
            raise OSError("Could not verify the staged settings.")
        if os.name == "nt":
            os.rename(stage, destination)
        else:
            os.link(stage, destination)
    if _snapshot(destination) != raw or not os.path.samestat(owner, destination.lstat()):
        raise OSError("Setup readback failed. Check the saved list.")
    return destination


def _setup_files(folder: Path) -> list[Path]:
    """Use the same discovery rules in Restore and the Garage deletion check."""
    try:
        _directory(folder)
    except FileNotFoundError:
        return []
    return sorted(path for path in folder.iterdir() if path.name.casefold().endswith(".json"))


def _load(path: Path) -> tuple[str, Setup]:
    # Expose renamed entries in both lists without opening unrecognized names.
    if not re.fullmatch(r"[0-9a-f]{64}\.json", path.name):
        raise ValueError("The filename does not match the saved setup format.")
    raw = _snapshot(path)
    if path.name != sha256(raw).hexdigest() + ".json":
        raise ValueError("Damaged or renamed setup.")
    try:
        data = json.loads(raw.decode("utf-8"))
        name, setup = data["name"], data["setup"]
        if not isinstance(setup, dict) or _document(name, setup) != raw:
            raise ValueError("Unsupported setup format.")
    except (KeyError, RecursionError, TypeError, ValueError) as error:
        raise ValueError("Invalid setup file.") from error
    source = setup.get("profile_id")
    if setup.get("mode") != MODE or not isinstance(source, str) or not source.strip():
        raise ValueError("Missing setup source.")
    user_car = source.startswith("user:")
    _check_inputs(setup.get("inputs"), user_car or source == "prius_2026_le")
    digest = setup.get("saved_car_sha256")
    if user_car:
        if (not source[5:].strip() or not isinstance(digest, str)
                or not re.fullmatch("[a-f0-9]{64}", digest)):
            raise ValueError("Invalid saved car reference.")
    elif digest is not None:
        raise ValueError("Unexpected saved car reference.")
    return name, setup


@dataclass(frozen=True)
class DeletionReview:
    """Names for the dialog and the content IDs reviewed before publication."""

    matches: tuple[tuple[str, str], ...]
    unreadable: tuple[str, ...]
    documents: tuple[str, ...]

    @property
    def blocked(self) -> bool:
        return bool(self.matches or self.unreadable)

    def heading(self, name: str) -> str:
        lines = [f"Keep “{json.dumps(name, ensure_ascii=False)[1:-1]}”"]
        count, unknown = len(self.matches), len(self.unreadable)
        if count:
            lines.append("1 saved setup uses this car." if count == 1 else f"{count} saved setups use this car.")
        if unknown:
            lines.append("Cannot check 1 setup file." if unknown == 1 else f"Cannot check {unknown} setup files.")
        return "\n".join(lines)


def review_deletion(folder: Path, profile_id: str) -> DeletionReview:
    """Read source IDs even when a saved car or a course has since changed."""
    matches, unreadable, documents = [], [], []
    for path in _setup_files(folder):
        try:
            name, raw = _load(path)
        except (OSError, ValueError):
            unreadable.append(path.name)
            continue
        # _load checked the full SHA-256 filename against the original bytes.
        documents.append(path.name)
        if raw["profile_id"] == profile_id:
            matches.append((name, path.stem[:12]))
    return DeletionReview(tuple(matches), tuple(unreadable), tuple(documents))


def publish(app: LapSimDesktop, folder: Path, name: str, setup: Setup) -> Path:
    """Serialize setup publication with removal of the referenced Garage car."""
    source = setup["profile_id"]
    if not source.startswith("user:"):
        return save(folder, name, setup)
    car = app.saved_profiles.get(source)
    if car is None or _digest(asdict(car)) != setup["saved_car_sha256"]:
        raise ValueError("The source car changed. Review saved cars.")
    with app.profile_store.hold_source(car):
        return save(folder, name, setup)


def _matches_synthetic_v1(stored: Setup, rebuilt: Setup) -> bool:
    """Accept only two measured renderings of the same built-in grid."""
    variants = _SYNTHETIC_V1_GRIDS.get(rebuilt["course_id"])
    if variants is None:
        return False
    # The validated local request selects the row. Never look up a file's
    # untrusted cell count, or mix one host's source with the other's grid.
    for candidate in (rebuilt, stored):
        source = candidate.get("course_sha256")
        if not isinstance(source, str):
            return False
        grid = variants.get(source, {}).get(rebuilt["cells"])
        if grid is None or candidate.get("grid_sha256") != grid:
            return False
    # Compare encoded bytes, including JSON number types and signed zeros.
    peer = dict(rebuilt, course_sha256=stored["course_sha256"], grid_sha256=stored["grid_sha256"])
    return _encode(peer) == _encode(stored)


def read(app: LapSimDesktop, path: Path) -> tuple[str, Setup]:
    try:
        name, raw = _load(path)
        rebuilt = _resolve(app, raw["profile_id"], raw["course_id"], raw["inputs"])
        if _encode(rebuilt) != _encode(raw) and not _matches_synthetic_v1(raw, rebuilt):
            raise ValueError("Stored settings no longer match the car, course, grid or model.")
    except RunEntryError as error:
        # A damaged file is not an error in the active form.
        raise ValueError(f"Saved setup: {error}") from error
    except (ArithmeticError, KeyError, TypeError) as error:
        raise ValueError("Incomplete or out-of-range setup.") from error
    return name, rebuilt


def run_text(app: LapSimDesktop) -> tuple[str, ...]:
    """These controls are not part of a saved Garage car or a lab draft."""
    return (app.course_spec.course_id, *(app.inputs[k].get() for k in RUN_KEYS))


def _exit_form(app: LapSimDesktop) -> tuple[str, ...] | None:
    if app._setup_baseline is None:
        return None
    return (*run_text(app), app.profile_var.get(), app.driving_mode_var.get())


@dataclass
class ExitReview:
    """One decision for the exact form, including any pending car overrides."""

    form: tuple[str, ...] | None
    choice: Choice | None = None

    @classmethod
    def start(cls, app: LapSimDesktop) -> ExitReview:
        return cls(_exit_form(app))

    def plan(self, app: LapSimDesktop) -> bool:
        self.check(app)
        if self.form is None or run_text(app) == app._setup_baseline:
            return True
        error = ""
        try:
            setup = capture(app)
        except (ArithmeticError, KeyError, OSError, TypeError, ValueError) as exc:
            setup, error = None, str(exc)
        decision = ask_exit(app, setup, error)
        if decision is None:
            return False
        action, name = decision
        if action == "discard":
            return True
        if action != "save" or setup is None:
            return False
        folder = app.profile_store.path.parent / "centerline_setups"
        path = folder / (sha256(_document(name, setup)).hexdigest() + ".json")
        self.choice = path, name.strip(), setup
        return True

    def check(self, app: LapSimDesktop) -> None:
        if self.form != _exit_form(app):
            raise ValueError("Centerline inputs changed. Close again to review them.")

    def commit(self, app: LapSimDesktop) -> None:
        """Run after all modal decisions, before the first unrelated write."""
        self.check(app)
        if self.choice is None:
            return
        path, name, setup = self.choice
        if capture(app) != setup or path.parent != app.profile_store.path.parent / "centerline_setups":
            raise ValueError("The car or course changed. Review the setup again.")
        try:
            publish(app, path.parent, name, setup)
        except FileExistsError:
            # A previous attempt may have saved before another window vetoed
            # teardown. Reuse only the exact original, never replace it.
            pass
        self.verify(app)

    def verify(self, app: LapSimDesktop) -> None:
        self.check(app)
        if self.choice is not None:
            path, name, setup = self.choice
            if read(app, path) != (name, setup):
                raise ValueError("Saved setup changed. Close again to review it.")


def _summary(setup: Setup) -> str:
    from .app import CAR_FIELDS

    values = setup["inputs"]
    lines = [
        setup["profile_label"], setup["course_label"],
        f"Centerline · {setup['cells']} cells · max {values['solver_step_m']} m",
        f"Driver request {values['torque_request_percent']}% · uniform grip {values['road_grip_percent']}%",
    ]
    if "mass_kg" in values:
        for label, key, unit in CAR_FIELDS:
            lines.append(f"{label}: {values[key]} {unit if unit != '—' else ''}".rstrip())
    else:
        lines.append("Uses the built-in vehicle model without editable overrides.")
    lines.append("One simulated lap. Settings only. No saved results will be changed.")
    return "\n".join(lines)


def _preview(panel: tk.Widget) -> tk.Text:
    box = tk.Frame(panel)
    box.pack(fill="both", expand=True, pady=6)
    text = tk.Text(box, width=60, height=14, wrap="word", padx=6, pady=6, state="disabled")
    bar = tk.Scrollbar(box, command=text.yview)
    bar.pack(side="right", fill="y")
    text.configure(yscrollcommand=bar.set)
    text.pack(fill="both", expand=True)
    return text


def _show(view: tk.Text, message: str) -> None:
    view.configure(state="normal")
    view.delete("1.0", "end")
    view.insert("1.0", message)
    view.configure(state="disabled")


def _unavailable(filename: str) -> str:
    safe = filename if filename.isprintable() else ascii(filename)
    return f"Unavailable · {safe}"


def dependency_list(panel: tk.Widget, review: DeletionReview) -> tk.Text:
    view = _preview(panel)
    view.configure(height=6)
    rows = [f"{prefix} · {name}" for name, prefix in review.matches]
    rows.extend(_unavailable(filename) for filename in review.unreadable)
    if review.unreadable:
        rows.append("\nCheck these files in centerline_setups against your backup before trying again.")
    _show(view, "\n".join(rows))
    return view


def _modal(app: LapSimDesktop, title: str, action: str, build, *, discard: bool = False):
    dialog = tk.Toplevel(app.root)
    accepted = None
    try:
        dialog.withdraw()
        dialog.title(title)
        dialog.transient(app.root)
        panel = tk.Frame(dialog, padx=12, pady=10)
        panel.pack(fill="both", expand=True)
        buttons = tk.Frame(panel)
        buttons.pack(side="bottom", fill="x")
        cancel = tk.Button(buttons, text="Cancel", command=dialog.destroy)
        cancel.pack(side="right")
        confirm = tk.Button(buttons, text=action, state="disabled")
        confirm.pack(side="right", padx=6)
        selection = build(panel, confirm)

        def commit() -> None:
            nonlocal accepted
            accepted = selection()
            if accepted is not None:
                dialog.destroy()

        if discard:
            def drop() -> None:
                nonlocal accepted
                accepted = ("discard", "")
                dialog.destroy()

            tk.Button(buttons, text="Discard", command=drop).pack(side="left")
        confirm.configure(command=commit)
        dialog.bind("<Escape>", lambda _event: dialog.destroy())
        dialog.protocol("WM_DELETE_WINDOW", dialog.destroy)
        dialog.deiconify()
        dialog.wait_visibility()
        dialog.grab_set()
        cancel.focus_set()
        dialog.wait_window()
    finally:
        if dialog.winfo_exists():
            dialog.destroy()
    return accepted


def ask_exit(app: LapSimDesktop, setup: Setup | None, error: str) -> tuple[str, str] | None:
    def build(panel, confirm):
        tk.Label(panel, text="Keep this setup before closing?").pack(anchor="w")
        tk.Label(panel, text="Setup name").pack(anchor="w")
        name = tk.Entry(panel, width=46)
        name.pack(fill="x")
        notice = tk.Label(panel, text="", wraplength=420, justify="left")
        notice.pack(anchor="w")
        view = _preview(panel)
        if setup is None:
            name.configure(state="disabled")
            _show(view, f"Cannot save setup: {error}\n\nCancel to correct the form, or discard these settings.")
        else:
            _show(view, "Save setup keeps the car values shown below, even if you chose "
                  "Discard in the Garage. It does not create a Garage car.\n\n" + _summary(setup))
            confirm.configure(state="normal")

        def choice():
            if setup is None:
                return None
            try:
                _document(name.get(), setup)
            except ValueError as exc:
                notice.configure(text=str(exc))
                return None
            return "save", name.get()

        return choice

    return _modal(app, "Unsaved Centerline setup", "Save setup", build, discard=True)


def ask_save(app: LapSimDesktop, setup: Setup) -> str | None:
    def build(panel, confirm):
        tk.Label(panel, text="Setup name · each change creates a separate copy").pack(anchor="w")
        name = tk.Entry(panel, width=46)
        name.pack(fill="x")
        _show(_preview(panel), _summary(setup))
        confirm.configure(state="normal")
        return name.get

    return _modal(app, "Save Centerline setup", "Save", build)


def ask_restore(app: LapSimDesktop, folder: Path) -> Choice | None:
    paths = _setup_files(folder)
    if not paths:
        raise ValueError("No saved Centerline setups yet.")

    def build(panel, confirm):
        tk.Label(panel, text="Choose a saved setup to check and preview.").pack(anchor="w")
        box = tk.Frame(panel)
        box.pack(fill="x")
        menu = tk.Listbox(box, height=4, width=60, exportselection=False)
        scroll = tk.Scrollbar(box, command=menu.yview)
        menu.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        menu.pack(fill="x", expand=True)
        for path in paths:
            try:
                label, _ = _load(path)
            except (OSError, ValueError):
                menu.insert("end", _unavailable(path.name))
            else:
                menu.insert("end", f"{path.stem[:12]} · {label}")
        view = _preview(panel)
        choice: Choice | None = None

        def select(_event) -> None:
            nonlocal choice
            choice = None
            confirm.configure(state="disabled")
            if not menu.curselection():
                _show(view, "Select a setup.")
                return
            path = paths[menu.curselection()[0]]
            try:
                name, setup = read(app, path)
            except ImportedCourseError as error:
                _show(view, f"Cannot restore this setup.\n{_unavailable(path.name)}\n{error}")
                return
            except (OSError, ValueError) as error:
                reason = str(error) if isinstance(error, ValueError) else "The file is missing or unreadable."
                _show(view, f"Cannot restore this setup.\n{_unavailable(path.name)}\n{reason}\n\n"
                      "Check the original file and filename in centerline_setups against your backup. "
                      "Keep the original car and course available.")
                return
            _show(view, f"{name} · {path.stem[:12]}\n{_summary(setup)}\n"
                  "Restore replaces the car, course and run settings. Run again for updated plots.")
            choice = path, name, setup
            confirm.configure(state="normal")

        menu.bind("<<ListboxSelect>>", select)

        def selected() -> Choice | None:
            current = menu.curselection()
            if choice and current and paths[current[0]] == choice[0]:
                return choice
            return None

        return selected

    return _modal(app, "Restore Centerline setup", "Restore", build)


# lapsim.centerline.v1 only. Exact generator_v1 observations from the Windows
# and Ubuntu installed packages in https://github.com/LucasKazaki/lapsim/actions/runs/52115043949
# (desktop-garage-reload.log, SETUP_GRID_DEMO and SETUP_GRID_PRACTICE).
# Course ID -> full source metadata digest -> cell count -> full grid digest.
# As the requested length decreases, no source interval loses subdivisions.
# Thus each distinct split vector has a distinct total for a fixed source.
# All 65 pairs agreed on closed, stations, curvature and split vectors. Tiny
# trigonometric differences in x/y change the complete digests. Never round
# those coordinates or promote a new pair without an independent comparison.
_SYNTHETIC_V1_GRIDS: dict[str, dict[str, dict[int, str]]] = {
    "synthetic_rounded_rectangle_v1": {
        "b1e4d4224b01b2402ca2eee1aca3c90e723acdf714a180b55a91137c60a4c5c3": {
            392: "a094b5c46cda594bf131c36d48b434cf35b7bf4c1198cd36bce5980d96569784",
            632: "83093d80a78d47f5393690df40d2abe620e6e3cc0ae75bdc80d2f661bb4b0a92",
            708: "65c98a30dbd209e407e917ce1f1e1e74247c6f090e1eb2f64d0289cbf77544ee",
            746: "66e9d984d45ad975287d59ea5fa0380205f169f79e3942dccdf66cef3a9da674",
            784: "a191e07b0191cea4c326459c1e60e59367433bb69c905d22ded948cdbd32e1e8",
            785: "54518105baa4690674b30ba80fadffa8e18e2658a89da52895c67e505cafa56c",
            1024: "15e298008b7da5db1e1b2f3fbd4e9a88aca5b031ccc9e660bdc6c980b18de02e",
            1100: "5e92a3bf936a4806fc683d9ad29aae2362ead3c7f1023a9f21ec14c5943ff477",
            1138: "08a732631b6d053491c549112b9d84c0a60008b04fc6e49a837a3c503eafc279",
            1176: "1da754553b7dd5da89e15aaaf50d1672e5497b9095e45abd8e9ea4fcecc76ad9",
            1177: "21ba50b5afcc7520722469a5ff6eef46e931c601e1b7ba339c1c81cea909089a",
            1416: "06b21ff16be17327ea0b7edb59c1351bad54cad468a903457b2bc7f7c6392e19",
            1492: "1b9e42e32498b02d5307d64e91992602748068b5d30dc720fb624c61ab7698f4",
            1530: "6030615aaae376512ab1fc7caa4f010847cacba9ac1272af31fbe24c86956e18",
            1568: "c87ecf249007de4f51867b801d4ef8f73cd2851f4c2a3f6e9b8e4fcb77e546dc",
            1569: "15ea506e73849e2947d30a4bf44cb98ffc7e9b2c69ae7f3fc8efb9ce64d3ef63",
            1808: "c0e5fdbc739fe230189f7c918fb153058415a413e9e237b48f2550b0162b1ad1",
            1884: "1f6d36d0928e66148c588f8f90dd662cf06c182708ff4dc721f1bc331231d853",
            1922: "0f54ef70a0cd751896737594cf0ece2c748f9b625f5ed69698c189676628d147",
            1960: "02c5ca98d86ff63daf41487e30d7660204ca2c05815e125b20f1ea76dfe5029b",
            1961: "c222ebb812f6ba47557eeff2cc566fab109835ae60fca5847e92bdfe5304a6e7",
            2200: "8cbc720007d9a560d08e3f89bf492c13adc7c65dd50858e80a2af4af94477464",
            2276: "330ba97786ec36ead4e6e82e83420302a1fd8f270bc74846258518c17b1188c4",
            2314: "b1c0a07e1dbf7feeadd861f7d901e0730ebc67eb158a7cad416e3d29d7436da8",
            2352: "bf13242c6e60be34984aac82400ab483b8b10c9fcec06909ec8fa0a7e900b875",
            2353: "6574b6ffbebc20a108fb4ea18dd918506fe6f8e3210300eeb59001ce61d26aca",
            2592: "e04f612dde2ab62486e6da8a40cf3efad93b891251348d0bed329cf64d6b7e6c",
            2668: "135c1d68c7139f6f7a9acb36a9ce145ff924a60dec0339fc20c5aa80e6c0f6cf",
            2706: "fac4aa7945efddf048a21c2a96cc23159cece314643e1f529ca58519f859b2de",
            2744: "a43357fb5a525e7c7e1b9fb1fbe18de469722678c04643cbfa47ea312ca95b37",
            2745: "c4bef25cd9255a812d0ae577aaa7d295363225a4deab201edb0ff76fb94024bb",
            2984: "ad3bed03bf7b0f478d35aacb94ef53e7eae283c8977cf64a0a17b0cf9e8efa05",
            3060: "25a619df337099b6f767771376e2ecbbed7c8dbefdcc712921726aceb785e934",
            3098: "262ab9d5d06a252b4eb07a215f0ff245a493e65bf7330042c6e204aa72fb9016",
            3136: "42786d943a400862ae8a29adb09ec15e3fa107b60c415689fbb1b2014152ee0d",
            3137: "8f6b57e10e1d1454fa753340d5d81539ba3652ee050bed0bcf954fdf1512c7ed",
            3376: "317db36932348a10ee32226cab8718debb59c48523d126206f3cfd049ecf5a3d",
            3452: "1a9c0f2c62cd81a0c5cb9f2fc38ee874602da62e3e082a80e99539625cfccbb1",
            3490: "2d24e28c62824b55e3db54457bb67b65d6a1a719a08b236fcfd87b8bc4aa464d",
            3528: "b4fa82154ad39ead953b13a54212ffe059858d433dd380a40c0367a263f52b1e",
            3529: "ecf95be989307a6710b934fe36fcabc25d6d51cdeb20665a4fb95e44766f142b",
            3768: "14f3dbc648a183e7b1b7d5bde165b6b3ec3e8bfbede6a91e771e108fc5b7a518",
            3844: "1a17a86b50f8212b1c9f092d87347ef592ccf6e762249d4866aed702b2e4e5d0",
            3882: "d22b5f320b6ffec3007c9bd4bb0b75b2b10d2ba9cb18da71c8a8c0ad286317f0",
            3920: "f15a43598bd79f76739049dadef1610aa8416615fec8dcd1c7d9ca99ad869eea",
            3921: "1f46acb96988532158dedeb023c43c1b70a5c1a362db22f1eff49107d845fb7d",
            4160: "f2006ccf1d8319dcef139d0f71dd06e9ec45ecd5bfdec4749a0b5b77f04660c4",
            4236: "8ea1da447b3b73565818b33e3354765814fbd3517766f6bf61201bf281fd94d1",
            4274: "d168be6f4d7dc2f7506ed18dca470759dca948f666e39d9b13578900ab86ea6b",
            4312: "f7457f596b5fd8522485cf174a4f2e6ecd1a990e90ca0e7a6f82bfddb0e0f22a",
            4313: "91b6a6b0d5f3a1ae99d591290c40afe226656f4a7998080848f0d3996d675b7b",
            4552: "adc386c63ddd858264562c4ce328827077c88d92f4bd1ec3037f721615b77769",
            4628: "37146bc4eb70f362c7e95315dcd98cbabbb21ed8941251a2afe8b093943346ff",
            4666: "68e17371fdf40ff720811a5044942ea240b1087c43b8a03c7c232a85a4e6568e",
            4704: "b7049134b09e44fef586d827fc14f5dc48a20f0970d33fc80e6bb4c92eff1702",
            4705: "d647d2fa39962fa9d16e2ebbaec8668915944aa9a711912fa906025139188ebc",
            4944: "3eac6314a3b130ae8aa25184d285afbfa323c798ca5ce0cb4091c8384767c05d"
        },
        "ab8cffb248dd2cfd83a4cc6bb911e84ddae58227c531a23481104b5a153da9f7": {
            392: "4fccd2e3626db26e27c5c3e1ed0f4f7f6e43f0e87dcab3881b83973b1b5819bb",
            632: "bba63a3971c12a07908a3efc6981441e2cbc32113c26d2e856e602937e438afb",
            708: "882d4c66696d3878a1af8ae0f3fc6e6750ea66f65c33c71dcb8ea5341c2329f0",
            746: "3b354320f7f0b0b8c8f51553ca6b642ed2fbfa1d486c4bc1a2ca85bceca5ee94",
            784: "083c98dd9fa94ef67824352170e23f0aa88a3f68c0cd776333a9303c7f53bf59",
            785: "deed7f806a6755dbb4ba26554eee7d39ccb4e9213d6b6ea3d32d65d1a1694d00",
            1024: "6f4fb8d6c96be05592dd80bce6279908458769c2f47937b7031e7a9b03f5457a",
            1100: "37957f56d13425353cecc317a0bc91ba3437cb8e61a55a74f60ef2e07b14b80e",
            1138: "1ee35e0e4c5276040e51441a1bd08dc910cec48d538f35f304f0e4f2296ec783",
            1176: "91dc392634908a27c4c3208afcb1911ad3f06e26d5ac53043e5ab8286dba2797",
            1177: "b940d37ee29ee441ff4fcab8fcd4eef16352a547bea450162a6abd1094e5e13d",
            1416: "7d5c679cfdfe5a938a71bbf7166d4f1f0ffc6268dba76431b0cb25e8d596ca2b",
            1492: "2b0c5fd606a5c58a873b1ea97cc7cff69c8ac41e45112e34af376612159f514b",
            1530: "b7cb5b3833c2fce4dfb0b442c01c539e9d937fca1d4ae8499a3d0887e30943e6",
            1568: "b04b162045bc8c5b19c9d252e1424d9e7f05c84ad6244245ca3e332c831fe881",
            1569: "9860ede97aa5dea03f000793769b857658caac8943b100b5e649aea148824e53",
            1808: "32a22236865adb16a3e32f6959b3a561008f9ff8d7c6d5bd13e466927ebc06c1",
            1884: "f374e9170fd7b51d6b03303c16ad21e325e59cb4b1aa75e7e48144a4606a241e",
            1922: "9d5bedc0660b5a990d13afde06eebaf81cf98891b6e43e9f4fcf9c9d37612d6c",
            1960: "1c27da70d3a2785509f634d2dea2e31460968ff7a1e0bc7aab1ab94d86b05ab3",
            1961: "837dd54d38e0131767290c3bb54a91f3f9e7cfadcfb1500d5c22011cbb37a340",
            2200: "e19d36c2dd96ab83f1f8495c3abfb9c9e050f86df1369a310acbbb593d24e76a",
            2276: "bd731306af60a8ecb9abfffa47edc56db8c4136a874dcb48b3dba0da834b354c",
            2314: "8ae1a819cd53e163a16c88346a3bc2fdaedce238914207f727b6f8a5d4fa1daa",
            2352: "6c459e70bbd63c786af9944ef019ce892d5c38b4628905d743c9a4bb023ca463",
            2353: "1c1c5ed717cedcd3241de1c72376ff074b1c270229c85517a8a34e30ef8574d3",
            2592: "cde65b8dc3128eb52054ae7315d50e115a8fb22c88df4e29331fd192df5b467f",
            2668: "efb683e51233e85616a1659eee9a374c42012ce0f9ca876869a8b48a09e1b326",
            2706: "eecb8981e3716a795dec782d8a1a5e9f22e5ae59874fed87b315612f0af94ecf",
            2744: "547729e414f0f23a7f4ea839e31a8945d9218d6d04500e8d16fcafd52b641578",
            2745: "1f52ac5d153a098cbc93c9aefea9d7d3a79d827d286980ed09709aba7e5cb1e3",
            2984: "5c4a8be4e6e2276ad440602435707b570b814c3221d4ea0813921338d40badb0",
            3060: "b3994fdb8c4c11cb86d33925c03dd23617ca0373ad7779049ba198b7be54b43a",
            3098: "f58246e38b730ef6ea90348b639498208395f7d9df61c11993f285e29ad612ec",
            3136: "7ce3fcae1b244193d80224109ba50c01ab7d44f45b39f12088d6e700ebadb1cc",
            3137: "aabafe84c4f096dd7cd5e411814c6c9f9761a96e53e2fb3b68b37a311847e12c",
            3376: "a3e4f2e311958edbefeb4c6592c9ab65137cb10f71824eaaca776ea8e2df5e31",
            3452: "5d8e71038814bee8bcc24154c09065e257525e230d876dc635060a4b2aec6636",
            3490: "b4bbbca58d70ba53d90024db7b55d6ad69f51ef8ac3ef66d363cdb6b97e4deac",
            3528: "2267be5a14e51b8d19eb30cbf27db5ac986cc4f8deb446d5473899823e233a44",
            3529: "2c84bc7a43db53d7495563f67db203faa7ac71f44107fa99c05a21909ed7e250",
            3768: "202e1123cbdc771cdafe8de069dbf1c4b264aa3684475c1ff5de8fcdb61c5e0f",
            3844: "947b8b4e8a3653038393d628aca8bf10137a53480a99d5dcff306c064fcab6a4",
            3882: "9e3108dd26658c612e666bca784ab9c11d53e6a5cec98dfda769cdf3e8d143e7",
            3920: "db76e02f76777c0e28c9fdb97b4cb0c066858c4388d105d838677f77241a43db",
            3921: "fbb98401f63a6f925a6f06cf89dcf5e1b4528e3b747161550d5a8375161baf13",
            4160: "1a704e830127949c3996999a8a9f0c54d1ca4e394250ba019b29cb82de11659b",
            4236: "fcc4f0485d8cc315bfe18346dd1f9493845bd07bb6cca67c415cccce22ed7fa7",
            4274: "9d8313f3037e751dc622df792ab1cf57c6f586f18e69bb5a35eb56a41b00b8e6",
            4312: "152590ba9c155162f96f581021906277df6318451392eff006a1700ea276c03c",
            4313: "6ec7f799d1bd2d243d7cfcd38e1955b65ba4f5751ab51a587f7176f37074aee8",
            4552: "863973a3fd1cd29ce7c8921a256d26e3fe3c5d9070f9573819b4023129bc6cac",
            4628: "ff63491cdd274fc29f6eb6d0c9889b15a3a78adf97197a70868784b682e238b3",
            4666: "0c358bb4699f81f1d1cf50f7a72294f7705d606b6fd169799603fc46dad9c482",
            4704: "69272fde0090e0cc10ff6a999d2b95456950ac6ac1da7b33984f1209512cb7eb",
            4705: "d9e928d3429199f7a8631b5656cce9df45b99278c99917b1293cf75868d06971",
            4944: "21313c5af9bf194f438951efd7d8f521ac04e79854e4e845e4cc4516d46548f7"
        }
    },
    "synthetic_fsae_endurance_style_v1": {
        "6b077526bd56124b7499b2d72b682e99d215723ad6c0bfb04afd2e71bbc62a4b": {
            1640: "007df88ec76d88640cb6b32cd1ccbfc43ef0c253dc9225c7d4259d60cc262702",
            2960: "22d4e7d48f75f2251a2f213bd2b0bb6700745d412e2b2d5a9a6acb4f631f2fb8",
            2968: "df89dc7c16df7773df0e64d223ede8bedf96208cb0d2fcb6b8e6e23a46960b42",
            3280: "da3b80a953ec4f0b652226a3fe85ca7d56d11b573ab7ed447b85622e4a423575",
            4599: "5362f58222db60a24edf8f252c99fea3011f5d853845aa0d53c0c1615804658c",
            4600: "63c608d2bb3be1ac0fa735727d6d60ce4b155aa8ab8a0fa40bb330e8c2e5c713",
            4608: "b926fbbaf2f21388597708d06379d85ba66751ec02a068f293cc936260fe7c72",
            4920: "a41ef5d3733b572f96508dba3d9224986d9ee79599b63cfabbc59b39532c3971"
        },
        "3fbecea03ea6b82c7fd2a422ca4de03417f82f2a14d5b195accef032de7eec55": {
            1640: "aca80eb23ef94c5834c2ca5a58ab9c1d4d88def038b13423ab7d638d6d17cda0",
            2960: "3c7160999273c43c94a4b30a9b127e8148b275a2b4e7238539b3a8903e112bb9",
            2968: "b4e83293914d9667625d4a65c4a9713624f3a308bffdcf10543c4314b692eb34",
            3280: "ecc912f089d069248c7c0eb7507f5b1903b54f58094a82b2c554608d36f37ecc",
            4599: "610d13016dfa977d434ce138e0aa07c18665ae1d556952094c61f2d52d943544",
            4600: "ef3b6982bff4a8f7e633f662b103082be55ad32224621af93f9ca0c6eca4862d",
            4608: "655f21abeb1227f29958249ad098d6b3c0b5a3749a77dc312719177fcbccb82f",
            4920: "6c316a8b24f412dfa36746cfe06589d05a3abf3ae310b66f4c7fa0007b3144d7"
        }
    }
}
