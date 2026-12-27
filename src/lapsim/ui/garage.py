"""User-created Prius benchmark profiles, kept outside the repository."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import asdict, dataclass
from pathlib import Path
from stat import S_ISREG
from tempfile import NamedTemporaryFile
from uuid import uuid4

from .presets import VehicleSetup


CAR_INPUT_KEYS = (
    "mass_kg",
    "peak_power_kw",
    "wheelbase_m",
    "tire_radius_m",
    "tire_mu",
    "drag_area_m2",
    "top_speed_kph",
)


def default_profile_path() -> Path:
    app_data = os.environ.get("LOCALAPPDATA")
    base = Path(app_data) if app_data else Path.home() / ".lapsim"
    return base / "LapSim" / "car_profiles.json" if app_data else base / "car_profiles.json"


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    # A later Save rewrites the whole document. Never silently drop a field.
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate saved profile field")
    return fields


def _profile_name(name: str) -> str:
    name = name.strip()
    if not name or len(name) > 80 or "\0" in name:
        raise ValueError("Profile name must contain 1–80 characters")
    name.encode("utf-8")  # Reject lone JSON surrogates before creating Tk labels.
    return name


@dataclass(frozen=True, slots=True)
class SavedCarProfile:
    profile_id: str
    name: str
    inputs: dict[str, float]

    def setup(self, torque_request_fraction: float = 1.0) -> VehicleSetup:
        return VehicleSetup(
            **self.inputs,
            torque_request_fraction=torque_request_fraction,
        )


class UnconfirmedCopy(OSError):
    """A specific new car was published but its save could not be verified."""

    def __init__(self, message: str, candidate: SavedCarProfile) -> None:
        super().__init__(message)
        self.candidate = candidate


class ProfileStore:
    """Versioned local profile store with validated, atomic writes."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or default_profile_path()

    def list_profiles(self) -> tuple[SavedCarProfile, ...]:
        try:
            mode = self.path.lstat().st_mode
        except FileNotFoundError:
            return ()
        if not S_ISREG(mode):
            raise ValueError("Saved car profiles require a regular file")
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"), object_pairs_hook=_unique_fields)
        except RecursionError as error:
            raise ValueError("Saved car profile file is too deeply nested") from error
        if (
            not isinstance(data, dict)
            or set(data) != {"schema_version", "profiles"}
            or type(data["schema_version"]) is not int
            or data["schema_version"] != 1
            or not isinstance(data["profiles"], list)
        ):
            raise ValueError("Unsupported saved car profile file")
        profiles: list[SavedCarProfile] = []
        seen: set[str] = set()
        names: set[str] = set()
        for item in data["profiles"]:
            if not isinstance(item, dict) or set(item) != {"profile_id", "name", "inputs"}:
                raise ValueError("Invalid saved car profile")
            profile_id = item.get("profile_id")
            name = item.get("name")
            values = item.get("inputs")
            if (
                not isinstance(profile_id, str)
                or not profile_id.startswith("user:")
                or not profile_id[5:].strip()
                or not isinstance(name, str)
                or not isinstance(values, dict)
                or set(values) != set(CAR_INPUT_KEYS)
                or any(type(value) not in (int, float) for value in values.values())
                or profile_id in seen
            ):
                raise ValueError("Invalid saved car profile")
            profile_id.encode("utf-8")
            name = _profile_name(name)
            if name.casefold() in names:
                raise ValueError("Duplicate saved profile name")
            try:
                setup = VehicleSetup(**values)
            except OverflowError as error:
                raise ValueError("Saved car profile value is out of range") from error
            profiles.append(SavedCarProfile(
                profile_id, name, {key: float(getattr(setup, key)) for key in CAR_INPUT_KEYS},
            ))
            seen.add(profile_id)
            names.add(name.casefold())
        return tuple(profiles)

    def save(self, name: str, setup: VehicleSetup) -> SavedCarProfile:
        return self._save(name, setup, expected=None)

    def _save(
        self, name: str, setup: VehicleSetup, *, expected: dict[str, SavedCarProfile] | None,
    ) -> SavedCarProfile:
        profiles, clean_name = self._prepare_copy(name, setup, expected)
        profile = self._new_profile(clean_name, setup, profiles)
        self._write(
            [*profiles, profile], expected={p.profile_id: p for p in profiles},
            new_copy=deepcopy(profile),
        )
        return profile

    @staticmethod
    def _new_profile(
        clean_name: str, setup: VehicleSetup, profiles: list[SavedCarProfile],
    ) -> SavedCarProfile:
        profile = SavedCarProfile(
            f"user:{uuid4().hex}",
            clean_name,
            {key: float(getattr(setup, key)) for key in CAR_INPUT_KEYS},
        )
        if any(p.profile_id == profile.profile_id for p in profiles):
            raise ValueError("Could not assign a new profile ID. Nothing was saved.")
        return profile

    def validate_copy(
        self, name: str, setup: VehicleSetup, expected: dict[str, SavedCarProfile],
    ) -> None:
        """Check a proposed copy without allocating an ID or writing the Garage."""
        self._prepare_copy(name, setup, expected)

    def _prepare_copy(
        self, name: str, setup: VehicleSetup, expected: dict[str, SavedCarProfile] | None,
    ) -> tuple[list[SavedCarProfile], str]:
        clean_name = _profile_name(name)
        if any(isinstance(getattr(setup, key), bool) for key in CAR_INPUT_KEYS):
            raise ValueError("Car profile inputs must be numbers")
        profiles = self._current_profiles(expected)
        if any(profile.name.casefold() == clean_name.casefold() for profile in profiles):
            raise ValueError("A saved profile already has that name")
        return profiles, clean_name

    def _current_profiles(
        self, expected: dict[str, SavedCarProfile] | None,
    ) -> list[SavedCarProfile]:
        try:
            profiles = list(self.list_profiles())
        except (OSError, ValueError) as error:
            if expected is None:
                raise
            raise ValueError(
                "Cannot read the saved profiles. Check the file and choose Review saved cars."
            ) from error
        if expected is not None and {p.profile_id: p for p in profiles} != expected:
            raise ValueError(
                "Saved profiles changed on disk. Choose Review saved cars before continuing."
            )
        return profiles

    def delete(self, profile_id: str) -> None:
        profiles = list(self.list_profiles())
        remaining = [profile for profile in profiles if profile.profile_id != profile_id]
        if len(remaining) == len(profiles):
            raise KeyError(profile_id)
        self._write(remaining, expected={p.profile_id: p for p in profiles})

    def delete_selected(
        self, profile_id: str, expected: dict[str, SavedCarProfile],
        copy_as: tuple[str, VehicleSetup] | None, *, before_publish: Callable[[], None] | None = None,
    ) -> tuple[tuple[SavedCarProfile, ...], SavedCarProfile | None]:
        """Replace the selected profile and optional new copy in one publication."""
        if profile_id not in expected:
            raise ValueError("Select a saved car before deleting it.")
        copy = None
        if copy_as is None:
            profiles = self._current_profiles(expected)
        else:
            name, setup = copy_as
            profiles, clean_name = self._prepare_copy(name, setup, expected)
            copy = self._new_profile(clean_name, setup, profiles)
        remaining = [p for p in profiles if p.profile_id != profile_id]
        if copy is not None:
            remaining.append(copy)
        intended = deepcopy(tuple(remaining))
        self._write(remaining, expected=expected, before_publish=before_publish)
        try:
            reloaded = self.list_profiles()
            if reloaded != intended:
                raise ValueError("Garage contents changed.")
        except (OSError, ValueError) as error:
            raise OSError(
                "Garage written but could not be verified. Check the file before trying again."
            ) from error
        return reloaded, copy

    @contextmanager
    def _writer_guard(self) -> Iterator[None]:
        """Hold a nonblocking, process-scoped file lock only during publication.

        Keep the empty sidecar in place so that replacing the JSON cannot
        give another LapSim writer a different lock.
        """
        lock = self.path.with_name(self.path.name + ".lock")
        try:
            handle = lock.open("x+b")
        except FileExistsError:
            if not S_ISREG(lock.lstat().st_mode):
                raise OSError("Garage lock must be a regular file.") from None
            handle = lock.open("r+b")
        with handle:
            try:
                if sys.platform == "win32":
                    import msvcrt

                    # Lock byte zero, even for an empty file. Closing releases it.
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as error:
                raise OSError("Garage is busy or cannot be locked. Try again later.") from error
            if not os.path.samestat(os.fstat(handle.fileno()), lock.lstat()):
                raise OSError("Garage lock changed on disk. Check the profile folder.")
            yield

    @contextmanager
    def hold_source(self, source: SavedCarProfile) -> Iterator[None]:
        """Keep the reviewed source stable while Desktop saves a dependent setup."""
        with self._writer_guard():
            if source not in self.list_profiles():
                raise ValueError("The source car changed or was removed. Review saved cars.")
            yield

    def _write(
        self, profiles: list[SavedCarProfile], *, expected: dict[str, SavedCarProfile],
        before_publish: Callable[[], None] | None = None, new_copy: SavedCarProfile | None = None,
    ) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        document = {
            "schema_version": 1,
            "profiles": [asdict(profile) for profile in profiles],
        }
        raw = (json.dumps(document, indent=2, allow_nan=False) + "\n").encode("utf-8")
        file = NamedTemporaryFile(
            dir=self.path.parent, prefix=".car_profiles_", suffix=".tmp", delete=False,
        )
        stage = Path(file.name)
        owner = None
        published = False
        try:
            with file:
                owner = os.fstat(file.fileno())
                if file.write(raw) != len(raw):
                    raise OSError("Incomplete Garage write.")
            with self._writer_guard():
                # Detect a completed intervening edit while excluding new
                # LapSim publications until replacement has finished.
                self._current_profiles(expected)
                if before_publish is not None:
                    before_publish()
                if (
                    not os.path.samestat(owner, stage.lstat()) or stage.read_bytes() != raw
                    or not os.path.samestat(owner, stage.lstat())
                ):
                    raise OSError("Could not verify the staged Garage.")
                stage.replace(self.path)
                published = True
                if self.path.read_bytes() != raw:
                    raise ValueError("Published Garage bytes differ.")
        except BaseException as error:
            # Include errors leaving the writer guard, but never report a copy
            # for a failed staging write, stale store, busy lock or failed replace.
            if published and isinstance(error, (OSError, ValueError)):
                warning = "Garage written but could not be verified. Check the file before trying again."
                if new_copy is not None:
                    raise UnconfirmedCopy(warning, new_copy) from error
                raise OSError(warning) from error
            if owner is not None:
                try:
                    if os.path.samestat(owner, stage.lstat()):
                        stage.unlink()
                except FileNotFoundError:
                    pass
                except OSError as cleanup:
                    error.add_note(f"Garage staging cleanup failed: {cleanup}")
            raise


def save_profile_copy(
    store: ProfileStore, expected: dict[str, SavedCarProfile], name: str, setup: VehicleSetup,
) -> tuple[SavedCarProfile, ...]:
    """Save a separate car before switching and verify the entire reloaded Garage.

    Match profiles by ID in any order. External editors and older versions
    do not participate in the Garage writer lock.
    """
    saved = store._save(name, setup, expected=expected)
    requested = SavedCarProfile(
        saved.profile_id, _profile_name(name),
        {key: float(getattr(setup, key)) for key in CAR_INPUT_KEYS},
    )
    warning = (
        "Profile written, but the Garage could not verify it on reload. "
        "Check the file and choose Review saved cars before retrying to avoid duplicates."
    )
    try:
        reloaded = store.list_profiles()
    except (OSError, ValueError) as error:
        raise UnconfirmedCopy(warning, requested) from error
    if (
        saved != requested or len(reloaded) != len(expected) + 1
        or {p.profile_id: p for p in reloaded} != {**expected, saved.profile_id: requested}
    ):
        raise UnconfirmedCopy(warning, requested)
    return reloaded
