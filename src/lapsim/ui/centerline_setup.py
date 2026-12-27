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


def read(app: LapSimDesktop, path: Path) -> tuple[str, Setup]:
    try:
        name, raw = _load(path)
        rebuilt = _resolve(app, raw["profile_id"], raw["course_id"], raw["inputs"])
        if _encode(rebuilt) != _encode(raw):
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
