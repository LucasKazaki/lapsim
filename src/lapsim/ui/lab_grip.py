"""World-frame contact geometry for a verified, saved desktop comparison."""

from __future__ import annotations

from dataclasses import dataclass
from math import cos, isfinite, sin

from lapsim.dynamics import (
    PlanarRoad, PlanarVehicleConfig, RectangularGripPatch, RoadDomain, WHEEL_NAMES,
)


@dataclass(frozen=True, slots=True)
class Box:
    xmin: float
    xmax: float
    ymin: float
    ymax: float


@dataclass(frozen=True, slots=True)
class Contact:
    label: str
    x: float
    y: float
    zone: str
    grip: float | None


@dataclass(frozen=True, slots=True)
class Car:
    side: str
    x: float
    y: float
    heading: float  # body heading in radians, independent of front steering
    contacts: tuple[Contact, ...]


@dataclass(frozen=True, slots=True)
class GripFrame:
    index: int
    time_s: float
    run_id: str
    base: float
    patch: Box | None
    multiplier: float | None
    domain: Box | None
    cars: tuple[Car, Car]
    final: bool


def _box(area: RoadDomain | RectangularGripPatch | None) -> Box | None:
    if area is None:
        return None
    return Box(area.x_min_m, area.x_max_m, area.y_min_m, area.y_max_m)


def _car(
    run: dict, side: str, index: int, final: bool,
    offsets: tuple[tuple[float, float], ...], road: PlanarRoad,
) -> Car:
    state = run["states"][index]
    x, y, heading = state["x_m"], state["y_m"], state["heading_rad"]
    c, s = cos(heading), sin(heading)
    contacts = []
    for i, (label, (dx, dy)) in enumerate(zip(("FL", "FR", "RL", "RR"), offsets, strict=True)):
        # Preserve the plant's operation order, including at inclusive edges.
        wx, wy = x + c * dx - s * dy, y + s * dx + c * dy
        if not (isfinite(wx) and isfinite(wy)):
            raise ValueError("Nonfinite wheel contact")
        if final:
            # A pose exists at the final boundary, but there is no evaluation.
            contacts.append(Contact(label, wx, wy, "final", None))
            continue
        wheel = run["evaluations"][index]["wheels"][i]
        sample = road.query(wx, wy)
        if (
            wx != wheel["world_contact_x_m"] or wy != wheel["world_contact_y_m"]
            or sample.valid is not wheel["road_valid"]
            or sample.material_id != wheel["road_material_id"]
            or sample.friction_multiplier != wheel["road_friction_multiplier"]
        ):
            raise ValueError("Saved wheel contact disagrees with its pose or road")
        # The patch can share both the name and the multiplier of the base.
        zone = "base"
        if not sample.valid:
            zone = "outside"
        elif road.patches and road.patches[0].contains(wx, wy):
            zone = "patch"
        contacts.append(Contact(label, wx, wy, zone, sample.friction_multiplier))
    return Car(side, x, y, heading, tuple(contacts))


def grip_frames(data: dict) -> tuple[GripFrame, ...]:
    """Freeze the saved scenario before presenting a replacement result page."""
    inputs = data["inputs"]
    offsets = PlanarVehicleConfig(**inputs["vehicle_config"]).wheel_positions_m
    raw = inputs["environment"]["road"]
    if data["wheel_order"] != list(WHEEL_NAMES) or len(raw["patches"]) > 1:
        raise ValueError("Unsupported wheel order or road layout")
    patches = tuple(RectangularGripPatch(**p) for p in raw["patches"])
    domain = RoadDomain(**raw["valid_domain"]) if raw["valid_domain"] is not None else None
    road = PlanarRoad(**{**raw, "patches": patches, "valid_domain": domain})
    patch = patches[0] if patches else None
    boundary, extent = _box(domain), _box(patch)
    a, b = data["runs"]["A"], data["runs"]["B"]
    count = len(inputs["controls"]["A"])
    if a["times_s"] != b["times_s"] or any(
        len(run["states"]) != count + 1 or len(run["times_s"]) != count + 1
        or len(run["evaluations"]) != count for run in (a, b)
    ):
        raise ValueError("Inconsistent saved comparison clocks")
    frames = []
    for i, time in enumerate(a["times_s"]):
        final = i == count
        cars = (
            _car(a, "A", i, final, offsets, road),
            _car(b, "B", i, final, offsets, road),
        )
        frames.append(GripFrame(
            i, time, data["run_id"], road.base_friction_multiplier,
            extent, patch.friction_multiplier if patch else None, boundary, cars, final,
        ))
    return tuple(frames)
