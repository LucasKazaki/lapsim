"""Persistence and integrity checks for independent-wheel A/B records."""

from __future__ import annotations

from concurrent.futures import CancelledError
from dataclasses import replace
from hashlib import sha256
from importlib.metadata import version as distribution_version
import json
from math import pi
from pathlib import Path
import platform
from typing import TypedDict

import pytest

from lapsim.dynamics import (
    PlanarControls,
    PlanarEnvironment,
    PlanarRoad,
    PlanarRun,
    PlanarState,
    PlanarVehicleConfig,
    RoadDomain,
    run_planar_dynamics,
)
from lapsim.experiments.dynamics_record import (
    DYNAMICS_RECORD_SCHEMA_VERSION,
    DynamicsComparisonRecord,
    capture_dynamics_comparison,
    default_dynamics_run_directory,
)


class _Inputs(TypedDict):
    config: PlanarVehicleConfig
    environment: PlanarEnvironment
    initial_state: PlanarState
    controls_a: tuple[PlanarControls, ...]
    controls_b: tuple[PlanarControls, ...]
    output_step_s: float
    run_a: PlanarRun
    run_b: PlanarRun
    equal_total_required: bool


def _example(
    *, road: PlanarRoad | None = None, config: PlanarVehicleConfig | None = None,
) -> _Inputs:
    config = config or PlanarVehicleConfig(
        mass_kg=300.0,
        yaw_inertia_kgm2=160.0,
        cg_to_front_axle_m=0.8,
        cg_to_rear_axle_m=0.8,
        front_track_m=1.2,
        rear_track_m=1.2,
        wheel_radius_m=0.2,
        wheel_inertia_kgm2=0.3,
        tire_mu=1.5,
        longitudinal_stiffness_n_per_slip=7_000.0,
        cornering_stiffness_n_per_rad=8_000.0,
    )
    environment = PlanarEnvironment(road=road or PlanarRoad())
    initial = PlanarState(u_mps=5.0, wheel_speeds_rad_s=(25.0,) * 4)
    controls_a = (PlanarControls(drive_torques_nm=(0.0, 0.0, 10.0, 10.0)),) * 2
    controls_b = (PlanarControls(drive_torques_nm=(0.0, 0.0, 8.0, 12.0)),) * 2
    step = 0.01
    run_a = run_planar_dynamics(config, initial, controls_a, step, environment=environment)
    run_b = run_planar_dynamics(config, initial, controls_b, step, environment=environment)
    return _Inputs(
        config=config, environment=environment, initial_state=initial,
        controls_a=controls_a, controls_b=controls_b, output_step_s=step,
        run_a=run_a, run_b=run_b, equal_total_required=True,
    )


def _write_rehashed(path: Path, payload: dict) -> None:
    contents = dict(payload)
    contents.pop("run_id", None)
    canonical = json.dumps(contents, sort_keys=True, separators=(",", ":"), allow_nan=False)
    contents["run_id"] = sha256(canonical.encode("utf-8")).hexdigest()
    path.write_text(json.dumps(contents, allow_nan=False), encoding="utf-8")


def test_record_is_deterministic_complete_and_round_trips(tmp_path: Path) -> None:
    example = _example()
    first = capture_dynamics_comparison(**example)
    second = capture_dynamics_comparison(**example)
    assert first.run_id == second.run_id
    payload = first.to_dict()
    assert payload["schema_version"] == DYNAMICS_RECORD_SCHEMA_VERSION
    assert payload["record_type"] == "four_wheel_ab_comparison"
    assert payload["inputs"]["vehicle_config"]["mass_kg"] == 300.0
    assert payload["inputs"]["environment"]["road"]["base_friction_multiplier"] == 1.0
    assert len(payload["inputs"]["controls"]["A"]) == 2
    assert payload["runs"]["A"]["times_s"] == [0.0, 0.01, 0.02]
    assert len(payload["runs"]["A"]["states"]) == 3
    assert len(payload["runs"]["A"]["evaluations"]) == 2
    assert len(payload["runs"]["B"]["evaluations"][0]["wheels"]) == 4
    assert payload["runs"]["B"]["evaluations"][0]["wheels"][0]["road_valid"]
    assert payload["runs"]["A"]["max_abs_equation_residuals"]["mechanical_power_w"] < 1e-8
    assert payload["validity"]["both_runs_within_declared_road_domain"]
    assert payload["runtime"]["python"]["version"] == platform.python_version()
    for package in ("numpy", "scipy", "matplotlib"):
        assert payload["runtime"]["dependencies"][package] == distribution_version(package)
    saved = first.save(tmp_path / "run.json")
    assert DynamicsComparisonRecord.load(saved).to_dict() == payload
    assert not list(tmp_path.glob("*.tmp"))


def test_equal_total_and_alignment_are_checked() -> None:
    example = _example()
    bad_commands = list(example["controls_b"])
    bad_commands[1] = replace(bad_commands[1], drive_torques_nm=(0.0, 0.0, 8.0, 13.0))
    with pytest.raises(ValueError, match="equal total wheel torque"):
        changed = example.copy()
        changed["controls_b"] = tuple(bad_commands)
        capture_dynamics_comparison(**changed)
    with pytest.raises(ValueError, match="aligned"):
        changed = example.copy()
        changed["initial_state"] = PlanarState()
        capture_dynamics_comparison(**changed)


def test_outside_road_domain_remains_visible_and_unvalidated() -> None:
    narrow_road = PlanarRoad(valid_domain=RoadDomain(-0.5, 0.5, -0.5, 0.5))
    record = capture_dynamics_comparison(**_example(road=narrow_road))
    payload = record.to_dict()
    assert not payload["validity"]["both_runs_within_declared_road_domain"]
    assert payload["runs"]["A"]["invalid_road_queries"] > 0
    assert not payload["runs"]["A"]["evaluations"][0]["road_valid"]
    assert not payload["runs"]["A"]["evaluations"][0]["wheels"][0]["road_valid"]


def test_capture_rejects_outputs_from_different_inputs_and_false_road_summary() -> None:
    example = _example()
    with pytest.raises(ValueError, match="disagrees with its frozen inputs"):
        changed = example.copy()
        changed["environment"] = PlanarEnvironment(drag_area_m2=10.0)
        capture_dynamics_comparison(**changed)
    changed_controls = (
        replace(example["controls_a"][0], drive_torques_nm=(0.0, 0.0, 11.0, 9.0)),
        example["controls_a"][1],
    )
    with pytest.raises(ValueError, match="disagrees with its frozen inputs"):
        changed = example.copy()
        changed["controls_a"] = changed_controls
        capture_dynamics_comparison(**changed)
    outside = _example(road=PlanarRoad(
        valid_domain=RoadDomain(-0.5, 0.5, -0.5, 0.5),
    ))
    assert outside["run_a"].invalid_road_queries > 0
    forged_run = replace(outside["run_a"], road_valid=True, invalid_road_queries=0)
    with pytest.raises(ValueError, match="omits invalid road queries"):
        changed = outside.copy()
        changed["run_a"] = forged_run
        capture_dynamics_comparison(**changed)


def test_rk_stage_only_road_violation_cannot_be_marked_valid(tmp_path: Path) -> None:
    config = replace(_example()["config"], tire_mu=1e-9)
    environment = PlanarEnvironment(
        road=PlanarRoad(valid_domain=RoadDomain(-0.9, 0.9, -0.7, 0.7)),
    )
    initial = PlanarState(yaw_rate_rad_s=2 * pi / 0.01)
    controls = (PlanarControls(),)
    run = run_planar_dynamics(
        config, initial, controls, 0.01, environment=environment,
    )
    assert run.evaluations[0].road_valid
    assert not run.road_valid
    inputs = _Inputs(
        config=config, environment=environment, initial_state=initial,
        controls_a=controls, controls_b=controls, output_step_s=0.01,
        run_a=run, run_b=run, equal_total_required=True,
    )
    record = capture_dynamics_comparison(**inputs)
    forged_run = replace(run, road_valid=True, invalid_road_queries=0)
    with pytest.raises(ValueError, match="deterministic replay"):
        changed = inputs.copy()
        changed["run_a"] = forged_run
        capture_dynamics_comparison(**changed)
    payload = record.to_dict()
    for label in ("A", "B"):
        payload["runs"][label]["road_valid"] = True
        payload["runs"][label]["invalid_road_queries"] = 0
    payload["validity"]["both_runs_within_declared_road_domain"] = True
    path = tmp_path / "forged.json"
    _write_rehashed(path, payload)
    with pytest.raises(ValueError, match="deterministic replay"):
        DynamicsComparisonRecord.load(path)


def test_load_detects_tampering_and_inconsistent_rehashed_payload(tmp_path: Path) -> None:
    record = capture_dynamics_comparison(**_example())
    path = record.save(tmp_path / "run.json")
    contents = json.loads(path.read_text(encoding="utf-8"))
    contents["runs"]["A"]["states"][1]["x_m"] += 1.0
    path.write_text(json.dumps(contents), encoding="utf-8")
    with pytest.raises(ValueError, match="content hash"):
        DynamicsComparisonRecord.load(path)
    contents = record.to_dict()
    contents["runs"]["B"]["times_s"][1] = 1.0
    _write_rehashed(path, contents)
    with pytest.raises(ValueError, match="inconsistent times"):
        DynamicsComparisonRecord.load(path)
    contents = record.to_dict()
    contents["runs"]["A"]["evaluations"][0]["total_body_force_x_n"] += 1.0
    _write_rehashed(path, contents)
    with pytest.raises(ValueError, match="disagrees with inputs|residuals disagree"):
        DynamicsComparisonRecord.load(path)
    contents = record.to_dict()
    contents["inputs"]["controls"]["B"][0]["drive_torques_nm"][3] += 1.0
    _write_rehashed(path, contents)
    with pytest.raises(ValueError, match="unequal A/B torque"):
        DynamicsComparisonRecord.load(path)
    contents = record.to_dict()
    contents["inputs"]["environment"]["drag_area_m2"] = 10.0
    _write_rehashed(path, contents)
    with pytest.raises(ValueError, match="disagrees with inputs"):
        DynamicsComparisonRecord.load(path)


def test_default_storage_is_outside_checkout() -> None:
    destination = default_dynamics_run_directory()
    assert destination.parts[-2:] == ("LapSim", "dynamics_runs")


@pytest.fixture
def local_lab(tmp_path, monkeypatch):
    from lapsim.ui import lab_replay

    monkeypatch.setattr(lab_replay, "default_dynamics_run_directory", lambda: tmp_path)
    record = capture_dynamics_comparison(**_example())
    path = record.save(tmp_path / f"{record.run_id}.json")
    return lab_replay.verify_lab_record, record.to_dict(), path


def _save_modified(path, payload):
    other = path.with_name("modified.json")
    _write_rehashed(other, payload)
    rid = json.loads(other.read_bytes())["run_id"]
    other.rename(path.with_name(f"{rid}.json"))
    return rid


def test_lab_reopens_ten_second_boundary_without_clipping_step_count(local_lab, monkeypatch):
    from lapsim.ui import dynamics_lab, lab_replay

    verify, _, path = local_lab
    monkeypatch.setattr(dynamics_lab, "default_dynamics_run_directory", lambda: path.parent)
    config = replace(_example()["config"], longitudinal_stiffness_n_per_slip=200.0,
                     maximum_integration_step_s=0.01)
    coast = (0.0, 0.0, 0.0, 0.0)
    settings = dynamics_lab.ManeuverSettings(
        config, 5.0, 0.0, 10.0, 10.0 / 147, coast, coast,
    )
    assert settings.step_count == 147 and settings.step_count * settings.output_step_s > 10.0
    _, _, rid, error = dynamics_lab.DynamicsLab._compare_and_save(settings)
    assert error is None and rid is not None
    _, original = verify(rid)
    assert original["runs"]["B"]["times_s"][-1] == 147 * settings.output_step_s
    # A longer clock outside the writer's ratio tolerance and a whole
    # extra interval must both fail before either numerical replay.
    for step in (settings.output_step_s + 1e-9, 10.0 / 146):
        original["inputs"]["output_step_s"] = step
        for run in original["runs"].values():
            run["times_s"] = [i * step for i in range(148)]
        with pytest.raises(ValueError):
            lab_replay._check_inputs(original)


def test_lab_reopens_exact_snapshot_with_one_replay_per_side(local_lab, monkeypatch):
    from lapsim.experiments import dynamics_record

    verify, payload, path = local_lab
    before = path.read_bytes(), path.stat().st_mtime_ns
    calls = []

    def count_run(config, initial, controls, step, **kwargs):
        calls.append(tuple(tuple(control.drive_torques_nm) for control in controls))
        return run_planar_dynamics(config, initial, controls, step, **kwargs)

    monkeypatch.setattr(dynamics_record, "run_planar_dynamics", count_run)
    report, reopened = verify(path.stem)
    assert reopened == payload
    assert calls == [tuple(tuple(c["drive_torques_nm"]) for c in payload["inputs"]["controls"][side])
                     for side in ("A", "B")]
    assert report.startswith(f"Four-wheel replay verified\nRun ID: {path.stem}\n")
    assert f"File SHA-256: {sha256(before[0]).hexdigest()}" in report
    assert "2 intervals · 3 states per run" in report
    assert "Step: 0.010000 s · Duration: 0.020000 s" in report
    assert "B − A:" in report and "°/s" in report
    assert "Road: no domain boundary declared" in report
    assert "Synthetic model only" in report and "Provenance:" in report
    assert list(path.parent.iterdir()) == [path]
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before


@pytest.mark.parametrize("stop", [
    ("A", 0), ("A", 1), ("A", 2), ("B", 0), ("B", 1), ("B", 2),
])
def test_lab_cancel_at_real_replay_boundary_and_retry(local_lab, monkeypatch, stop):
    from lapsim.dynamics import planar
    from lapsim.ui import lab_replay

    verify, _, path = local_lab
    original = path.read_bytes(), path.stat().st_mtime_ns
    ordinary = verify(path.stem)
    step, report = planar._step_planar_with_status, lab_replay._report
    holds = 0
    reports = []

    def counted_step(*args, **kwargs):
        nonlocal holds
        result = step(*args, **kwargs)
        holds += 1
        return result

    def counted_report(*args, **kwargs):
        reports.append(holds)
        return report(*args, **kwargs)

    monkeypatch.setattr(planar, "_step_planar_with_status", counted_step)
    monkeypatch.setattr(lab_replay, "_report", counted_report)
    expected = [
        (label, done, 2, start + done)
        for label, start in (("A", 0), ("B", 2)) for done in range(3)
    ]
    seen = []
    cancelled = CancelledError()

    def observe(label, done, total):
        seen.append((label, done, total, holds))
        if (label, done) == stop:
            raise cancelled

    with pytest.raises(CancelledError) as caught:
        verify(path.stem, progress=observe)
    assert caught.value is cancelled
    cutoff = next(i for i, row in enumerate(expected) if row[:2] == stop)
    assert seen == expected[:cutoff + 1]
    assert holds == expected[cutoff][3] and not reports
    assert (path.read_bytes(), path.stat().st_mtime_ns) == original

    holds = 0
    seen.clear()
    stop = None
    assert verify(path.stem, progress=observe) == ordinary
    assert seen == expected and reports == [4]
    assert (path.read_bytes(), path.stat().st_mtime_ns) == original
    assert list(path.parent.iterdir()) == [path]


@pytest.mark.parametrize("change", ["clear", "append"])
def test_planar_progress_keeps_the_approved_controls(change):
    inputs = _example()
    controls = list(inputs["controls_a"])
    seen = []

    def observe(completed, total):
        seen.append((completed, total))
        if completed == 0:
            if change == "clear":
                controls.clear()
            else:
                controls.append(PlanarControls())

    actual = run_planar_dynamics(
        inputs["config"], inputs["initial_state"], controls, inputs["output_step_s"],
        environment=inputs["environment"], progress=observe,
    )
    assert actual == inputs["run_a"]
    assert seen == [(0, 2), (1, 2), (2, 2)]


def test_lab_progress_is_not_acceptance(local_lab):
    verify, payload, path = local_lab
    seen = []

    def observe(label, done, total):
        seen.append((label, done, total))

    # Even side B is checked for incompatible inputs before any integration.
    payload["inputs"]["controls"]["B"][1]["external_force_x_n"] = 1.0
    with pytest.raises(ValueError, match="Incompatible"):
        verify(_save_modified(path, payload), progress=observe)
    assert not seen

    # Reporting the last integrated hold cannot authorize a stale final state.
    payload["inputs"]["controls"]["B"][1]["external_force_x_n"] = 0.0
    payload["runs"]["B"]["states"][-1]["x_m"] += 0.5
    with pytest.raises(ValueError, match="numerical replay failed"):
        verify(_save_modified(path, payload), progress=observe)
    assert seen[-1] == ("B", 2, 2)


def test_lab_road_warning_withholds_delta(local_lab):
    from lapsim.ui.lab_cursor import cursor_text

    verify, _, path = local_lab
    invalid = capture_dynamics_comparison(**_example(
        road=PlanarRoad(valid_domain=RoadDomain(-0.5, 0.5, -0.5, 0.5)),
    ))
    invalid.save(path.with_name(f"{invalid.run_id}.json"))
    report, record = verify(invalid.run_id)
    assert record == invalid.to_dict()
    assert "INVALID ROAD DOMAIN · A/B ranking withheld" in report
    assert "B − A:" not in report
    _, details = cursor_text(record, 0)
    assert details.count(" !") == 8 and "! Contact outside" in details


def test_lab_legacy_defaults_only_for_consistently_older_records(local_lab):
    from lapsim.ui.lab_cursor import cursor_text

    verify, payload, path = local_lab
    _, current = verify(path.stem)
    for side in ("A", "B"):
        for control in payload["inputs"]["controls"][side]:
            del control["wheel_radii_m"]
        for evaluation in payload["runs"][side]["evaluations"]:
            del evaluation["axle_constraint_reactions_nm"]
    rid = _save_modified(path, payload)
    report, saved = verify(rid)
    assert "Legacy" in report and saved == payload | {"run_id": rid}
    for i in (0, 1, 2):
        clock, table = cursor_text(saved, i)
        original_clock, original_table = cursor_text(current, i)
        assert clock == original_clock
        assert table.splitlines()[1:] == original_table.splitlines()[1:]
    payload["inputs"]["controls"]["B"][1]["wheel_radii_m"] = None
    with pytest.raises(ValueError, match="Incompatible"):
        verify(_save_modified(path, payload))


@pytest.mark.parametrize("fault", (
    "id", "path", "missing", "duplicate", "digest", "mode", "wheel_order", "clock",
    "duration", "substeps", "shifted", "boolean", "varying", "external", "patches",
    "alignment", "incomplete", "assumptions", "nonfinite",
))
def test_lab_invalid_input_stops_before_solver(local_lab, monkeypatch, fault):
    from lapsim.experiments import dynamics_record

    verify, payload, path = local_lab
    monkeypatch.setattr(dynamics_record, "run_planar_dynamics", lambda *a, **k: pytest.fail("replayed"))
    rid = path.stem
    inputs = payload["inputs"]
    if fault == "id":
        rid = rid.upper()
    elif fault == "path":
        rid = "../" + rid
    elif fault == "missing":
        rid = "0" * 64
    elif fault == "duplicate":
        path.write_bytes(b'{"schema_version":1,' + path.read_bytes()[1:])
    elif fault == "digest":
        path.write_bytes(path.read_bytes().replace(b'"mass_kg": 300.0', b'"mass_kg": 303.0'))
    else:
        if fault == "alignment":
            payload["alignment"] = "end-of-step force evaluations"
        elif fault == "incomplete":
            del inputs["vehicle_config"]["gravity_mps2"]
        elif fault == "assumptions":
            payload["validity"]["limitations"] = []
        elif fault == "nonfinite":
            inputs["environment"]["wind_world_x_mps"] = 10**400
        elif fault == "mode":
            payload["simulation_mode"] = "other"
        elif fault == "wheel_order":
            payload["wheel_order"].reverse()
        elif fault == "clock":
            inputs["output_step_s"] = 0.001
        elif fault == "duration":
            inputs["controls"]["A"] *= 1001
        elif fault == "substeps":
            inputs["vehicle_config"]["maximum_integration_step_s"] = 1e-9
        elif fault == "shifted":
            payload["runs"]["B"]["times_s"][1] += 1e-15
        elif fault == "boolean":
            inputs["equal_total_required"] = 1
        elif fault == "varying":
            inputs["controls"]["B"][1]["drive_torques_nm"][2:] = [7.0, 13.0]
        elif fault == "external":
            inputs["controls"]["B"][0]["external_force_x_n"] = 1.0
        elif fault == "patches":
            inputs["environment"]["road"]["patches"] = [{}, {}]
        rid = _save_modified(path, payload)
    with pytest.raises(ValueError):
        verify(rid)


@pytest.mark.parametrize("fault", ("state", "residual", "road"))
def test_lab_rejects_rehashed_numerical_disagreement(local_lab, fault):
    verify, payload, path = local_lab
    run = payload["runs"]["B"]
    if fault == "state":
        run["states"][-1]["x_m"] += 0.25
    elif fault == "residual":
        run["equation_residuals"]["mechanical_power_w"][0] = 1.0
        run["max_abs_equation_residuals"]["mechanical_power_w"] = 1.0
    else:
        run["road_valid"] = False
        run["invalid_road_queries"] = 1
        payload["validity"]["both_runs_within_declared_road_domain"] = False
    with pytest.raises(ValueError, match="numerical replay failed"):
        verify(_save_modified(path, payload))


def test_lab_rejects_change_during_replay(local_lab, monkeypatch):
    from lapsim.experiments import dynamics_record

    verify, _, path = local_lab
    validate = dynamics_record._validate_serialized_payload

    def changed(payload):
        validate(payload)
        path.write_bytes(path.read_bytes() + b" ")

    monkeypatch.setattr(dynamics_record, "_validate_serialized_payload", changed)
    with pytest.raises(ValueError, match="changed during verification"):
        verify(path.stem)


def test_lab_rejects_hard_link_without_touching_source(local_lab):
    verify, _, path = local_lab
    original = path.read_bytes()
    path.with_name("second.json").hardlink_to(path)
    with pytest.raises(ValueError, match="missing or damaged"):
        verify(path.stem)
    assert path.read_bytes() == original


def test_cursor_uses_own_scenario_and_wheel_at_interval_start(local_lab):
    from lapsim.ui.lab_cursor import cursor_text

    verify, _, path = local_lab
    _, saved = verify(path.stem)
    clock, details = cursor_text(saved, 1)
    assert clock == "Sample 1 / 2 · 0.01 s · interval start"
    identity, axes, header, *rows = details.splitlines()
    assert identity == "Run ID: " + path.stem
    assert "+x forward, +y left" in axes and "slip is a ratio" in axes
    assert " ".join(header.split()) == "Fx (N) Fy (N) Grip × Cap (N) Slip Drive (N·m)"
    assert len(rows) == 8
    for i, line in enumerate(rows):
        side, label, fx, fy, grip, cap, slip, drive = line.split()
        assert side == "AAAABBBB"[i] and label == ("FL", "FR", "RL", "RR")[i % 4]
        wheel = saved["runs"][side]["evaluations"][1]["wheels"][i % 4]
        assert fx == format(wheel["local_force_x_n"], "+.7g")
        assert fy == format(wheel["local_force_y_n"], "+.7g")
        assert slip == format(wheel["slip_ratio"], "+.7g")
        assert float(grip) == 1 and float(cap) == pytest.approx(300 * 9.80665 * 1.5 / 4)
        assert float(drive) == (0, 0, 10, 10, 0, 0, 8, 12)[i]
    assert rows[2].split()[2] != rows[6].split()[2]
    assert cursor_text(saved, 0)[1] != details
    assert cursor_text(saved, 1)[1] == details


def test_cursor_final_state_has_no_wheel_sample(local_lab):
    from lapsim.ui.lab_cursor import cursor_text

    verify, _, path = local_lab
    _, saved = verify(path.stem)
    clock, details = cursor_text(saved, 2)
    assert clock == "Sample 2 / 2 · 0.02 s · final state"
    assert "Final state only" in details and "Fx (N)" not in details and "Grip ×" not in details
    for side in ("A", "B"):
        state = saved["runs"][side]["states"][-1]
        assert f"{side}   X {state['x_m']:.7g} m   Y {state['y_m']:.7g} m" in details


def test_cursor_rejects_wrong_index_clock_and_order(local_lab):
    from math import nextafter

    from lapsim.ui.lab_cursor import cursor_text

    verify, _, path = local_lab
    _, saved = verify(path.stem)
    for index in (-1, 3, True):
        with pytest.raises(ValueError, match="boundary"):
            cursor_text(saved, index)
    saved["runs"]["B"]["times_s"][1] = nextafter(0.01, 0.0)
    with pytest.raises(ValueError, match="clocks"):
        cursor_text(saved, 1)
    saved["wheel_order"].reverse()
    with pytest.raises(ValueError, match="order"):
        cursor_text(saved, 0)


def test_grip_map_inclusive_edges_and_source_wheel_identity(local_lab):
    from math import nextafter

    from lapsim.dynamics import RectangularGripPatch
    from lapsim.ui.lab_grip import grip_frames

    verify, _, path = local_lab
    for end, zone in ((0.8, "patch"), (nextafter(0.8, 0), "base")):
        # Same material ID and multiplier. Only the geometry identifies this patch.
        road = PlanarRoad(patches=(
            RectangularGripPatch(-0.1, end, -0.6, 0.0, 1.0, "reference_pavement"),
        ))
        record = capture_dynamics_comparison(**_example(road=road))
        record.save(path.with_name(f"{record.run_id}.json"))
        _, saved = verify(record.run_id)
        first, later, last = grip_frames(saved)
        assert first.run_id == record.run_id
        assert first.index == 0 and first.time_s == 0
        assert first.patch is not None and first.patch.xmax == end
        assert first.multiplier == first.base == 1.0
        for car in first.cars:
            assert [w.label for w in car.contacts] == ["FL", "FR", "RL", "RR"]
            assert [(w.x, w.y) for w in car.contacts] == [
                (0.8, 0.6), (0.8, -0.6), (-0.8, 0.6), (-0.8, -0.6),
            ]
            assert [w.zone for w in car.contacts] == ["base", zone, "base", "base"]
        assert all(w.zone == "base" for car in later.cars for w in car.contacts)
        assert last.final and last.time_s == 0.02
        assert all(w.zone == "final" and w.grip is None for c in last.cars for w in c.contacts)


def test_grip_map_domain_overrides_patch_and_preserves_zero(local_lab):
    from lapsim.dynamics import RectangularGripPatch
    from lapsim.ui.lab_grip import grip_frames

    verify, _, path = local_lab
    road = PlanarRoad(
        base_friction_multiplier=0.9,
        patches=(RectangularGripPatch(-1, 1, -1, 1, 0.0),),
        valid_domain=RoadDomain(-1, 1, 0, 1),
    )
    record = capture_dynamics_comparison(**_example(road=road))
    record.save(path.with_name(f"{record.run_id}.json"))
    report, saved = verify(record.run_id)
    first = grip_frames(saved)[0]
    assert "ranking withheld" in report and first.domain is not None
    for car in first.cars:
        assert [(w.zone, w.grip) for w in car.contacts] == [
            ("patch", 0.0), ("outside", 0.9), ("patch", 0.0), ("outside", 0.9),
        ]


def test_grip_map_final_uses_each_pose_and_axle_geometry(local_lab):
    from lapsim.ui.lab_grip import grip_frames

    verify, _, path = local_lab
    config = replace(
        _example()["config"], cg_to_front_axle_m=1.1, cg_to_rear_axle_m=0.7,
        front_track_m=1.4, rear_track_m=1.0,
    )
    record = capture_dynamics_comparison(**_example(config=config))
    record.save(path.with_name(f"{record.run_id}.json"))
    _, saved = verify(record.run_id)
    # Isolate the final-state transform with two hand-computable quarter turns.
    for side, angle in (("A", pi / 2), ("B", -pi / 2)):
        saved["runs"][side]["states"][-1].update(x_m=3.0, y_m=4.0, heading_rad=angle)
    last = grip_frames(saved)[-1]
    assert last.patch is None and last.domain is None and last.multiplier is None
    for car, direction in zip(last.cars, (1, -1), strict=True):
        assert car.heading == direction * pi / 2
        for wheel, (dx, dy) in zip(car.contacts, (
            (-0.7, 1.1), (0.7, 1.1), (-0.5, -0.7), (0.5, -0.7),
        ), strict=True):
            assert wheel.x == pytest.approx(3.0 + direction * dx)
            assert wheel.y == pytest.approx(4.0 + direction * dy)


@pytest.mark.parametrize("field", ["world_contact_x_m", "road_valid", "road_material_id"])
def test_grip_map_refuses_mismatched_evidence(local_lab, field):
    from lapsim.ui.lab_grip import grip_frames

    verify, _, path = local_lab
    _, saved = verify(path.stem)
    wheel = saved["runs"]["B"]["evaluations"][1]["wheels"][3]
    wheel[field] = {"world_contact_x_m": 15.0, "road_valid": False, "road_material_id": "X"}[field]
    with pytest.raises(ValueError, match="contact"):
        grip_frames(saved)


def test_grip_map_clip_does_not_invent_edges(local_lab):
    from lapsim.ui.lab_grip import Box, grip_frames
    from lapsim.ui.lab_grip_view import _clip

    verify, _, path = local_lab
    _, saved = verify(path.stem)
    car = grip_frames(saved)[0].cars[0]
    # The driver can configure a patch much larger than the camera.
    fill, edges = _clip(Box(-100, 100, -100, 100), car, 95, 43.0)
    assert fill == (1, 22, 189, 152) and not edges
    fill, edges = _clip(Box(100, 101, -1, 0), car, 95, 43.0)
    assert fill is None and not edges
    fill, edges = _clip(Box(-100, 1, -1, 0), car, 95, 43.0)
    assert fill == (1, 87, 138, 130)
    assert set(edges) == {"xmax", "ymin", "ymax"}


def _two_step_map(local_lab, road):
    from lapsim.ui.lab_grip import grip_frames

    verify, _, path = local_lab
    record = capture_dynamics_comparison(**_example(road=road))
    record.save(path.with_name(f"{record.run_id}.json"))
    return grip_frames(verify(record.run_id)[1])


def test_grip_jump_groups_simultaneous_changes_and_keeps_final_state(local_lab):
    from lapsim.dynamics import RectangularGripPatch
    from lapsim.ui.lab_grip_changes import GripChanges, change_line

    # Both front wheels start on the inclusive edge, then exit together.
    road = PlanarRoad(patches=(RectangularGripPatch(-0.1, 0.8, -1, 1, 0.0),))
    frames = _two_step_map(local_lab, road)
    changes = GripChanges(frames)
    assert changes.indices == (1,)
    assert changes.previous(0) is None and changes.next(0) == 1
    assert changes.previous(1) is None and changes.next(1) is None
    assert changes.previous(2) == 1 and changes.next(2) is None
    assert changes.at(0) == changes.at(2) == ()
    assert [change_line(c) for c in changes.at(1)] == [
        "A FL · up · 0× → 1×", "A FR · up · 0× → 1×",
        "B FL · up · 0× → 1×", "B FR · up · 0× → 1×",
    ]
    assert frames[1].time_s == 0.01 and frames[2].final


def test_grip_jump_detects_one_ulp_only_on_the_wheel_that_changed(local_lab):
    from math import nextafter

    from lapsim.dynamics import RectangularGripPatch
    from lapsim.ui.lab_grip_changes import GripChanges, change_line

    value = nextafter(1.0, 0)
    road = PlanarRoad(patches=(RectangularGripPatch(0.81, 1.0, -1, 0, value),))
    changes = GripChanges(_two_step_map(local_lab, road))
    assert [change_line(c) for c in changes.at(1)] == [
        f"{side} FR · down · 1× → {value}×" for side in ("A", "B")
    ]


def test_grip_jump_skips_new_material_with_equal_grip(local_lab):
    from lapsim.dynamics import RectangularGripPatch
    from lapsim.ui.lab_grip_changes import GripChanges

    road = PlanarRoad(patches=(RectangularGripPatch(0.81, 1, -1, 0, 1.0),))
    frames = _two_step_map(local_lab, road)
    assert [f.cars[0].contacts[1].zone for f in frames] == ["base", "patch", "final"]
    changes = GripChanges(frames)
    assert not changes.indices
    for i in range(3):
        assert changes.previous(i) is None and changes.next(i) is None


def test_grip_jump_excludes_domain_fallback_in_either_direction(local_lab):
    from lapsim.dynamics import RectangularGripPatch
    from lapsim.ui.lab_grip_changes import GripChanges

    road = PlanarRoad(
        patches=(RectangularGripPatch(-1, 1, -1, 1, 0.4),),
        valid_domain=RoadDomain(-0.79, 0.81, -1, 1),
    )
    frames = _two_step_map(local_lab, road)
    assert [c.zone for c in frames[0].cars[0].contacts] == ["patch", "patch", "outside", "outside"]
    assert [c.zone for c in frames[1].cars[0].contacts] == ["outside", "outside", "patch", "patch"]
    assert not GripChanges(frames).indices


def test_grip_jump_search_does_not_wrap_or_interpolate(local_lab):
    from lapsim.ui.lab_grip import grip_frames
    from lapsim.ui.lab_grip_changes import GripChanges

    verify, _, path = local_lab
    start, _, end = grip_frames(verify(path.stem)[1])
    # B changes alone at two nonadjacent indices. Leave A unchanged.
    a, b = start.cars
    rr = replace(b.contacts[-1], grip=0.8, zone="patch")
    b_low = replace(b, contacts=(*b.contacts[:-1], rr))
    frames = tuple(
        replace(start, index=i, time_s=i * 0.01, cars=(a, b_low if 2 <= i < 6 else b))
        for i in range(7)
    ) + (replace(end, index=7, time_s=0.07),)
    changes = GripChanges(frames)
    assert changes.indices == (2, 6)
    assert changes.next(2) == changes.next(5) == 6
    assert changes.previous(6) == changes.previous(3) == 2
    assert changes.previous(7) == 6 and changes.at(7) == ()
    assert [(c.side, c.wheel, c.direction) for i in (2, 6) for c in changes.at(i)] == [
        ("B", "RR", "down"), ("B", "RR", "up"),
    ]
    for i in (-1, 8, True):
        with pytest.raises(ValueError):
            changes.next(i)


def test_grip_jump_rejects_mixed_identity_or_ambiguous_clock(local_lab):
    from lapsim.ui.lab_grip import grip_frames
    from lapsim.ui.lab_grip_changes import GripChanges

    verify, _, path = local_lab
    start, second, terminal = grip_frames(verify(path.stem)[1])
    for bad in (replace(second, time_s=0), replace(second, time_s=float("nan")),
                replace(second, run_id="other"), replace(second, index=2)):
        with pytest.raises(ValueError):
            GripChanges((start, bad, terminal))


def test_recent_picker_uses_metadata_order_and_fifty_newest_names(tmp_path):
    import os
    from lapsim.ui.lab_history import _recent_runs

    assert _recent_runs(tmp_path) == []
    names = [f"{i:064x}" for i in range(57)]
    # Same stamp for the last 56 names. The oldest ID was modified last.
    for i, name in enumerate(names):
        path = tmp_path / f"{name}.json"
        path.write_bytes(b"not verified until selection")
        os.utime(path, (1700000000, 1700000100 if i == 0 else 1700000000))
    ranked = _recent_runs(tmp_path)
    assert [rid for _, rid in ranked] == [names[0], *names[:7:-1]]
    assert ranked[0][0] > ranked[1][0] == ranked[-1][0]


def test_recent_picker_excludes_ineligible_names_and_aliases(local_lab):
    from lapsim.ui.lab_history import _recent_runs

    verify, _, path = local_lab
    original = path.read_bytes(), path.stat().st_mtime_ns
    path.with_name("temp.json").write_bytes(b"")
    path.with_name("a" * 64 + ".txt").write_text("ignored")
    path.with_name("b" * 64 + ".json").mkdir()
    extra = path.with_name("c" * 64 + ".json")
    extra.write_bytes(b"")
    path.with_name("d" * 64 + ".json").hardlink_to(extra)
    assert _recent_runs(path.parent) == [(original[1], path.stem)]
    assert verify(path.stem)[1]["run_id"] == path.stem
    assert (path.read_bytes(), path.stat().st_mtime_ns) == original

def test_new_comparison_preserves_source_and_assigns_fresh_ids(local_lab, monkeypatch):
    from lapsim.experiments import dynamics_record
    from lapsim.ui import dynamics_lab
    from uuid import UUID

    verify, source, path = local_lab
    parent = path.stem
    before = path.read_bytes(), path.stat().st_mtime_ns
    assert "derived_from" not in source
    assert capture_dynamics_comparison(**_example()).run_id == parent
    monkeypatch.setattr(dynamics_lab, "default_dynamics_run_directory", lambda: path.parent)
    settings = dynamics_lab.ManeuverSettings(
        _example()["config"], 5.0, 0.0, 0.02, 0.01,
        (0.0, 0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 0.0),
    )
    children = []
    for _ in range(2):
        _, _, rid, error = dynamics_lab.DynamicsLab._compare_and_save(settings, parent)
        assert error is None and rid and rid != parent
        report, data = verify(rid)
        assert f"Settings copied from: {parent}" in report
        assert data == DynamicsComparisonRecord.load(path.with_name(rid + ".json")).to_dict()
        link = data.pop("derived_from")
        assert link["run_id"] == parent and UUID(link["comparison_id"]).version == 4
        children.append((data.pop("run_id"), link["comparison_id"], data))
    first, second = children
    assert first[0] != second[0] and first[1] != second[1] and first[2] == second[2]

    # Simulate an occupied destination by fixing the nonce. No rewrite even
    # when the existing file has the expected content.
    occupied = path.with_name(first[0] + ".json")
    signature = occupied.read_bytes(), occupied.stat().st_mtime_ns, occupied.stat().st_ino
    monkeypatch.setattr(dynamics_record, "uuid4", lambda: UUID(first[1]))
    *_, rid, error = dynamics_lab.DynamicsLab._compare_and_save(settings, parent)
    assert rid is None and isinstance(error, FileExistsError)
    assert signature == (occupied.read_bytes(), occupied.stat().st_mtime_ns, occupied.stat().st_ino)
    assert before == (path.read_bytes(), path.stat().st_mtime_ns)
    assert len(list(path.parent.iterdir())) == 3


@pytest.mark.parametrize("lineage", [
    None, {}, {"run_id": "a" * 64, "comparison_id": "0" * 32},
    {"run_id": "A" * 64, "comparison_id": "a" * 12 + "40008000" + "f" * 12},
    {"run_id": "a" * 64, "comparison_id": "a" * 12 + "40008000" + "f" * 12, "path": "extra"},
])
def test_derived_comparison_rejects_resealed_invalid_lineage(local_lab, lineage):
    verify, source, path = local_lab
    source["derived_from"] = lineage
    rid = _save_modified(path, source)
    with pytest.raises(ValueError, match="lineage"):
        DynamicsComparisonRecord.load(path.with_name(rid + ".json"))
    with pytest.raises(ValueError):
        verify(rid)


def test_duplicate_lineage_keys_cannot_disagree_between_readers(local_lab):
    verify, _, path = local_lab
    record = capture_dynamics_comparison(**_example(), source_run_id=path.stem)
    target = record.save(path.with_name(record.run_id + ".json"))
    raw = target.read_text(encoding="utf-8")
    target.write_text(raw.replace('"derived_from":', '"derived_from": {}, "derived_from":'), encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate"):
        DynamicsComparisonRecord.load(target)
    with pytest.raises(ValueError):
        verify(record.run_id)


def test_internal_stages_match_detailed_evaluations_and_retain_road_queries(monkeypatch):
    from lapsim.dynamics import planar

    road = PlanarRoad(valid_domain=RoadDomain(-2.0, 0.86, -2.0, 2.0))
    data = _example(road=road)
    evaluate = planar._evaluate
    stages = []
    outputs = []

    def compare(*args, environment, stage_only):
        result = evaluate(*args, environment=environment, stage_only=stage_only)
        if stage_only:
            detailed = evaluate(*args, environment=environment, stage_only=False)
            assert isinstance(result, planar._IntegrationStage)
            assert result.derivative == detailed.derivative
            assert result.invalid_road_queries == detailed.invalid_road_queries
            stages.append(result.invalid_road_queries)
        else:
            outputs.append(result)
        return result

    monkeypatch.setattr(planar, "_evaluate", compare)
    run = run_planar_dynamics(
        data["config"], data["initial_state"], data["controls_a"],
        data["output_step_s"], environment=data["environment"],
    )
    assert run == data["run_a"]
    assert tuple(outputs) == run.evaluations and len(outputs) == 2
    assert all(e.road_valid and len(e.wheels) == 4 for e in outputs)
    assert not run.road_valid and stages[0] == 0 and stages[-1] == 2
    assert run.invalid_road_queries == sum(stages) + 2  # Final state is outside too.


@pytest.fixture
def creation(local_lab, monkeypatch):
    from lapsim.ui import dynamics_lab

    verify, saved, path = local_lab
    monkeypatch.setattr(dynamics_lab, "default_dynamics_run_directory", lambda: path.parent)
    expected = _example()
    settings = dynamics_lab.ManeuverSettings(
        expected["config"], 5.0, 0.0, 0.02, 0.01,
        expected["controls_a"][0].drive_torques_nm, expected["controls_b"][0].drive_torques_nm,
    )

    def new(derived):
        return dynamics_lab._ComparisonJob(settings, "prior result", path.stem if derived else None)

    def check(job):
        returned, runs, rid, error = job.result
        assert error is None and returned is settings and runs == (expected["run_a"], expected["run_b"])
        assert job.committing and job.published and not job.cancelled and not job.cancel_requested
        assert job.progress == ("check B", 2, 2)
        assert not job.request_cancel()
        _, actual = verify(rid)
        for field in ("inputs", "runs", "validity", "wheel_order"):
            assert actual[field] == saved[field]
        if job.source_run_id is None:
            assert rid == path.stem and "derived_from" not in actual
        else:
            assert rid != path.stem and actual["derived_from"]["run_id"] == path.stem
        assert set(path.parent.iterdir()) == {path, path.with_name(rid + ".json")}
        return actual

    return new, check, path


def _run_creation(job, while_running=None):
    from threading import Thread

    job.worker = Thread(target=job.run, daemon=True)
    job.worker.start()
    job.starting = False
    try:
        if while_running is not None:
            while_running()
    finally:
        job.worker.join(timeout=15)
    assert not job.worker.is_alive() and job.result is not None
    assert not job.claim() and not job.request_cancel()


def _file_snapshot(path):
    stat = path.stat()
    return path.read_bytes(), stat.st_mtime_ns, stat.st_ino


@pytest.mark.parametrize("derived", [False, True])
@pytest.mark.parametrize("boundary", ["A", "B", "check A", "check B", "staged", "published"])
def test_lab_create_cancel_and_commit_boundaries(creation, monkeypatch, derived, boundary):
    from os import utime
    from threading import Event
    from lapsim.dynamics import planar

    new, check, path = creation
    # A completed fresh comparison intentionally replaces this same-ID save.
    # Mark it so the old bytes alone cannot satisfy the publication check.
    utime(path, (1_000_000_000, 1_000_000_000))
    prior = _file_snapshot(path)
    job = new(derived)
    entered, resume = Event(), Event()
    events = []
    labels = ("A", "B", "check A", "check B")
    progress = [(s, i, 2) for s in labels for i in range(3)]
    step = planar._step_planar_with_status
    holds = 0

    def count_step(*args, **kwargs):
        nonlocal holds
        result = step(*args, **kwargs)
        holds += 1
        return result

    monkeypatch.setattr(planar, "_step_planar_with_status", count_step)
    checkpoint, begin, published = job._checkpoint, job._begin_commit, job._published

    def pause():
        entered.set()
        if not resume.wait(timeout=15):
            raise TimeoutError("test did not release comparison worker")

    def observe(side, completed, total):
        events.append((side, completed, total))
        if side == boundary and completed == 1:
            pause()
        checkpoint(side, completed, total)

    def before_commit():
        if boundary == "staged":
            pause()
        begin()

    def after_commit():
        if boundary == "published":
            pause()
        published()

    monkeypatch.setattr(job, "_checkpoint", observe)
    monkeypatch.setattr(job, "_begin_commit", before_commit)
    monkeypatch.setattr(job, "_published", after_commit)

    def request():
        try:
            assert entered.wait(timeout=15), job.result
            assert job.worker.is_alive() and job.result is None
            if boundary == "published":
                # The final name exists even before the worker records publication.
                assert job.committing and not job.published
                files = list(path.parent.glob("*.json"))
                assert len(files) == (2 if derived else 1)
                destination, = [p for p in files if not derived or p != path]
                assert json.loads(destination.read_bytes())["run_id"] == destination.stem
                if not derived:
                    assert destination.stat().st_mtime_ns != prior[1]
                assert not job.request_cancel()
            else:
                if boundary == "staged":
                    stage, = path.parent.glob(".lapsim-comparison-*/record.json")
                    staged = json.loads(stage.read_bytes())
                    assert staged["runs"] == json.loads(prior[0])["runs"]
                    assert set(path.parent.glob("*.json")) == {path}
                assert _file_snapshot(path) == prior
                assert job.request_cancel() and not job.request_cancel()
        finally:
            resume.set()

    _run_creation(job, request)
    if boundary == "published":
        assert events == progress and holds == 8
        check(job)
    else:
        if boundary != "staged":
            progress = progress[:progress.index((boundary, 1, 2)) + 1]
        assert events == progress and job.progress == progress[-1]
        assert holds == 2 * labels.index(progress[-1][0]) + progress[-1][1]
        assert job.cancel_requested and job.cancelled and not job.committing and not job.published
        assert job.result[:3] == (None, None, None) and isinstance(job.result[3], CancelledError)
        assert list(path.parent.iterdir()) == [path] and _file_snapshot(path) == prior
        retry = new(derived)
        _run_creation(retry)
        check(retry)
    if derived:
        assert _file_snapshot(path) == prior


def test_lab_create_derived_refuses_collision(creation, monkeypatch):
    from uuid import UUID
    from lapsim.experiments import dynamics_record

    new, check, path = creation
    first = new(True)
    _run_creation(first)
    child = check(first)
    saved = {p: _file_snapshot(p) for p in path.parent.iterdir()}
    monkeypatch.setattr(dynamics_record, "uuid4", lambda: UUID(child["derived_from"]["comparison_id"]))
    duplicate = new(True)
    _run_creation(duplicate)
    assert duplicate.result[:3] == (None, None, None)
    assert isinstance(duplicate.result[3], FileExistsError)
    assert duplicate.committing and not duplicate.published and not duplicate.cancelled
    assert {p: _file_snapshot(p) for p in path.parent.iterdir()} == saved


def test_lab_create_storage_error_is_not_cancellation(creation, monkeypatch):
    from lapsim.ui import dynamics_lab

    new, _, path = creation
    prior = _file_snapshot(path)
    # A real regular file blocks creation of the save directory.
    monkeypatch.setattr(dynamics_lab, "default_dynamics_run_directory", lambda: path)
    job = new(False)
    _run_creation(job)
    assert job.result[:3] == (None, None, None) and isinstance(job.result[3], OSError)
    assert not job.cancelled and not job.published and not job.committing
    assert list(path.parent.iterdir()) == [path] and _file_snapshot(path) == prior


def test_lab_create_post_commit_cleanup_warning_keeps_saved_result(creation, monkeypatch):
    from tempfile import TemporaryDirectory
    from lapsim.experiments import dynamics_record

    class CleanupError(TemporaryDirectory):
        def cleanup(self):
            super().cleanup()
            raise OSError("cleanup failed after link")

    new, check, path = creation
    prior = _file_snapshot(path)
    monkeypatch.setattr(dynamics_record, "TemporaryDirectory", CleanupError)
    job = new(True)
    _run_creation(job)
    assert "cleanup failed after link" in job.save_warning
    check(job)
    assert _file_snapshot(path) == prior
