"""Index grip changes at recorded interval starts of a verified comparison."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from math import isfinite

from .lab_grip import GripFrame


@dataclass(frozen=True, slots=True)
class Change:
    side: str
    wheel: str
    before: float
    after: float

    @property
    def direction(self) -> str:
        # Always chronological, even when the user steps back.
        return "up" if self.after > self.before else "down"


def change_line(change: Change) -> str:
    """Show the two original multipliers without rounding away small changes."""
    old = str(change.before).removesuffix(".0")
    new = str(change.after).removesuffix(".0")
    return f"{change.side} {change.wheel} · {change.direction} · {old}× → {new}×"


def _between(previous: GripFrame, current: GripFrame) -> tuple[Change, ...]:
    changes = []
    for a, b in zip(previous.cars, current.cars, strict=True):
        for old, new in zip(a.contacts, b.contacts, strict=True):
            if a.side != b.side or old.label != new.label:
                raise ValueError("Wheel order changed within the saved comparison")
            if old.grip is None or new.grip is None:
                raise ValueError("Missing grip at an interval start")
            # Outside the declared road, the base multiplier is a fallback.
            # Don't turn either end of such a gap into a grip event.
            if old.zone == "outside" or new.zone == "outside":
                continue
            if old.grip != new.grip:
                changes.append(Change(b.side, new.label, old.grip, new.grip))
    return tuple(changes)


class GripChanges:
    """One stop per changed sample, irrespective of how many tires changed."""

    def __init__(self, frames: tuple[GripFrame, ...]) -> None:
        self._last = len(frames) - 1
        if self._last < 1:
            raise ValueError("Missing comparison interval")
        self._groups: dict[int, tuple[Change, ...]] = {}
        for index, frame in enumerate(frames):
            if (
                frame.run_id != frames[0].run_id or frame.index != index
                or frame.final != (index == self._last) or not isfinite(frame.time_s)
                or (index > 0 and frame.time_s <= frames[index - 1].time_s)
            ):
                raise ValueError("Mismatched saved run or clock")
            # The initial reading has no predecessor. The last state has no
            # evaluation. Never interpolate or use rounded clock labels.
            if 0 < index < self._last:
                group = _between(frames[index - 1], frame)
                if group:
                    self._groups[index] = group
        self.indices = tuple(self._groups)

    def _check(self, index: int) -> None:
        if type(index) is not int or not 0 <= index <= self._last:
            raise ValueError("Select a recorded state boundary")

    def at(self, index: int) -> tuple[Change, ...]:
        self._check(index)
        return self._groups.get(index, ())

    def previous(self, index: int) -> int | None:
        self._check(index)
        left = bisect_left(self.indices, index)
        return self.indices[left - 1] if left else None

    def next(self, index: int) -> int | None:
        self._check(index)
        right = bisect_right(self.indices, index)
        return self.indices[right] if right < len(self.indices) else None
