"""Render one boundary of an already verified synthetic A/B comparison."""

from __future__ import annotations

from math import degrees

from lapsim.dynamics import WHEEL_NAMES


def cursor_text(data: dict, index: int) -> tuple[str, str]:
    """Bind the clock, wheel rows and identity to the same verified page.

    N control intervals have N + 1 states but only N recorded evaluations.
    Read by integer index rather than rounding or looking up a displayed time.
    """
    runs = data["runs"]
    controls = data["inputs"]["controls"]
    count = len(controls["A"])
    if type(index) is not int or not 0 <= index <= count:
        raise ValueError("Select a recorded state boundary.")
    if data["wheel_order"] != list(WHEEL_NAMES):
        raise ValueError("Unexpected wheel order.")
    time_s = runs["A"]["times_s"][index]
    if any(
        len(controls[side]) != count
        or len(run["evaluations"]) != count
        or len(run["states"]) != count + 1
        or len(run["times_s"]) != count + 1
        or run["times_s"][index] != time_s
        for side, run in (("A", runs["A"]), ("B", runs["B"]))
    ):
        raise ValueError("Mismatched comparison clocks or interval counts.")
    clock = f"Sample {index} / {count} · {time_s} s"
    lines = [f"Run ID: {data['run_id']}"]
    if index == count:
        lines.extend((
            "Final state only. No wheel forces or grip sample were saved here.",
            "Go back one sample to inspect the last interval start.",
            "",
        ))
        for side in ("A", "B"):
            state = runs[side]["states"][index]
            lines.append(
                f"{side}   X {state['x_m']:.7g} m   Y {state['y_m']:.7g} m"
                f"   yaw rate {degrees(state['yaw_rate_rad_s']):+.7g} °/s"
            )
        return clock + " · final state", "\n".join(lines)

    lines.append("Wheel frame · +x forward, +y left · slip is a ratio · cap limits combined force")
    lines.append(
        f"     {'Fx (N)':>12} {'Fy (N)':>12} {'Grip ×':>9} {'Cap (N)':>12}"
        f" {'Slip':>12} {'Drive (N·m)':>11}"
    )
    invalid = False
    for side in ("A", "B"):
        wheels = runs[side]["evaluations"][index]["wheels"]
        drive = controls[side][index]["drive_torques_nm"]
        for name, wheel, torque in zip(("FL", "FR", "RL", "RR"), wheels, drive, strict=True):
            outside = not wheel["road_valid"]
            invalid |= outside
            lines.append(
                f"{side} {name} {wheel['local_force_x_n']:+12.7g} {wheel['local_force_y_n']:+12.7g}"
                f" {wheel['road_friction_multiplier']:9.7g} {wheel['friction_limit_n']:12.7g}"
                f" {wheel['slip_ratio']:+12.7g} {torque:+11.7g}"
                + (" !" if outside else "")
            )
    if invalid:
        lines.append("! Contact outside the declared road domain at this sample.")
    return clock + " · interval start", "\n".join(lines)
