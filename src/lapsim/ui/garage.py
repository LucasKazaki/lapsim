"""User-created Prius benchmark profiles, kept outside the repository."""

from __future__ import annotations

import json
import os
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
        clean_name = _profile_name(name)
        if any(isinstance(getattr(setup, key), bool) for key in CAR_INPUT_KEYS):
            raise ValueError("Car profile inputs must be numbers")
        profiles = list(self.list_profiles())
        if any(profile.name.casefold() == clean_name.casefold() for profile in profiles):
            raise ValueError("A saved profile already has that name")
        profile = SavedCarProfile(
            f"user:{uuid4().hex}",
            clean_name,
            {key: float(getattr(setup, key)) for key in CAR_INPUT_KEYS},
        )
        profiles.append(profile)
        self._write(profiles)
        return profile

    def delete(self, profile_id: str) -> None:
        profiles = list(self.list_profiles())
        remaining = [profile for profile in profiles if profile.profile_id != profile_id]
        if len(remaining) == len(profiles):
            raise KeyError(profile_id)
        self._write(remaining)

    def _write(self, profiles: list[SavedCarProfile]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        document = {
            "schema_version": 1,
            "profiles": [asdict(profile) for profile in profiles],
        }
        with NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=self.path.parent,
            prefix=".car_profiles_",
            suffix=".tmp",
            delete=False,
        ) as file:
            temporary_path = Path(file.name)
            json.dump(document, file, indent=2, allow_nan=False)
            file.write("\n")
        temporary_path.replace(self.path)
