"""Build and execute actual wheel/sdist installs outside the source checkout."""

from __future__ import annotations

import argparse
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager
from hashlib import sha256
from io import BytesIO
import json
import os
import re
import stat
import subprocess
import sys
import tarfile
import venv
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_STORED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
PROBE = r"""
from hashlib import sha256
import json
from pathlib import Path
import sys
import lapsim
from lapsim.diagnostics import check_runtime
from lapsim.resources import _io_path, build_identity, repository_root
assert Path(lapsim.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())
root=repository_root()
assert root.resolve().is_relative_to(Path(sys.prefix).resolve())
info=build_identity()
assert info and info['build_kind']=='installed_python_resource_bundle'
actual={}
for name,expected in info['files_sha256'].items():
    actual[name]=sha256((_io_path(root)/name).read_bytes()).hexdigest()
    assert actual[name]==expected,name
    if name.startswith('src/'):
        installed=_io_path(Path(lapsim.__file__).parent.parent)/name[4:]
        assert sha256(installed.read_bytes()).hexdigest()==expected,name
assert sha256(json.dumps(actual,sort_keys=True,separators=(',',':')).encode()).hexdigest()==info['source_sha256']
result=check_runtime()
assert result['packaged_resources'] and result['controller_original_files']==419
assert result['comparison_runs_replayed']==2
from dataclasses import replace
from lapsim.experiments.closed_loop import run_closed_loop
from lapsim.experiments.control_study import DEFAULT_REQUEST, study_scenario
from lapsim.experiments.native_controller import NativeController, build_native_controller
receipt=build_native_controller(Path(sys.argv[2]))
scenario=study_scenario(dict(DEFAULT_REQUEST,duration_s=.1))
expected=run_closed_loop(scenario)['result']
native=NativeController(Path(receipt['binary']))
try:
    observed=run_closed_loop(replace(scenario,controller_backend_id='native_c'),native)
    assert observed['result']==expected
finally:
    native.close()
result['native_core']={'backend':'native_c','compiler':receipt['compiler_version'],'binary_sha256':receipt['binary_sha256']}
Path(sys.argv[1]).write_text(json.dumps(result,indent=2)+'\n',encoding='utf8')
"""


def _recipient_grid_identity(report: dict) -> dict:
    """Compare declared inputs across recipients, keeping run provenance separate."""
    try:
        if (
            report["status"] != "passed"
            or report["checks"]["imported_course_grid"] is not True
        ):
            raise ValueError("imported-course check did not pass")
        grid = report["recipient_grid"]
        if grid["status"] != "passed":
            raise ValueError("imported-course workflow did not pass")
        fixture = {
            name: grid["fixture"][name]
            for name in ("input_sha256", "bundle_sha256", "geometry_sha256")
        }
        if any(
            not isinstance(pin, str)
            or len(pin) != 64
            or set(pin) - set("0123456789abcdef")
            for pin in fixture.values()
        ):
            raise ValueError("fixture identities are missing or malformed")
        cases = grid["cases"]
        if [
            (row["requested_maximum_cell_length_m"], row["cell_count"]) for row in cases
        ] != [(5.0, 32), (0.5, 128)]:
            raise ValueError("imported-course grids differ from the contract")
        identities = []
        for row in cases:
            expected_hash = sha256(
                json.dumps(
                    row["expected_inputs"],
                    sort_keys=True,
                    separators=(",", ":"),
                    allow_nan=False,
                ).encode("utf-8")
            ).hexdigest()
            if (
                row["expected_inputs_sha256"] != expected_hash
                or row["recorded_inputs_sha256"] != expected_hash
                or row["record_unchanged"] is not True
                or row["replay"]["model_agreement"] is not True
                or row["replay"]["replay_completed"] is not True
            ):
                raise ValueError("saved inputs or replay differ from the request")
            identities.append(
                {
                    "requested_maximum_cell_length_m": row[
                        "requested_maximum_cell_length_m"
                    ],
                    "cell_count": row["cell_count"],
                    "geometry_sha256": row["geometry_sha256"],
                    "inputs_sha256": expected_hash,
                }
            )
        return {"fixture": fixture, "cases": identities}
    except (KeyError, TypeError, ValueError) as error:
        raise RuntimeError(
            f"Recipient imported-grid report is invalid: {error}"
        ) from error


def _catalog_grid_identity(report: dict) -> dict:
    """Check each saved catalog case locally, then compare only declared inputs."""
    from copy import deepcopy
    from math import cos, isclose, isfinite, pi, sin

    def canonical_json(value):
        return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)

    def digest(value):
        return sha256(canonical_json(value).encode("utf-8")).hexdigest()

    def demo_points():
        # Same eight segments and absolute tolerance as the desktop self-test.
        yield 0.0, 0.0, 0.0
        offset = 0.0
        for count, x, y, dx, dy, cx, cy, angle in (
            (80, 0, 0, 1, 0, 40, 12, -pi / 2),
            (40, 52, 12, 0, 1, 40, 32, 0),
            (80, 40, 44, -1, 0, 0, 32, pi / 2),
            (40, -12, 32, 0, -1, 0, 12, pi),
        ):
            for i in range(1, count + 1):
                u = i * 0.5
                yield offset + u, x + u * dx, y + u * dy
            offset += count * 0.5
            for i in range(1, 39):
                u = 6 * pi * i / 38
                theta = angle + u / 12
                yield offset + u, cx + 12 * cos(theta), cy + 12 * sin(theta)
            offset += 6 * pi

    try:
        if (
            report["status"] != "passed"
            or report["checks"]["catalog_course_grid"] is not True
        ):
            raise ValueError("catalog-course check did not pass")
        grid = report["recipient_catalog_grid"]
        if (
            grid["status"] != "passed"
            or grid["course_id"] != "synthetic_rounded_rectangle_v1"
            or not isinstance(grid["cases"], list)
            or len(grid["cases"]) != 1
        ):
            raise ValueError("catalog-course identity is incorrect")
        source = grid["source"]
        geometry = grid["source_geometry"]
        geometry_hash = digest(geometry)
        if (
            source["selected_course_id"] != grid["course_id"]
            or source["source_kind"] != "synthetic"
            or source["revision"] != "generator_v1"
            or source["source_generator"]
            != "lapsim.ui.course_catalog._synthetic_demo_track"
            or source["source_geometry_sha256"] != geometry_hash
            or type(source["metadata_version"]) is not int
            or source["metadata_version"] != 1
            or source["source_geometry_hash_scope"]
            != "canonical loaded closed/distance_m/x_m/y_m/curvature_per_m"
            or source["boundary_status"] != "absent"
            or source["coordinate_frame"] != "analytic_local_cartesian_xy_m"
            or source["bundle_id"] is not None
            or source["bundle_sha256"] is not None
            or source["bundle_hash_scope"] is not None
        ):
            raise ValueError("catalog-source claims are incorrect")

        channels = ("distance_m", "x_m", "y_m", "curvature_per_m")
        curvature = []
        for count in (80, 40, 80, 40):
            curvature.extend([0.0] * count + [1 / 12] * 38)
        if (
            set(geometry) != {"closed", *channels}
            or geometry["closed"] is not True
            or any(
                not isinstance(geometry[key], list)
                or any(type(v) not in (int, float) for v in geometry[key])
                for key in channels
            )
            or geometry["curvature_per_m"] != curvature
        ):
            raise ValueError("catalog demo geometry is invalid")
        points = zip(*(geometry[key] for key in channels[:3]), strict=True)
        for point, expected in zip(points, demo_points(), strict=True):
            if any(
                not isclose(v, want, abs_tol=1e-12, rel_tol=0.0)
                for v, want in zip(point, expected, strict=True)
            ):
                raise ValueError("catalog geometry differs from the synthetic demo")

        row = grid["cases"][0]
        inputs = row["expected_inputs"]
        inputs_hash = digest(inputs)
        settings = inputs["settings"]
        track = settings["track"]
        if (
            row["requested_maximum_cell_length_m"] != 5.0
            or settings["solver"]["requested_maximum_cell_length_m"] != 5.0
            or type(row["cell_count"]) is not int
            or row["cell_count"] != 392
            or type(track["cell_count"]) is not int
            or track["cell_count"] != 392
            or track["id"] != grid["course_id"]
            or track["closed"] is not True
            or track["length_m"] != geometry["distance_m"][-1]
            or digest(track["source_course"]) != digest(source)
            or digest(row["geometry"]) != geometry_hash
            or digest(track["geometry"]) != geometry_hash
            or row["geometry_sha256"] != geometry_hash
            or track["geometry_sha256"] != geometry_hash
            or row["expected_inputs_sha256"] != inputs_hash
            or row["recorded_inputs_sha256"] != inputs_hash
        ):
            raise ValueError("catalog grid or saved inputs differ from the request")

        conditions = settings["conditions"]
        tire = inputs["effective_vehicle_config"]["fields"]["tire"]["fields"]
        start = row["starting_speed"]
        if (
            inputs["selected_profile_id"] != "repository_baseline"
            or settings["profile_id"] != inputs["selected_profile_id"]
            or not isinstance(inputs["base_vehicle_config"], dict)
            or not inputs["base_vehicle_config"]
            or settings["driver"] != {"torque_request_fraction": 0.8}
            or conditions != {
                "source": "assumed_uniform_surface_sensitivity",
                "road_grip_multiplier": 1.0,
            }
            or isinstance(conditions["road_grip_multiplier"], bool)
            or isinstance(tire["road_grip_multiplier"], bool)
            or tire["road_grip_multiplier"] != 1.0
            or type(settings["endurance_config"]["laps"]) is not int
            or settings["endurance_config"]["laps"] != 1
            or settings["endurance_config"]["starting_speed_mps"] is not None
            or start["configured_override_mps"] is not None
            or type(start["resolved_mps"]) not in (int, float)
            or not isfinite(start["resolved_mps"])
            or start["resolved_mps"] < 0
        ):
            raise ValueError("catalog vehicle, driver, grip or start is incorrect")

        # The catalog case supplies uniform grip and no setup overrides.
        base = inputs["base_vehicle_config"]
        base_grip = base["fields"]["tire"]["fields"]["road_grip_multiplier"]
        normalized = deepcopy(inputs["effective_vehicle_config"])
        normalized["fields"]["tire"]["fields"]["road_grip_multiplier"] = base_grip
        if canonical_json(normalized) != canonical_json(base):
            raise ValueError("catalog effective vehicle differs from base setup")

        replay = row["replay"]
        if (
            any(
                not isinstance(pin, str)
                or len(pin) != 64
                or set(pin) - set("0123456789abcdef")
                for pin in (row["record_run_id"], row["record_sha256"])
            )
            or type(row["record_bytes"]) is not int
            or row["record_bytes"] <= 0
            or row["record_unchanged"] is not True
            or replay["run_id"] != row["record_run_id"]
            or replay["model_agreement"] is not True
            or replay["replay_completed"] is not True
            or replay["mismatch_reasons"] != []
            or any(
                type(replay[key]) is not int or replay[key] != 392
                for key in ("recorded_sample_count", "replayed_sample_count")
            )
        ):
            raise ValueError("catalog saved record or replay is inconsistent")
        return {
            "course_id": grid["course_id"],
            "source": source,
            "source_geometry_sha256": geometry_hash,
            "cases": [
                {
                    "requested_maximum_cell_length_m": 5.0,
                    "cell_count": 392,
                    "geometry_sha256": geometry_hash,
                    "inputs_sha256": inputs_hash,
                }
            ],
        }
    except (KeyError, TypeError, ValueError, OverflowError) as error:
        raise RuntimeError(
            f"Recipient catalog-grid report is invalid: {error}"
        ) from error


def _check_replay_metrics(metrics: list, label: str) -> None:
    """All current self-test laps use the same replay tolerances."""
    from math import isfinite

    tolerances = {
        "driving_time_s": 0.01,
        "lap_time_s": 0.01,
        "starting_speed_mps": 0.01,
        "ending_speed_mps": 0.01,
        "pack_energy_kwh": 1e-5,
        "final_state_of_charge": 1e-5,
        "sample_time_s": 0.01,
        "sample_distance_m": 1e-8,
        "speed_trace_mps": 0.01,
        "path_speed_ceiling_mps": 0.01,
        "controls.motor_torque_request_nm": 0.0,
        "controls.front_brake_pressure_psi": 0.0,
        "controls.rear_brake_pressure_psi": 0.0,
        "controls.rear_regenerative_brake_force_request_n": 0.0,
        "controls.steering_angle_rad": 0.0,
        "controls.front_regenerative_brake_force_request_n": 0.0,
        "tire.road_grip_multiplier": 0.0,
    }
    metric_names = [metric["name"] for metric in metrics]
    if set(metric_names) != set(tolerances) or len(metric_names) != len(tolerances):
        raise ValueError(f"{label} replay metrics are missing, extra or duplicated")
    for metric in metrics:
        error, tolerance = metric["maximum_absolute_error"], metric["tolerance"]
        if (
            metric["passed"] is not True
            or any(
                not isinstance(value, (int, float))
                or isinstance(value, bool)
                or not isfinite(value)
                or value < 0.0
                for value in (error, tolerance)
            )
            or tolerance != tolerances[metric["name"]]
            or error > tolerance
        ):
            raise ValueError(f"{label} replay metric contradicts model agreement")


def _check_desktop_replay(replay: dict, samples: int, label: str) -> None:
    if (
        replay["model_agreement"] is not True
        or replay["replay_completed"] is not True
        or replay["mismatch_reasons"] != []
        or "error" in replay
        or "failure" in replay
        or not isinstance(replay["run_id"], str)
        or len(replay["run_id"]) != 64
        or set(replay["run_id"]) - set("0123456789abcdef")
        or any(
            type(replay[key]) is not int or replay[key] != samples
            for key in ("recorded_sample_count", "replayed_sample_count")
        )
        or not isinstance(replay["metrics"], list)
    ):
        raise ValueError(f"{label} replay contradicts the reported success")
    # Provenance warnings are separate from numerical agreement.
    _check_replay_metrics(replay["metrics"], label)


def _fused_grid_identity(report: dict, *, source_root: Path | None = None) -> dict:
    """Validate each fused context before comparing complete declared inputs."""
    import csv
    from fractions import Fraction
    from math import isclose, isfinite

    def digest(value):
        return sha256(
            json.dumps(
                value, sort_keys=True, separators=(",", ":"), allow_nan=False
            ).encode("utf-8")
        ).hexdigest()

    try:
        if (
            report["status"] != "passed"
            or report["checks"]["fused_course_grid"] is not True
        ):
            raise ValueError("fused-course check did not pass")
        grid = report["recipient_fused_grid"]
        course_id = "team_endurance_fused_gnss_imu"
        if (
            grid["status"] != "passed"
            or grid["course_id"] != course_id
            or len(grid["cases"]) != 2
        ):
            raise ValueError("fused-course identity is incorrect")
        names = {
            "fused_csv": "analysis/data/track/gnss_imu_endurance_track.csv",
            "fusion_metadata_json": "analysis/data/track/gnss_imu_endurance_track.json",
        }
        source = grid["source"]
        raw_hashes = source["source_artifact_sha256"]
        if set(raw_hashes) != set(names) or any(
            not isinstance(value, str)
            or len(value) != 64
            or set(value) - set("0123456789abcdef")
            for value in raw_hashes.values()
        ):
            raise ValueError("fused raw source hashes are missing or malformed")
        build = report["build"]
        if build is not None:
            # Installed bundles use compact JSON; the frozen builder uses spaces.
            encoded = (
                json.dumps(build["files_sha256"], sort_keys=True, allow_nan=False)
                if report["frozen"] is True
                else json.dumps(
                    build["files_sha256"],
                    sort_keys=True,
                    separators=(",", ":"),
                    allow_nan=False,
                )
            ).encode("utf-8")
            if sha256(encoded).hexdigest() != build["source_sha256"]:
                raise ValueError("fused resource index hash is incorrect")
        observed_hashes = (
            {
                key: sha256(
                    ((ROOT if source_root is None else source_root) / name).read_bytes()
                ).hexdigest()
                for key, name in names.items()
            }
            if build is None
            else {key: build["files_sha256"][name] for key, name in names.items()}
        )
        if raw_hashes != observed_hashes:
            raise ValueError(
                "fused raw source hashes do not match the recipient resources"
            )
        reference_root = (
            ROOT if build is not None or source_root is None else source_root
        )
        with (reference_root / names["fused_csv"]).open(
            encoding="utf-8", newline=""
        ) as stream:
            rows = list(csv.DictReader(stream))
        stations = [Fraction(row["distance_m"]) for row in rows]
        if (
            stations != [Fraction(index, 2) for index in range(1979)]
            or rows[-1]["curvature_per_m"] != ""
        ):
            raise ValueError("fused source stations differ from the fixed source")
        curvature = [Fraction(row["curvature_per_m"]) for row in rows[:-1]]
        source_geometry = {
            "closed": True,
            "distance_m": [float(value) for value in stations],
            "x_m": [float(row["x_m"]) for row in rows],
            "y_m": [float(row["y_m"]) for row in rows],
            "curvature_per_m": [float(value) for value in curvature],
        }
        source_hash = digest(source_geometry)
        if (
            source_hash
            != "264e73a7cfeebcc902394d97140b2f754190a58e0274b8687a871884864e34ae"
            or grid["source_geometry"] != source_geometry
        ):
            raise ValueError("fused source geometry differs from the fixed source")
        expected_source = {
            "metadata_version": 1,
            "selected_course_id": course_id,
            "source_geometry_sha256": source_hash,
            "source_geometry_hash_scope": (
                "canonical loaded closed/distance_m/x_m/y_m/curvature_per_m"
            ),
            "source_kind": "recorded_fusion_unverified",
            "revision": "legacy_unversioned",
            "coordinate_frame": "legacy_map_registered_xy_unknown_origin",
            "boundary_status": "absent",
            "bundle_id": None,
            "bundle_sha256": None,
            "bundle_hash_scope": None,
        }
        if any(source[key] != value for key, value in expected_source.items()):
            raise ValueError("fused source claims differ from the legacy contract")
        identities, observations = [], []
        for row, (maximum_cell_length_m, cell_count) in zip(
            grid["cases"], ((5.0, 198), (0.5, 1978)), strict=True
        ):
            target_stations = (
                [Fraction(index * 5) for index in range(198)] + [Fraction(989)]
                if maximum_cell_length_m == 5.0
                else stations
            )
            indices = [int(value * 2) for value in target_stations]
            means = [
                float(
                    sum(
                        (
                            curvature[index] * (stations[index + 1] - stations[index])
                            for index in range(first, stop)
                        ),
                        Fraction(0),
                    )
                    / (upper - lower)
                )
                for lower, upper, first, stop in zip(
                    target_stations[:-1],
                    target_stations[1:],
                    indices[:-1],
                    indices[1:],
                    strict=True,
                )
            ]
            geometry = row["geometry"]
            if (
                set(geometry) != set(source_geometry)
                or geometry["closed"] is not True
                or any(
                    not isinstance(value, (int, float))
                    or isinstance(value, bool)
                    or not isfinite(value)
                    for key in ("distance_m", "x_m", "y_m", "curvature_per_m")
                    for value in geometry[key]
                )
            ):
                raise ValueError("fused effective geometry is malformed or nonfinite")
            if (
                geometry["distance_m"] != [float(value) for value in target_stations]
                or geometry["x_m"] != [float(rows[index]["x_m"]) for index in indices]
                or geometry["y_m"] != [float(rows[index]["y_m"]) for index in indices]
                or len(geometry["curvature_per_m"]) != cell_count
                or any(
                    not isclose(value, expected, rel_tol=0.0, abs_tol=1e-12)
                    for value, expected in zip(
                        geometry["curvature_per_m"], means, strict=True
                    )
                )
            ):
                raise ValueError(
                    "fused effective geometry fails the independent cell oracle"
                )
            geometry_hash = digest(geometry)
            inputs = row["expected_inputs"]
            inputs_hash = digest(inputs)
            track = inputs["settings"]["track"]
            if (
                row["requested_maximum_cell_length_m"] != maximum_cell_length_m
                or row["cell_count"] != cell_count
                or inputs["settings"]["solver"]["requested_maximum_cell_length_m"]
                != maximum_cell_length_m
                or row["geometry_sha256"] != geometry_hash
                or row["expected_inputs_sha256"] != inputs_hash
                or row["recorded_inputs_sha256"] != inputs_hash
                or track["geometry"] != geometry
                or track["geometry_sha256"] != geometry_hash
                or track["source_course"] != source
                or track["id"] != course_id
                or track["cell_count"] != cell_count
                or track["length_m"] != 989.0
                or track["closed"] is not True
                or inputs["selected_profile_id"] != "repository_baseline"
                or row["record_unchanged"] is not True
                or type(row["cell_count"]) is not int
                or row["replay"]["run_id"] != row["record_run_id"]
            ):
                raise ValueError("fused saved inputs or replay differ from the request")
            replay = row["replay"]
            _check_desktop_replay(replay, cell_count, "fused")
            # Remove only four reviewed contextual leaves after local validation.
            declared = json.loads(json.dumps(inputs, allow_nan=False))
            declared_track = declared["settings"]["track"]
            del declared_track["geometry"]
            del declared_track["geometry_sha256"]
            declared_raw = declared_track["source_course"]["source_artifact_sha256"]
            del declared_raw["fused_csv"]
            del declared_raw["fusion_metadata_json"]
            identities.append(
                {
                    "requested_maximum_cell_length_m": maximum_cell_length_m,
                    "cell_count": cell_count,
                    "declared_inputs_sha256": digest(declared),
                }
            )
            observations.append(
                {
                    "requested_maximum_cell_length_m": maximum_cell_length_m,
                    "cell_count": cell_count,
                    "geometry_sha256": geometry_hash,
                    "expected_inputs_sha256": inputs_hash,
                    "recorded_inputs_sha256": row["recorded_inputs_sha256"],
                    "record_run_id": row["record_run_id"],
                    "replay": replay,
                }
            )
        return {
            "identity": {
                "course_id": course_id,
                "source_geometry_sha256": source_hash,
                "cases": identities,
            },
            "observed": {
                "raw_source_sha256": dict(raw_hashes),
                "cases": observations,
            },
        }
    except (KeyError, TypeError, ValueError, OSError) as error:
        raise RuntimeError(
            f"Recipient fused-grid report is invalid: {error}"
        ) from error


def run(
    argv: list[str], cwd: Path, log: Path, *,
    timeout=300, offline=False, private_root: Path | None = None, desktop_caches: bool = False,
) -> None:
    env = dict(
        os.environ,
        OPENBLAS_NUM_THREADS="1",
        OMP_NUM_THREADS="1",
        MKL_NUM_THREADS="1",
        PYTHONUTF8="1",
        MPLBACKEND="Agg",
    )
    if private_root is not None:
        # The compiler and its child interpreters inherit only this suite's scratch paths.
        temp = private_root / "tmp"
        home = private_root / "home"
        temp.mkdir()
        home.mkdir()
        env.update(
            TMP=str(temp), TEMP=str(temp), TMPDIR=str(temp),
            HOME=str(home), USERPROFILE=str(home), APPDATA=str(home), LOCALAPPDATA=str(home),
        )
    if desktop_caches:
        if private_root is None:
            raise ValueError("Desktop caches need an isolated root")
        for variable, name in (("MPLCONFIGDIR", "mpl"), ("XDG_DATA_HOME", "data"),
                               ("XDG_CONFIG_HOME", "config"), ("XDG_CACHE_HOME", "cache")):
            folder = private_root / name
            folder.mkdir()
            env[variable] = str(folder)
    if offline:
        env.update(
            HTTP_PROXY="http://127.0.0.1:9",
            HTTPS_PROXY="http://127.0.0.1:9",
            NO_PROXY="",
        )
    with log.open("w", encoding="utf-8") as output:
        result = subprocess.run(
            [argv[0], "-X", "utf8", *argv[1:]],
            cwd=cwd,
            env=env,
            stdout=output,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            check=False,
        )
    if result.returncode:
        raise RuntimeError(f"Installed-package check failed; inspect {log.name}")


# Plain --self-test runs without a native record on all three package routes.
_DESKTOP_CHECKS = {
    "tkagg_canvas",
    "desktop_widgets",
    "four_wheel_lab_widgets",
    "native_record_viewer_widgets",
    "basic_bicycle_default",
    "basic_bicycle_ui_run",
    "control_study_ui_run",
    "component_study_ui_run",
    "component_study_saved_replay",
    "component_geometry_recomputes_mass_inertia",
    "component_invalid_input_clears_result",
    "imported_course_grid",
    "catalog_course_grid",
    "fused_course_grid",
    "bundled_course",
    "bundled_course_provenance",
    "offline_map",
    "offline_source_links",
    "synthetic_lap",
    "record_round_trip",
    "recorded_control_replay",
    "basic_bicycle_record_replay",
    "control_study_record_replay",
}


def _check_desktop_success(report: dict, expected_source: str) -> None:
    if (
        report["status"] != "passed"
        or "error" in report
        or "failure" in report
        or report["frozen"] is not False
        or report["build"]["build_kind"] != "installed_python_resource_bundle"
        or report["build"]["source_sha256"] != expected_source
    ):
        raise ValueError("desktop status, mode or resource identity differs")
    checks = report["checks"]
    if not isinstance(checks, dict) or checks.keys() != _DESKTOP_CHECKS:
        raise ValueError("unexpected or missing plain desktop checks")
    for name, value in checks.items():
        if value is not True:
            raise ValueError(f"desktop check did not pass: {name}")

    viewer = report["native_record_viewer"]
    bicycle = report["basic_bicycle"]
    if (
        viewer["empty_viewer_widgets"] is not True
        or viewer["saved_record"] != {"status": "not_requested"}
        or bicycle["model_id"] != "dynamic_bicycle_v1"
        or type(bicycle["plant_ticks"]) is not int
        or bicycle["plant_ticks"] <= 0
    ):
        raise ValueError("viewer or bicycle evidence contradicts the desktop checks")
    for name, backend in (
        ("control_study", "python_reference"),
        ("component_study", "analytic_python"),
    ):
        study = report[name]
        if (
            study["backend_id"] != backend
            or type(study["runs_replayed"]) is not int
            or study["runs_replayed"] != 2
        ):
            raise ValueError(f"{name} replay contradicts the desktop checks")

    # The bundled course and the 25 m radius circle are different laps.
    cells = report["course_cells"]
    stations = report["recipient_fused_grid"]["source_geometry"]["distance_m"]
    if type(cells) is not int or cells <= 0 or cells != len(stations) - 1:
        raise ValueError("bundled course count differs from the fused source")
    samples = report["telemetry_samples"]
    time = report["synthetic_lap_time_s"]
    if (
        type(samples) is not int
        or samples != 32  # ceil(2 * pi * 25 / 5)
        or type(time) not in (int, float)
        or time <= 0
    ):
        raise ValueError("invalid synthetic lap time or sample count")
    _check_desktop_replay(report["replay"], samples, "synthetic")
    # The fused reader calls the same replay check with its fixed cell counts.
    for name in ("recipient_grid", "recipient_catalog_grid"):
        for row in report[name]["cases"]:
            if (
                type(row["cell_count"]) is not int
                or row["replay"]["run_id"] != row["record_run_id"]
            ):
                raise ValueError(f"{name} replay count or saved identity is invalid")
            _check_desktop_replay(row["replay"], row["cell_count"], name)


def _decode_evidence(raw: bytes) -> dict:
    from math import isfinite

    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate evidence key: {key}")
            result[key] = value
        return result

    def finite_float(token):
        value = float(token)
        if not isfinite(value):
            raise ValueError("nonfinite evidence value")
        return value

    result = json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=unique_object,
        parse_constant=finite_float,
        parse_float=finite_float,
    )
    if not isinstance(result, dict):
        raise ValueError("expected an evidence object")
    return result


def _report_stamp(path: Path) -> tuple:
    info = path.stat()
    return info.st_size, info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns


def _desktop_grid_inputs(
    path: Path, expected_source: str, *, source_root: Path | None = None
) -> tuple[dict, tuple]:
    """Read once. Keep all three comparisons tied to this decoded report."""
    try:
        stamp = _report_stamp(path)
        raw = path.read_bytes()
        if len(raw) != stamp[0] or _report_stamp(path) != stamp:
            raise ValueError("desktop report changed during capture")
        report = _decode_evidence(raw)
        _check_desktop_success(report, expected_source)
        inputs = {
            "recipient_grid_inputs": _recipient_grid_identity(report),
            "catalog_grid_inputs": _catalog_grid_identity(report),
            "fused_grid_inputs": _fused_grid_identity(report, source_root=source_root),
        }
        return inputs, stamp
    except (KeyError, TypeError, ValueError, OverflowError, OSError) as error:
        raise RuntimeError(f"Invalid {path.name}: {error}") from error


def _recipient_zip(source: Path, outside: Path) -> tuple[Path, dict]:
    """Build and re-read the exact Windows source kit before first use."""
    capture_name = ".lapsim-source-info.json"
    source = source.resolve(strict=True)

    def read_file(name):
        path = source / name
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or path.resolve(strict=True) != path):
            raise ValueError("Aliased recipient source")
        return path.read_bytes()

    capture = _decode_evidence(read_file(capture_name))
    hashes = capture.get("files_sha256")
    required = {
        "setup_lapsim.cmd", "launch_lapsim.cmd", "pyproject.toml", "setup.py",
        "packaging/build_support.py", "scripts/bootstrap.py", "scripts/check_desktop.py",
        "scripts/run_desktop.py", "src/lapsim/__init__.py", "src/lapsim/ui/app.py",
        "src/lapsim/ui/dynamics_lab.py", "tests/test_desktop_switch_flow.py",
    }
    if (
        capture.get("build_kind") != "installed_python_resource_bundle"
        or capture.get("dirty_worktree") is not False
        or not isinstance(capture.get("code_commit"), str)
        or not re.fullmatch(r"[0-9a-f]{40}", capture["code_commit"])
        or not isinstance(hashes, dict)
        or not required.issubset(hashes)
    ):
        raise ValueError("Invalid recipient source capture")
    identity = json.dumps(hashes, sort_keys=True, separators=(",", ":")).encode()
    if sha256(identity).hexdigest() != capture.get("source_sha256"):
        raise ValueError("Recipient source identity mismatch")

    # Apply Windows naming rules even when reproducing the kit on Linux.
    # Validate the entire namespace before reading any declared payload.
    seen = {capture_name}
    for name in hashes:
        key = name.casefold()
        if key in seen or len("LapSim/" + name) > 130:
            raise ValueError("Duplicate or overlong recipient source path")
        seen.add(key)
        for part in key.split("/"):
            if (not part or part.endswith((" ", ".", ".egg-info", ".dist-info"))
                    or part in {".git", ".venv", "__pycache__", "pkg-info", "setup.cfg"}
                    or re.search(r'[<>:"\\|?*\x00-\x1f]', part)
                    or re.fullmatch(r"con|prn|aux|nul|conin\$|conout\$|(?:com|lpt)[0-9¹²³]",
                                    part.split(".", 1)[0].rstrip(" "))):
                raise ValueError("Invalid Windows recipient source path")

    payload = {}
    for name, digest in hashes.items():
        data = read_file(name)
        if sha256(data).hexdigest() != digest:
            raise ValueError("Recipient source digest mismatch")
        payload["LapSim/" + name] = data
    # Normalize metadata only. Every declared source keeps its exact bytes.
    metadata = (json.dumps(capture, sort_keys=True, indent=2) + "\n").encode()
    payload["LapSim/" + capture_name] = metadata
    instructions = """LapSim Desktop for Windows x64

This source kit contains no bundled executable. First setup needs internet
and a 64-bit installation of Python 3.11 or later with Tcl/Tk.
Extract the entire ZIP to a short, fresh, writable local folder. Keep it
there. Open the LapSim folder and double-click setup_lapsim.cmd. Wait for
"LapSim is ready." If setup fails, stop and review the error.
Double-click launch_lapsim.cmd to open the simulator and for later launches.

To compare two torque allocations on one synthetic car, open Four-wheel
lab and choose Compare A and B. Watch the step count while the lab runs
and checks each trajectory. Cancel keeps your draft and the previous plot.
Once saving starts, wait for the result. To keep unfinished inputs, close
the lab and choose Save draft. Later, open Four-wheel lab, choose Drafts…,
select a snapshot and click Resume in new lab. Compare to run it.

To check a saved comparison after a restart, open Four-wheel lab.
Choose Open saved A/B… and select Latest. For another
file, choose Recent…, select a row and press Use ID. For older files,
use Browse…. Choose Verify and plot to check the ID and replay both
paths. A failed verification leaves the previous plots in place.
Open Wheel forces and drag the time slider or press Next or Previous.
Switch to Grip map to see the wheel positions for A and B at that time.
Use Next change or Previous change to jump to a recorded grip change.
Grip map lists the affected tires for both cars. If grip stays constant,
use the slider instead. Changes always read from earlier to later.
The last state has no force sample. Step back once for the last forces.
Review any source or runtime warning separately. These are simulated data.

SHA256SUMS.txt covers the files before setup. See LapSim/docs/setup.md for help.
"""
    payload["READ-ME-FIRST.txt"] = instructions.replace("\n", "\r\n").encode("utf-8-sig")
    manifest = "".join(
        f"{sha256(data).hexdigest()}  {name}\n" for name, data in sorted(payload.items())
    ).encode()
    payload["SHA256SUMS.txt"] = manifest

    path = outside / "LapSim.zip"
    date = (2020, 1, 1, 0, 0, 0)
    mode = (stat.S_IFREG | 0o644) << 16
    with ZipFile(path, "x") as archive:
        for name, data in sorted(payload.items()):
            entry = ZipInfo(name, date)
            entry.create_system = 3
            entry.external_attr = mode
            archive.writestr(entry, data, compress_type=ZIP_STORED)

    destination = outside / "recipient"
    destination.mkdir()
    # The summary and extraction must describe the same verified ZIP bytes.
    snapshot = path.read_bytes()
    with ZipFile(BytesIO(snapshot)) as archive:
        if archive.namelist() != sorted(payload):
            raise ValueError("Unexpected recipient ZIP members")
        for item in archive.infolist():
            data = payload[item.filename]
            if (item.date_time != date or item.create_system != 3 or item.external_attr != mode
                    or item.compress_type != ZIP_STORED or item.file_size != len(data)
                    or archive.read(item) != data):
                raise ValueError("Invalid recipient ZIP entry")
            extracted = Path(archive.extract(item, destination))
            if extracted != destination / item.filename or extracted.read_bytes() != data:
                raise ValueError("Recipient ZIP extraction changed")
    return destination / "LapSim", {
        "sha256": sha256(snapshot).hexdigest(), "size": len(snapshot),
        "source_count": len(hashes), "source_sha256": capture["source_sha256"],
        "capture_sha256": sha256(metadata).hexdigest(),
        "manifest_sha256": sha256(manifest).hexdigest(),
    }


def _windows_quickstart(source: Path, output: Path, *, installed: bool) -> None:
    """Exercise the shipped command files in a clean extraction, without a console."""
    # Only fixed command tokens enter cmd. The working directory carries the
    # temporary path (including spaces and non-ASCII characters).
    if installed:
        args = [r".\setup_lapsim.cmd", "--launch", "--desktop-self-test", "quickstart.json"]
        log = output / "windows-setup.log"
    else:
        args = [r".\launch_lapsim.cmd"]
        log = output / "windows-before-setup.log"
    from windows_launch import system_shell

    cmd = system_shell()
    # Keep partial diagnostics even when the command reaches its time limit.
    with log.open("xb") as transcript:
        result = subprocess.run(
            [str(cmd), "/d", "/c", *args],
            cwd=source,
            input=b"\r\n",
            stdout=transcript,
            stderr=subprocess.STDOUT,
            timeout=360 if installed else 30,
            check=False,
        )
    if not installed:
        if result.returncode != 1 or b"Run setup_lapsim.cmd first." not in log.read_bytes():
            raise RuntimeError("Expected a missing-environment refusal before setup")
    elif result.returncode != 0:
        raise RuntimeError(f"Desktop setup command failed. See {log.name}")


def _reference_suite(
    kind: str, python: Path, cwd: Path, output: Path, *, private_root: Path | None = None,
) -> dict:
    run(
        [
            str(python),
            "-I",
            "-B",
            "-c",
            "import unittest,json,sys; from pathlib import Path; from lapsim.resources import repository_root; s=unittest.defaultTestLoader.discover(str(repository_root()/'controller/reference'),pattern='test_*.py'); r=unittest.TextTestRunner(verbosity=0).run(s); Path(sys.argv[1]).write_text(json.dumps({'tests':r.testsRun,'failures':len(r.failures),'errors':len(r.errors),'skipped':len(r.skipped)})); raise SystemExit(not r.wasSuccessful())",
            str(output / (kind + "-reference.json")),
        ],
        cwd,
        output / (kind + "-reference.log"),
        timeout=120,
        private_root=private_root,
    )
    reference = json.loads((output / (kind + "-reference.json")).read_text())
    assert reference == {"tests": 538, "failures": 0, "errors": 0, "skipped": 0}
    return reference


@contextmanager
def _windows_references(wheel: Path, sdist: Path, output: Path, results: dict) -> Iterator[None]:
    """Overlap only the plain CMD installation with the two isolated console suites."""
    def check(kind: str, python: Path) -> dict:
        # Keep MinGW output under the normal system temp root, not the Unicode kit path.
        with TemporaryDirectory(prefix=f"ref-{kind}-") as directory:
            root = Path(directory)
            cwd = root / "work"
            cwd.mkdir()
            return _reference_suite(kind, python, cwd, output, private_root=root)

    errors: list[Exception] = []
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = {
            "wheel": pool.submit(check, "wheel", wheel),
            "sdist": pool.submit(check, "sdist", sdist),
        }
        try:
            yield
        except Exception as error:
            error.add_note("First Windows CMD setup")
            errors.append(error)
        # Each child retains its own deadline. Executor exit joins even on
        # interruption, before any stale-marker check, Tk launch or cleanup.
        wait(jobs.values())
    reports = {}
    for kind, job in jobs.items():
        try:
            reports[kind] = job.result()
        except Exception as error:
            error.add_note(f"{kind} installed reference suite")
            errors.append(error)
    if len(errors) == 1:
        raise errors[0]
    if errors:
        raise ExceptionGroup("First setup or installed reference suites failed", errors)
    results.update(reports)


def _installed_desktop(
    kind: str, python: Path, cwd: Path, output: Path, expected_source: str,
    *, private_root: Path | None = None,
) -> tuple[dict, tuple]:
    report = output / (kind + "-desktop.json")
    run(
        [str(python), "-I", "-m", "lapsim.desktop", "--self-test", str(report)],
        cwd,
        output / (kind + "-desktop.log"),
        timeout=300,
        private_root=private_root,
        desktop_caches=private_root is not None,
    )
    # Capture this writer's report immediately, without waiting for its peer.
    return _desktop_grid_inputs(report, expected_source)


def _windows_desktops(
    interpreters: dict[str, Path], sources: dict[str, str], output: Path,
) -> dict[str, tuple[dict, tuple]]:
    """Pair only the input-independent self-tests. Their Tk children may map."""
    reports = {}
    errors: list[Exception] = []
    with TemporaryDirectory(prefix="lap-gui-") as directory:
        def check(kind: str) -> tuple[dict, tuple]:
            root = Path(directory) / kind
            cwd = root / "work space λ"
            cwd.mkdir(parents=True)
            return _installed_desktop(
                kind, interpreters[kind], cwd, output, sources[kind], private_root=root
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = {kind: pool.submit(check, kind) for kind in ("wheel", "sdist")}
            wait(jobs.values())
        for kind, job in jobs.items():
            try:
                reports[kind] = job.result()
            except Exception as error:
                error.add_note(f"{kind} installed desktop self-test")
                errors.append(error)
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise ExceptionGroup("Installed desktop self-tests failed", errors)

    # A report could have been replaced while the other child was still running.
    for kind, (_, stamp) in reports.items():
        if _report_stamp(output / (kind + "-desktop.json")) != stamp:
            raise RuntimeError(f"{kind} desktop report changed during the pair")
    return reports


# Diagnostic only. The two ASCII fixtures are independently captured PR
# artifacts and are not in the wheel, source archive, or recipient ZIP.
_PEER_V2 = {
    "Windows": ("b95b3163b4e358167ecb3c1e7301ce5be5beef55e6e9002737262a7cfc2e6ad0", "b715620d6fd36fdff8945af6aad3615232d3e66c9d17afac844dc7ab719cc01a"),
    "Linux": ("d68c2d1ce05e9b3603722f69c6990bd55040e0410c9953ef3545d58dfdc7483d", "dbec6d7f572e09b872f8e675bbd78b968c51f4834f5b7d41e2f4c6ecf2b5c4d5"),
}


def _open_v2_sample(writer: str, work: Path) -> tuple[Path, Path, dict]:
    """Restore the exact original line endings; never serialize a substitute."""
    import base64
    import zlib

    packet = ROOT / "quality" / f"peer-{writer.lower()}.txt"
    if packet.is_symlink() or packet.stat().st_size > 512_000:
        raise ValueError("Unexpected diagnostic input")
    header, *lines = packet.read_bytes().splitlines()
    header_hash, original_hash = _PEER_V2[writer]
    if sha256(header).hexdigest() != header_hash:
        raise ValueError("Unexpected peer GUI marker")
    marker = _decode_evidence(header)
    size = marker["byte_count"]
    if (
        marker["origin"] != "garage-review-reopen"
        or marker["system"] != writer
        or marker["commit"] != "fd1835dd6b04a0668f7ae740752b7fbe5618ce18"
        or not 0 < size <= 2_100_000
        or marker["file_sha256"] != original_hash
    ):
        raise ValueError("Unrecognized peer GUI receipt")
    compressed = base64.b64decode(b"".join(lines), validate=True)
    stream = zlib.decompressobj()
    original = stream.decompress(compressed, size + 1)
    if (
        not stream.eof or stream.unconsumed_tail or stream.unused_data
        or len(original) != size or sha256(original).hexdigest() != original_hash
    ):
        raise ValueError("Peer lap differs from the original GUI bytes")
    source, receipt = work / "record.json", work / "marker.json"
    for path, raw in ((source, original), (receipt, header)):
        with path.open("xb") as handle:
            handle.write(raw)
        if path.read_bytes() != raw:
            raise ValueError("Short peer diagnostic write")
    return source, receipt, marker


def _observe_v2_laps(outside: Path, output: Path, wheel: dict) -> None:
    """Observe each captured writer independently on this installed reader."""
    python = outside / "wheel" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    script = ROOT / "quality/peer_observer.py"
    argv = [str(python), "-I", "-B", str(script)]
    checks: dict[str, bool] = {}
    pair_args: list[str] = []
    stamps = {}
    receiver = os.environ["RUNNER_OS"]
    # A numerical refusal by one writer must not hide the other observation.
    for writer in _PEER_V2:
        work = outside / writer
        work.mkdir()
        record, receipt, pin = _open_v2_sample(writer, work)
        prefix = "lap-v2-" + writer.lower()
        before = _report_stamp(record)
        stamps[record] = before, pin["file_sha256"]
        result = work / "out"
        try:
            run(
                [*argv, str(record), pin["run_id"], pin["file_sha256"], writer, str(result), str(receipt)],
                work, output / f"{prefix}.log", timeout=90, private_root=work, desktop_caches=True,
            )
        except RuntimeError:
            checks[writer] = False
        else:
            checks[writer] = True
        finally:
            for name in ("cli", "observation"):
                path = result / f"{name}.json"
                if path.is_file() and not path.is_symlink() and path.stat().st_size <= 512_000:
                    with (output / f"{prefix}-{name}.json").open("xb") as dest:
                        dest.write(path.read_bytes())
        if before != _report_stamp(record) or sha256(record.read_bytes()).hexdigest() != pin["file_sha256"]:
            raise ValueError("Replay altered a captured input")
        observation = output / f"{prefix}-observation.json"
        if observation.is_file():
            row = _decode_evidence(observation.read_bytes())
            if (
                row["reader_system"] != receiver or row["reader_build"] != wheel
                or any(pin[k] != value for k, value in row["observed"].items())
            ):
                raise ValueError("Unexpected installed reader or peer identity")
            pair_args.extend((str(record), str(observation)))
        else:
            checks[writer] = False
        if not (output / f"{prefix}-cli.json").is_file():
            checks[writer] = False

    checks["pair"] = False
    if len(pair_args) == 4:
        work = outside / "compare"
        work.mkdir()
        paired = work / "pair.json"
        try:
            run(
                [*argv, "--pair", *pair_args, str(paired)],
                work, output / "lap-v2-pair.log", timeout=30, private_root=work, desktop_caches=True,
            )
        except RuntimeError:
            checks["pair"] = False
        else:
            checks["pair"] = paired.is_file()
        finally:
            if paired.is_file() and not paired.is_symlink() and paired.stat().st_size <= 512_000:
                with (output / "lap-v2-pair.json").open("xb") as dest:
                    dest.write(paired.read_bytes())
            else:
                checks["pair"] = False
    for path, (before, expected) in stamps.items():
        if _report_stamp(path) != before or sha256(path.read_bytes()).hexdigest() != expected:
            raise ValueError("Paired observations altered a captured input")
    with (output / "lap-v2-status.json").open("x", encoding="utf-8") as stream:
        json.dump({"reader": receiver, "checks": checks}, stream, sort_keys=True, allow_nan=False)
    if not all(checks.values()):
        raise RuntimeError(f"Peer replay diagnostic did not pass. Inspect lap-v2 logs and reports: {checks}")


def verify(output: Path, *, desktop: bool) -> dict:
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    artifacts = output / "artifacts"
    run(
        [sys.executable, "-m", "build", "--outdir", str(artifacts)],
        ROOT,
        output / "build.log",
    )
    packages = {
        "wheel": next(artifacts.glob("*.whl")),
        "sdist": next(artifacts.glob("*.tar.gz")),
    }
    probe = output / "probe.py"
    probe.write_text(PROBE, encoding="utf-8")
    results = {}
    bootstrap_fused = None
    desktop_stamps = {}
    # The spaces/non-ASCII directory and unrelated CWD exercise real installers
    # and installed code. Only these owned temporary environments are removed.
    with TemporaryDirectory(prefix="lapsim package λ ") as temporary:
        outside = Path(temporary)
        # Surface recipient startup failures before running the long reference suites.
        extracted = outside / "source space λ"
        extracted.mkdir()
        with tarfile.open(packages["sdist"]) as archive:
            archive.extractall(extracted, filter="data")
        source = next(path for path in extracted.iterdir() if path.is_dir())
        if desktop:
            # The editable bootstrap uses the extracted sdist's own capture.
            capture = source / ".lapsim-source-info.json"
            bootstrap_source = _decode_evidence(capture.read_bytes())["source_sha256"]
        windows_lifecycle = None
        recipient_zip = None
        parallel_references = desktop and os.name == "nt"
        if parallel_references:
            # Only the on-disk CMD/desktop lane uses the ZIP. The separate pip
            # install below still consumes the original sdist archive.
            source, recipient_zip = _recipient_zip(source, outside)
            if recipient_zip["source_sha256"] != bootstrap_source:
                raise RuntimeError("Windows kit and sdist source identities differ")
            _windows_quickstart(source, output, installed=False)

        # Keep both pip installs serial, outside the extraction. Do not warm
        # the shipped CMD's cache by provisioning these two environments first.
        cache_args = ["--cache-dir", str(outside / "package-pip-cache")] if parallel_references else []
        interpreters: dict[str, Path] = {}
        for kind, package in packages.items():
            environment = outside / kind
            venv.EnvBuilder(with_pip=True).create(environment)
            python = environment / (
                "Scripts/python.exe" if os.name == "nt" else "bin/python"
            )
            run(
                [
                    str(python),
                    "-I",
                    "-m",
                    "pip",
                    "--isolated",
                    "install",
                    "--no-user",
                    "--prefix",
                    str(environment),
                    "--disable-pip-version-check",
                    "--no-input",
                    *cache_args,
                    "--constraint",
                    str(ROOT / "requirements-build.lock"),
                    str(package),
                ],
                outside,
                output / (kind + "-install.log"),
            )
            report = output / (kind + "-diagnostics.json")
            run(
                [
                    str(python),
                    "-I",
                    str(probe),
                    str(report),
                    str(output / (kind + "-native")),
                ],
                outside,
                output / (kind + "-runtime.log"),
                timeout=90,
            )
            results[kind] = json.loads(report.read_text(encoding="utf-8"))
            if parallel_references:
                interpreters[kind] = python
            else:
                results[kind]["reference_suite"] = _reference_suite(kind, python, outside, output)
                if desktop:
                    inputs, stamp = _installed_desktop(
                        kind, python, outside, output, results[kind]["source"]["source_sha256"]
                    )
                    results[kind].update(inputs)
                    desktop_stamps[output / (kind + "-desktop.json")] = stamp
        if parallel_references:
            from windows_launch import exercise

            # The shipped plain CMD still creates the extraction's first .venv.
            # All visible lifecycle checks follow the join, never inside it.
            references: dict = {}
            scope = _windows_references(interpreters["wheel"], interpreters["sdist"], output, references)
            windows_lifecycle = exercise(source, first_setup_scope=scope)
            sources = {kind: results[kind]["source"]["source_sha256"] for kind in interpreters}
            reports = _windows_desktops(interpreters, sources, output)
            for kind, (inputs, stamp) in reports.items():
                results[kind]["reference_suite"] = references[kind]
                results[kind].update(inputs)
                desktop_stamps[output / (kind + "-desktop.json")] = stamp
        assert (
            results["wheel"]["source"]["source_sha256"]
            == results["sdist"]["source"]["source_sha256"]
        )
        if desktop and (
            results["wheel"]["recipient_grid_inputs"]
            != results["sdist"]["recipient_grid_inputs"]
        ):
            raise RuntimeError("Wheel and sdist imported-course inputs differ")
        if desktop and (
            results["wheel"]["catalog_grid_inputs"]
            != results["sdist"]["catalog_grid_inputs"]
        ):
            raise RuntimeError("Wheel and sdist catalog-course inputs differ")
        if desktop and (
            results["wheel"]["fused_grid_inputs"]["identity"]
            != results["sdist"]["fused_grid_inputs"]["identity"]
        ):
            raise RuntimeError("Wheel and sdist fused-course declared inputs differ")
        launch = (
            ["--launch", "--desktop-self-test", str(output / "bootstrap-desktop.json")]
            if desktop
            else []
        )
        run(
            [sys.executable, str(source / "scripts/bootstrap.py"), *launch],
            outside,
            output / "bootstrap.log",
            timeout=420,
        )
        if desktop:
            desktop_report = output / "bootstrap-desktop.json"
            inputs, stamp = _desktop_grid_inputs(
                desktop_report, bootstrap_source, source_root=source
            )
            desktop_stamps[desktop_report] = stamp
            bootstrap_grid = inputs["recipient_grid_inputs"]
            if bootstrap_grid != results["wheel"]["recipient_grid_inputs"]:
                raise RuntimeError(
                    "Source bootstrap and wheel imported-course inputs differ"
                )
            bootstrap_catalog = inputs["catalog_grid_inputs"]
            if bootstrap_catalog != results["wheel"]["catalog_grid_inputs"]:
                raise RuntimeError(
                    "Source bootstrap and wheel catalog-course inputs differ"
                )
            bootstrap_fused = inputs["fused_grid_inputs"]
            if (
                bootstrap_fused["identity"]
                != results["wheel"]["fused_grid_inputs"]["identity"]
            ):
                raise RuntimeError(
                    "Source bootstrap and wheel fused-course declared inputs differ"
                )
            if os.name == "nt":
                # Repeat through the end-user CMD rather than treating a
                # successful Python bootstrap as proof of wrapper behavior.
                fresh = source / "quickstart.json"
                if fresh.exists():
                    raise RuntimeError("Quickstart output already exists")
                _windows_quickstart(source, output, installed=True)
                cmd_report = output / "windows-cmd-desktop.json"
                with cmd_report.open("xb") as stream:
                    stream.write(fresh.read_bytes())
                cmd_inputs, stamp = _desktop_grid_inputs(
                    cmd_report, bootstrap_source, source_root=source
                )
                desktop_stamps[cmd_report] = stamp
                if (
                    cmd_inputs["recipient_grid_inputs"] != bootstrap_grid
                    or cmd_inputs["catalog_grid_inputs"] != bootstrap_catalog
                    or cmd_inputs["fused_grid_inputs"]["identity"] != bootstrap_fused["identity"]
                ):
                    raise RuntimeError("Windows setup and bootstrap inputs differ")

            editable = source / ".venv" / (
                "Scripts/python.exe" if os.name == "nt" else "bin/python"
            )
            run(
                [str(editable), str(source / "scripts/check_desktop.py")],
                outside,
                output / "launcher-preflight.log",
                timeout=60,
            )
            run(
                [str(editable), "-I", "-B", str(source / "tests/test_desktop_switch_flow.py")],
                outside,
                output / "desktop-switch.log",
                timeout=180,
            )
            run(
                [str(editable), "-I", "-B", str(source / "tests/test_desktop_switch_flow.py"),
                 "--create-comparison"],
                outside,
                output / "desktop-create.log",
                timeout=80,
            )
            run(
                [str(editable), "-I", "-B", str(source / "tests/test_desktop_switch_flow.py"),
                 "--protect-edits"],
                outside,
                output / "desktop-edits.log",
                timeout=80,
            )
            run(
                [str(editable), "-I", "-B", str(source / "tests/test_desktop_switch_flow.py"),
                 "--garage-switch"],
                outside,
                output / "desktop-garage.log",
                timeout=80,
            )
            run(
                [str(editable), "-I", "-B", str(source / "tests/test_desktop_switch_flow.py"),
                 "--garage-close"],
                outside,
                output / "desktop-garage-close.log",
                timeout=80,
            )
            run(
                [str(editable), "-I", "-B", str(source / "tests/test_desktop_switch_flow.py"),
                 "--garage-delete"],
                outside,
                output / "desktop-garage-delete.log",
                timeout=80,
            )
            run(
                [str(editable), "-I", "-B", str(source / "tests/test_desktop_switch_flow.py"),
                 "--garage-current"],
                outside,
                output / "desktop-garage-current.log",
                timeout=80,
            )
            run(
                [str(editable), "-I", "-B", str(source / "tests/test_desktop_switch_flow.py"),
                 "--garage-review"],
                outside,
                output / "desktop-garage-reload.log",
                timeout=80,
            )
            run(
                [str(editable), "-I", "-B", str(source / "tests/test_desktop_switch_flow.py"),
                 "--centerline-setup"],
                outside,
                output / "desktop-centerline-setup.log",
                timeout=80,
            )
        marker = source / ".venv/.lapsim-ready.json"
        previous = (marker.read_bytes(), marker.stat().st_mtime_ns)
        run(
            [sys.executable, str(source / "scripts/bootstrap.py"), "--check"],
            outside,
            output / "bootstrap-offline.log",
            timeout=90,
            offline=True,
        )
        assert previous == (marker.read_bytes(), marker.stat().st_mtime_ns)
        if (
            desktop and os.environ.get("GITHUB_ACTIONS") == "true"
            and os.environ.get("GITHUB_EVENT_NAME") == "pull_request"
            and os.environ.get("GITHUB_REPOSITORY", "").casefold() == "lucaskazaki/lapsim"
            and os.environ.get("GITHUB_JOB") == "installed"
            and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
        ):
            _observe_v2_laps(outside, output, results["wheel"]["source"])
    # No second content read. Refuse observable replacements before success.
    for path, stamp in desktop_stamps.items():
        if _report_stamp(path) != stamp:
            raise RuntimeError(f"Desktop report changed after capture: {path.name}")
    summary = {
        "schema": "lapsim.actual-package-verification.v1",
        "status": "passed",
        "python": sys.version.split()[0],
        "desktop_checked": desktop,
        "environments": results,
        "source_identity_preserved_through_sdist": True,
        "source_bootstrap_from_non_ascii_snapshot": True,
        "offline_readonly_repeat": True,
        "windows_lifecycle": windows_lifecycle,
        "recipient_zip": recipient_zip,
        "windows_command_checks": True if desktop and os.name == "nt" else None,
        "desktop_switch_checked": True if desktop else None,
        "comparison_creation_checked": True if desktop else None,
        "lab_edits_checked": True if desktop else None,
        "garage_switch_checked": True if desktop else None,
        "garage_close_checked": True if desktop else None,
        "garage_delete_checked": True if desktop else None,
        "garage_current_checked": True if desktop else None,
        "garage_reload_checked": True if desktop else None,
        "centerline_setup_checked": True if desktop else None,
        "recipient_grid_inputs_match": True if desktop else None,
        "catalog_grid_inputs_match": True if desktop else None,
        "fused_grid_declared_inputs_match": True if desktop else None,
        "bootstrap_fused_grid_inputs": bootstrap_fused,
        "artifacts_published": False,
    }
    (output / "summary.json").write_text(
        json.dumps(summary, indent=2) + "\n", encoding="utf-8"
    )
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--desktop", action="store_true")
    args = parser.parse_args()
    print(json.dumps(verify(args.output_dir, desktop=args.desktop), indent=2))
