"""Recipient self-test must exercise the real imported-course desktop route."""

from collections.abc import Iterator
from hashlib import sha256
import json
from math import cos, pi, sin
import os
from pathlib import Path
from runpy import run_path
import tkinter as tk
from zipfile import ZIP_STORED, ZipFile

import pytest

from lapsim import desktop
from lapsim.courses.course_bundle import CourseBundle
from lapsim.courses.solver_grid import resample_track
from lapsim.experiments import RunRecord, default_run_directory
from lapsim.profiles import build_vehicle
from lapsim.ui.app import LapSimDesktop
from test_course_bundle import _manifest


def _windows_source_fixture(tmp_path):
    root = Path(__file__).resolve().parents[1]
    build = run_path(str(root / "quality/run_package_runtime.py"))["_recipient_zip"]
    source = tmp_path / "source"
    files = {}
    for name in (
        "setup_lapsim.cmd", "launch_lapsim.cmd", "pyproject.toml", "setup.py",
        "packaging/build_support.py", "scripts/bootstrap.py", "scripts/check_desktop.py",
        "scripts/run_desktop.py", "src/lapsim/__init__.py", "src/lapsim/ui/app.py",
        "src/lapsim/ui/dynamics_lab.py", "tests/test_desktop_switch_flow.py",
    ):
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        data = (root / name).read_bytes()
        path.write_bytes(data)
        files[name] = sha256(data).hexdigest()
    (source / "PKG-INFO").write_bytes(b"excluded")
    return build, source, files


def _capture_sources(source, files):
    digest = sha256(json.dumps(files, sort_keys=True, separators=(",", ":")).encode())
    capture = {
        "build_kind": "installed_python_resource_bundle",
        "code_commit": "a" * 40,
        "dirty_worktree": False,
        "source_sha256": digest.hexdigest(),
        "files_sha256": files,
    }
    (source / ".lapsim-source-info.json").write_bytes(json.dumps(capture).encode())
    return capture


def test_windows_recipient_zip_is_reproducible_and_exact(tmp_path):
    build, source, files = _windows_source_fixture(tmp_path)
    payloads = []
    for order in (files, dict(reversed(files.items()))):
        capture = _capture_sources(source, order)
        folder = tmp_path / f"kit λ {len(payloads)}"
        folder.mkdir()
        root, receipt = build(source, folder)
        assert root == folder / "recipient/LapSim"
        archive = folder / "LapSim.zip"
        payloads.append(archive.read_bytes())
        assert receipt["sha256"] == sha256(payloads[-1]).hexdigest()
        assert receipt["size"] == len(payloads[-1])
        assert receipt["source_count"] == len(files)
        assert receipt["source_sha256"] == capture["source_sha256"]
        assert receipt["capture_sha256"] == sha256((root / ".lapsim-source-info.json").read_bytes()).hexdigest()
        assert receipt["manifest_sha256"] == sha256((root.parent / "SHA256SUMS.txt").read_bytes()).hexdigest()
        with ZipFile(archive) as kit:
            names = {"READ-ME-FIRST.txt", "SHA256SUMS.txt", "LapSim/.lapsim-source-info.json"}
            names.update("LapSim/" + name for name in files)
            assert kit.namelist() == sorted(names)
            assert all(i.compress_type == ZIP_STORED for i in kit.infolist())
            assert json.loads(kit.read("LapSim/.lapsim-source-info.json")) == capture
            sums = kit.read("SHA256SUMS.txt").decode().splitlines()
            assert sums == [
                f"{sha256(kit.read(name)).hexdigest()}  {name}"
                for name in sorted(names - {"SHA256SUMS.txt"})
            ]
        assert not (root / "PKG-INFO").exists() and not (root / ".venv").exists()
        for name in files:
            assert (root / name).read_bytes() == (source / name).read_bytes()
    assert payloads[0] == payloads[1]


@pytest.mark.parametrize("fault", [
    "missing", "changed", "digest", "dirty", "numeric_commit", "../outside", "a\\b", "C:/evil",
    "a/CON.txt", "a/name:ads", "a/.", "a/b ", ".venv/bin/python",
    "src/data.egg-info/PKG-INFO", "LAUNCH_LAPSIM.CMD",
])
def test_windows_recipient_zip_refuses_unsafe_source_before_writing(tmp_path, fault):
    build, source, files = _windows_source_fixture(tmp_path)
    if fault == "missing":
        del files["launch_lapsim.cmd"]
    elif fault == "changed":
        (source / "launch_lapsim.cmd").write_bytes(b"changed")
    elif fault not in ("digest", "dirty", "numeric_commit"):
        files[fault] = files["launch_lapsim.cmd"]
    capture = _capture_sources(source, files)
    if fault in ("digest", "dirty", "numeric_commit"):
        if fault == "digest":
            capture["source_sha256"] = "0" * 64
        elif fault == "numeric_commit":
            capture["code_commit"] = 10**39
        else:
            capture["dirty_worktree"] = True
        (source / ".lapsim-source-info.json").write_bytes(json.dumps(capture).encode())
    with pytest.raises(ValueError):
        build(source, tmp_path)
    assert not (tmp_path / "LapSim.zip").exists() and not (tmp_path / "recipient").exists()


@pytest.mark.parametrize(
    "mode", ["pass", "skipped", "timeout", "both_fail", "setup_failure", "interrupt", "setup_timeout"]
)
def test_windows_installed_references_are_joined_and_isolated(tmp_path, monkeypatch, mode):
    """Exercise the coordinator only. Installed CI runs the real 538-test commands."""
    import subprocess
    from threading import Barrier, Event
    from types import SimpleNamespace

    path = Path(__file__).resolve().parents[1] / "quality/run_package_runtime.py"
    scope = run_path(str(path))["_windows_references"]
    python = {kind: tmp_path / kind / "python.exe" for kind in ("wheel", "sdist")}
    success = {"tests": 538, "failures": 0, "errors": 0, "skipped": 0}
    ready, failed = Barrier(3, timeout=5), Event()
    started, finished, reports = {}, {}, {}
    installation = RuntimeError("CMD installation failed")
    interrupted = KeyboardInterrupt()
    expired = subprocess.TimeoutExpired("wheel", 120)

    def launch(argv, *, cwd, env, stdout, stderr, timeout, check):
        kind = Path(argv[0]).parent.name
        assert argv[:6] == [str(python[kind]), "-X", "utf8", "-I", "-B", "-c"]
        assert "controller/reference" in argv[6] and "discover" in argv[6]
        assert timeout == 120 and check is False and stderr == subprocess.STDOUT
        assert Path(stdout.name) == tmp_path / f"{kind}-reference.log"
        target = tmp_path / f"{kind}-reference.json"
        assert Path(argv[7]) == target
        assert env["TEMP"] == env["TMP"] == env["TMPDIR"]
        assert env["USERPROFILE"] == env["HOME"] == env["LOCALAPPDATA"] == env["APPDATA"]
        started[kind] = (cwd, Path(env["TEMP"]), Path(env["HOME"]))
        assert all(d.is_dir() for d in started[kind])
        ready.wait()
        if mode in {"setup_failure", "interrupt", "setup_timeout"}:
            assert failed.wait(5)
        if mode in {"timeout", "both_fail", "setup_timeout"}:
            if kind == "wheel":
                failed.set()
                raise expired
            assert failed.wait(5)
        skipped = int(kind == "sdist" and mode == "skipped")
        target.write_text(json.dumps({**success, "skipped": skipped}))
        finished[kind] = True
        return SimpleNamespace(returncode=int(kind == "sdist" and mode == "both_fail"))

    # Keep the observer local to the loaded verifier, not global subprocess users.
    facade = SimpleNamespace(run=launch, STDOUT=subprocess.STDOUT)
    monkeypatch.setitem(scope.__wrapped__.__globals__, "subprocess", facade)

    def pair(*arguments):
        with scope(*arguments, reports):
            ready.wait()  # Both real coordinator threads are inside their private runs.
            assert not reports
            if mode in {"setup_failure", "interrupt", "setup_timeout"}:
                failed.set()
                raise interrupted if mode == "interrupt" else installation
        return reports

    args = python["wheel"], python["sdist"], tmp_path
    if mode == "pass":
        assert pair(*args) == {"wheel": success, "sdist": success}
    elif mode == "skipped":
        with pytest.raises(AssertionError):
            pair(*args)
    elif mode == "setup_failure":
        with pytest.raises(RuntimeError) as caught:
            pair(*args)
        assert caught.value is installation
    elif mode == "interrupt":
        with pytest.raises(KeyboardInterrupt) as caught:
            pair(*args)
        assert caught.value is interrupted
    elif mode == "setup_timeout":
        with pytest.raises(ExceptionGroup) as caught:
            pair(*args)
        assert caught.value.exceptions == (installation, expired)
    elif mode == "timeout":
        with pytest.raises(subprocess.TimeoutExpired) as caught:
            pair(*args)
        assert caught.value is expired
    else:
        with pytest.raises(ExceptionGroup) as caught:
            pair(*args)
        first, second = caught.value.exceptions
        assert first is expired and isinstance(second, RuntimeError) and "sdist-reference.log" in str(second)
    if mode != "pass":
        assert not reports
    if mode in {"setup_failure", "interrupt"}:
        assert set(finished) == set(python)
    assert finished.get("sdist") and set(started) == set(python)
    assert set(started["sdist"]).isdisjoint(started["wheel"])
    assert all(not d.exists() for paths in started.values() for d in paths)


@pytest.mark.parametrize("mode", ["pass", "timeout", "both_fail", "bad_report", "changed", "interrupt"])
def test_windows_installed_desktops_capture_before_join(tmp_path, monkeypatch, mode):
    """Only the coordinator is under test here. Hosted CI supplies the real Tk processes."""
    import subprocess
    from threading import Barrier, Event
    from types import SimpleNamespace

    path = Path(__file__).resolve().parents[1] / "quality/run_package_runtime.py"
    api = run_path(str(path))
    pair = api["_windows_desktops"]
    validate = api["_desktop_grid_inputs"]
    python = {kind: tmp_path / kind / "python.exe" for kind in ("wheel", "sdist")}
    sources = {"wheel": "a" * 64, "sdist": "b" * 64}
    ready, wheel_done = Barrier(2, timeout=5), Event()
    expired = subprocess.TimeoutExpired("wheel", 300)
    interrupted = KeyboardInterrupt()
    private, captured, finished = {}, [], []

    def launch(argv, *, cwd, env, stdout, stderr, timeout, check):
        kind = Path(argv[0]).parent.name
        report = tmp_path / f"{kind}-desktop.json"
        assert argv == [str(python[kind]), "-X", "utf8", "-I", "-m", "lapsim.desktop", "--self-test", str(report)]
        assert timeout == 300 and check is False and stderr == subprocess.STDOUT
        assert Path(stdout.name) == tmp_path / f"{kind}-desktop.log"
        assert " " in cwd.name and "λ" in cwd.name and cwd.is_dir()
        assert env["TEMP"] == env["TMP"] == env["TMPDIR"]
        assert env["USERPROFILE"] == env["HOME"] == env["LOCALAPPDATA"] == env["APPDATA"]
        names = ("TEMP", "HOME", "XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "MPLCONFIGDIR")
        private[kind] = {cwd, *(Path(env[key]) for key in names)}
        assert len(private[kind]) == 7 and all(p.is_dir() and p.parent == cwd.parent for p in private[kind])
        ready.wait()
        if kind == "wheel" and mode in {"timeout", "both_fail", "interrupt"}:
            wheel_done.set()
            raise interrupted if mode == "interrupt" else expired
        if kind == "sdist":
            assert wheel_done.wait(5), "Wheel report must be read before the second writer exits"
            if mode == "changed":
                (tmp_path / "wheel-desktop.json").write_bytes(b"replaced")
        report.write_bytes(b"{}")
        finished.append(kind)
        return SimpleNamespace(returncode=int(kind == "sdist" and mode == "both_fail"))

    def capture(path, expected_source):
        kind = path.name.split("-")[0]
        try:
            assert kind in finished and expected_source == sources[kind]
            assert path == tmp_path / f"{kind}-desktop.json" and path.read_bytes() == b"{}"
            captured.append(kind)
            if kind == "wheel" and mode == "bad_report":
                return validate(path, expected_source)  # reject the incomplete document
            return {"source": expected_source}, api["_report_stamp"](path)
        finally:
            if kind == "wheel":
                wheel_done.set()

    monkeypatch.setitem(pair.__globals__, "subprocess", SimpleNamespace(run=launch, STDOUT=subprocess.STDOUT))
    monkeypatch.setitem(pair.__globals__, "_desktop_grid_inputs", capture)
    args = python, sources, tmp_path
    if mode == "pass":
        reports = pair(*args)
        assert {k: v[0]["source"] for k, v in reports.items()} == sources
    elif mode == "both_fail":
        with pytest.raises(ExceptionGroup) as caught:
            pair(*args)
        first, second = caught.value.exceptions
        assert first is expired and isinstance(second, RuntimeError) and "sdist-desktop.log" in str(second)
    elif mode == "interrupt":
        with pytest.raises(KeyboardInterrupt) as caught:
            pair(*args)
        assert caught.value is interrupted
    elif mode == "timeout":
        with pytest.raises(subprocess.TimeoutExpired) as caught:
            pair(*args)
        assert caught.value is expired
    else:
        reason = "Invalid wheel-desktop.json" if mode == "bad_report" else "changed during the pair"
        with pytest.raises(RuntimeError, match=reason):
            pair(*args)
    assert "sdist" in finished
    assert captured == ([] if mode == "both_fail" else ["sdist"] if mode in {"timeout", "interrupt"}
                        else ["wheel", "sdist"])
    assert private["wheel"].isdisjoint(private["sdist"])
    assert all(not p.exists() for paths in private.values() for p in paths)


@pytest.fixture
def app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[LapSimDesktop]:
    for name in ("LOCALAPPDATA", "XDG_DATA_HOME"):
        monkeypatch.setenv(name, str(tmp_path / "user-data"))
    try:
        root = tk.Tk()
    except tk.TclError as error:
        pytest.skip(f"Tk display unavailable: {error}")
    root.withdraw()
    try:
        yield LapSimDesktop(root)
    finally:
        root.destroy()


def test_recipient_imported_grid_uses_actual_save_and_replay(
    app: LapSimDesktop,
    tmp_path: Path,
) -> None:
    report = desktop._check_imported_course_grid(app, tmp_path / "case")
    assert report["status"] == "passed"
    source = report["fixture"]["geometry"]
    assert len(source["curvature_per_m"]) == 32
    assert source["distance_m"] == [20.0 * pi * index / 32 for index in range(33)]
    cases = report["cases"]
    assert [row["requested_maximum_cell_length_m"] for row in cases] == [5.0, 0.5]
    assert [row["cell_count"] for row in cases] == [32, 128]
    for row, subdivisions in zip(cases, (1, 4), strict=True):
        geometry = row["geometry"]
        assert geometry["closed"] is True
        assert geometry["curvature_per_m"] == [0.1] * row["cell_count"]
        for field in ("distance_m", "x_m", "y_m"):
            assert geometry[field][::subdivisions] == source[field]
        for distance, x, y in zip(
            geometry["distance_m"],
            geometry["x_m"],
            geometry["y_m"],
            strict=True,
        ):
            assert x == pytest.approx(10.0 * sin(distance / 10.0), rel=0.0, abs=1e-12)
            assert y == pytest.approx(
                10.0 * (1.0 - cos(distance / 10.0)), rel=0.0, abs=1e-12
            )
        assert row["expected_inputs_sha256"] == row["recorded_inputs_sha256"]
        expected = row["expected_inputs"]
        assert expected["settings"]["profile_id"] == "repository_baseline"
        assert expected["settings"]["driver"] == {"torque_request_fraction": 0.8}
        assert expected["settings"]["conditions"]["road_grip_multiplier"] == 1.0
        assert (
            expected["settings"]["solver"]["path_constraint_settings"]["maximum_passes"]
            == 120
        )
        assert expected["settings"]["endurance_config"]["starting_speed_mps"] is None
        record_path = default_run_directory() / f"{row['record_run_id']}.json"
        raw = record_path.read_bytes()
        assert len(raw) == row["record_bytes"]
        assert sha256(raw).hexdigest() == row["record_sha256"]
        loaded = RunRecord.load(record_path).to_dict()
        assert loaded["settings"]["track"]["geometry"] == geometry
        assert (
            loaded["settings"]["track"]["source_course"]["bundle_sha256"]
            == report["fixture"]["bundle_sha256"]
        )
        assert (
            loaded["configuration"]["effective_vehicle_config"]
            == expected["effective_vehicle_config"]
        )
        assert row["record_unchanged"] is True
        assert row["replay"]["model_agreement"] is True
        assert row["replay"]["replay_completed"] is True
    assert cases[0]["geometry_sha256"] != cases[1]["geometry_sha256"]
    assert cases[0]["expected_inputs_sha256"] != cases[1]["expected_inputs_sha256"]


def test_recipient_self_test_rejects_generic_resampler(
    app: LapSimDesktop,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "lapsim.ui.app.solver_track_for_course",
        lambda _course, track, step: resample_track(track, step),
    )
    with pytest.raises(
        RuntimeError, match="Recipient grid cell count or curvature is incorrect"
    ):
        desktop._check_imported_course_grid(app, tmp_path / "wrong-grid")


def test_recipient_self_test_rejects_different_effective_profile(
    app: LapSimDesktop,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        app,
        "_vehicle_for_profile",
        lambda *_args: build_vehicle("prius_2026_le"),
    )
    with pytest.raises(RuntimeError, match=r"inputs|configuration|profile"):
        desktop._check_imported_course_grid(app, tmp_path / "wrong-profile")


@pytest.mark.parametrize("raise_inside", [False, True])
def test_self_test_user_storage_restores_environment_and_existing_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    raise_inside: bool,
) -> None:
    previous = tmp_path / "existing user"
    previous.mkdir()
    saved = previous / "saved.json"
    saved.write_text(json.dumps({"user": "preserve"}), encoding="utf-8")
    before = saved.read_bytes(), saved.stat().st_mtime_ns
    monkeypatch.setenv("LOCALAPPDATA", str(previous))
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    original_cwd = Path.cwd()
    visited = None
    caught = False
    try:
        with desktop._self_test_user_storage() as storage:
            visited = storage
            assert storage.is_dir()
            for name in ("LOCALAPPDATA", "XDG_DATA_HOME"):
                assert Path(os.environ[name]).is_relative_to(storage)
            assert default_run_directory().is_relative_to(storage)
            if raise_inside:
                raise RuntimeError("injected failure")
    except RuntimeError as error:
        caught = True
        assert raise_inside and str(error) == "injected failure"
    assert caught == raise_inside
    assert visited is not None and not visited.exists()
    assert os.environ["LOCALAPPDATA"] == str(previous)
    assert "XDG_DATA_HOME" not in os.environ
    assert Path.cwd() == original_cwd
    assert (saved.read_bytes(), saved.stat().st_mtime_ns) == before


@pytest.mark.parametrize("artifact_kind", ["course_bundle", "run_record"])
def test_atomic_save_keeps_normal_destination_when_temporary_path_is_long(
    tmp_path: Path,
    artifact_kind: str,
) -> None:
    if artifact_kind == "course_bundle":
        source = tmp_path / "short-course.json"
        source.write_text(json.dumps(_manifest(), allow_nan=False), encoding="utf-8")
    else:
        source = Path(__file__).parent / "fixtures" / "legacy_browser_grid_v2.json"
    source_before = source.read_bytes(), source.stat().st_mtime_ns
    if artifact_kind == "course_bundle":
        artifact = CourseBundle.load(source)
        loader = CourseBundle.load
    else:
        artifact = RunRecord.load(source)
        loader = RunRecord.load
    expected = artifact.to_dict()

    # Bound the owned parent and filename components on POSIX as well as Windows.
    root = tmp_path.resolve()
    parent = root / ("p" * max(1, 80 - len(str(root)) - 1))
    parent.mkdir()
    leaf_length = 245 - len(str(parent)) - 1
    assert leaf_length >= 10 and leaf_length + 37 <= 255
    destination = parent / ("s" * (leaf_length - len(".json")) + ".json")
    assert len(str(destination)) == 245
    assert not str(destination).startswith("\\\\?\\")
    prospective_temporary = destination.with_name(f"{destination.name}.{'0' * 32}.tmp")
    assert len(str(prospective_temporary)) == 282
    assert parent.is_dir() and not destination.exists()

    saved = artifact.save(destination)
    assert saved == destination
    assert not str(saved).startswith("\\\\?\\")
    loaded = loader(saved)
    assert loaded.to_dict() == expected
    if isinstance(artifact, CourseBundle):
        assert isinstance(loaded, CourseBundle)
        assert loaded.bundle_sha256 == artifact.bundle_sha256
        assert loaded.geometry_sha256 == artifact.geometry_sha256
    else:
        assert isinstance(loaded, RunRecord)
        assert loaded.run_id == artifact.run_id
    assert not tuple(parent.glob(destination.name + ".*.tmp"))
    assert (source.read_bytes(), source.stat().st_mtime_ns) == source_before


def _catalog_demo_expected_geometry() -> dict:
    # Independent declared segments: 240 straight cells and four 38-cell arcs.
    counts = (80, 38, 40, 38, 80, 38, 40, 38)
    lengths = (40.0, 6 * pi, 20.0, 6 * pi, 40.0, 6 * pi, 20.0, 6 * pi)
    points = (
        lambda u: (u, 0.0),
        lambda u: (40 + 12 * sin(u / 12), 12 - 12 * cos(u / 12)),
        lambda u: (52.0, 12 + u),
        lambda u: (40 + 12 * cos(u / 12), 32 + 12 * sin(u / 12)),
        lambda u: (40 - u, 44.0),
        lambda u: (-12 * sin(u / 12), 32 + 12 * cos(u / 12)),
        lambda u: (-12.0, 32 - u),
        lambda u: (-12 * cos(u / 12), 12 - 12 * sin(u / 12)),
    )
    distance, x, y, curvature = [0.0], [0.0], [0.0], []
    offset = 0.0
    for segment, (count, length, point) in enumerate(
        zip(counts, lengths, points, strict=True)
    ):
        for index in range(1, count + 1):
            local = index * length / count
            distance.append(offset + local)
            px, py = point(local)
            x.append(px)
            y.append(py)
        curvature.extend([0.0 if segment % 2 == 0 else 1 / 12] * count)
        offset += length
    return {
        "closed": True,
        "distance_m": distance,
        "x_m": x,
        "y_m": y,
        "curvature_per_m": curvature,
    }


def test_recipient_catalog_demo_selects_saves_loads_and_replays(
    app: LapSimDesktop,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lapsim.experiments import lap_replay
    from lapsim.experiments.lap_replay import LapReplayReport
    from lapsim.profiles import snapshot_vehicle_config

    vehicle, profile = build_vehicle("repository_baseline")
    expected_config = snapshot_vehicle_config(vehicle)
    expected_model_config = profile.to_dict()["model_config"]
    selected = []
    replay_reports: list[LapReplayReport] = []
    original_replay = lap_replay.replay_lap_record
    original_select = (
        LapSimDesktop._select_course
    )  # Unbound function, no GUI retention.

    def select(instance: LapSimDesktop, label: str) -> None:
        selected.append(label)
        original_select(instance, label)

    def capture_replay(path: str | Path) -> LapReplayReport:
        replay_report = original_replay(path)
        replay_reports.append(replay_report)
        return replay_report

    with monkeypatch.context() as patch:
        patch.setattr(LapSimDesktop, "_select_course", select)
        patch.setattr(lap_replay, "replay_lap_record", capture_replay)
        report = desktop._check_catalog_course_grid(app)
    assert selected == ["Synthetic loop · AI demo"]
    assert len(replay_reports) == 1
    assert (
        app.course_spec.course_id
        == report["course_id"]
        == "synthetic_rounded_rectangle_v1"
    )
    assert report["status"] == "passed"
    source = report["source"]
    assert source["selected_course_id"] == report["course_id"]
    assert source["source_kind"] == "synthetic"
    assert source["revision"] == "generator_v1"
    assert (
        source["source_generator"] == "lapsim.ui.course_catalog._synthetic_demo_track"
    )
    assert source["boundary_status"] == "absent"
    assert source["bundle_id"] is source["bundle_sha256"] is None
    assert source["coordinate_frame"] == "analytic_local_cartesian_xy_m"
    geometry = report["source_geometry"]
    independent = _catalog_demo_expected_geometry()
    assert geometry["closed"] is True
    assert geometry["curvature_per_m"] == independent["curvature_per_m"]
    assert len(geometry["curvature_per_m"]) == 240 + 4 * 38 == 392
    for field in ("distance_m", "x_m", "y_m"):
        assert geometry[field] == pytest.approx(independent[field], rel=0, abs=1e-12)
    encoded = json.dumps(
        geometry, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    source_hash = sha256(encoded.encode()).hexdigest()
    assert source["source_geometry_sha256"] == source_hash
    (row,) = report["cases"]
    assert row["requested_maximum_cell_length_m"] == 5.0
    assert row["cell_count"] == 392
    assert row["geometry"] == geometry
    assert row["geometry_sha256"] == source_hash
    expected = row["expected_inputs"]
    assert expected["settings"]["track"]["id"] == report["course_id"]
    assert expected["settings"]["track"]["source_course"] == source
    assert expected["settings"]["solver"]["requested_maximum_cell_length_m"] == 5.0
    assert expected["settings"]["driver"] == {"torque_request_fraction": 0.8}
    assert expected["settings"]["conditions"]["road_grip_multiplier"] == 1.0
    assert expected["settings"]["endurance_config"]["starting_speed_mps"] is None
    assert expected["selected_profile_id"] == "repository_baseline"
    assert expected["effective_vehicle_config"] == expected_config
    assert expected["base_vehicle_config"] == expected_model_config
    input_hash = sha256(
        json.dumps(
            expected, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
    ).hexdigest()
    assert input_hash == row["expected_inputs_sha256"] == row["recorded_inputs_sha256"]
    path = default_run_directory() / f"{row['record_run_id']}.json"
    before = path.read_bytes(), path.stat().st_mtime_ns
    record = RunRecord.load(path)
    document = record.to_dict()
    assert record.run_id == row["record_run_id"]
    assert len(before[0]) == row["record_bytes"]
    assert sha256(before[0]).hexdigest() == row["record_sha256"]
    assert document["settings"] == expected["settings"]
    assert document["configuration"]["effective_vehicle_config"] == expected_config
    assert (
        document["configuration"]["base_profile_manifest"]["model_config"]
        == expected_model_config
    )
    assert row["record_unchanged"] is True
    replay = row["replay"]
    assert replay["model_agreement"] is replay["replay_completed"] is True
    assert replay["run_id"] == record.run_id
    assert replay["recorded_sample_count"] == replay["replayed_sample_count"] == 392
    assert not replay["mismatch_reasons"]
    assert replay == replay_reports[0].to_dict()
    assert replay["metrics"] and all(
        metric["passed"] and metric["maximum_absolute_error"] == 0
        for metric in replay["metrics"]
    )
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before


def _catalog_consumer():
    import importlib.util

    path = Path(__file__).resolve().parents[1] / "quality/run_package_runtime.py"
    spec = importlib.util.spec_from_file_location("catalog_package_consumer", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module._catalog_grid_identity


def _catalog_digest(value):
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return sha256(encoded.encode("utf-8")).hexdigest()


def _seal_catalog_inputs(row):
    digest = _catalog_digest(row["expected_inputs"])
    row["expected_inputs_sha256"] = row["recorded_inputs_sha256"] = digest


def _catalog_report(context="wheel"):
    """Synthetic decoded report. No files, GUI, saved run or replay are required."""
    course = "synthetic_rounded_rectangle_v1"
    geometry = _catalog_demo_expected_geometry()
    pin = _catalog_digest(geometry)
    source = {
        "metadata_version": 1,
        "selected_course_id": course,
        "source_geometry_sha256": pin,
        "source_geometry_hash_scope": (
            "canonical loaded closed/distance_m/x_m/y_m/curvature_per_m"
        ),
        "source_kind": "synthetic",
        "revision": "generator_v1",
        "source_generator": "lapsim.ui.course_catalog._synthetic_demo_track",
        "boundary_status": "absent",
        "coordinate_frame": "analytic_local_cartesian_xy_m",
        "bundle_id": None,
        "bundle_sha256": None,
        "bundle_hash_scope": None,
    }
    settings = {
        "track": {
            "id": course,
            "closed": True,
            "cell_count": 392,
            "length_m": geometry["distance_m"][-1],
            "source_course": source,
            "geometry": geometry,
            "geometry_sha256": pin,
        },
        "solver": {
            "requested_maximum_cell_length_m": 5.0,
            "path_constraint_settings": {"example": 1},
        },
        "profile_id": "repository_baseline",
        "profile_label": "Recipient grid self-test",
        "driver": {"torque_request_fraction": 0.8},
        "conditions": {
            "road_grip_multiplier": 1.0,
            "source": "assumed_uniform_surface_sensitivity",
        },
        "endurance_config": {"starting_speed_mps": None, "laps": 1},
    }
    vehicle = {
        "fields": {
            "mass_kg": 300.0,
            "tire": {"fields": {"road_grip_multiplier": 1.0}},
        }
    }
    run_id = _catalog_digest(["run", context])
    row = {
        "requested_maximum_cell_length_m": 5.0,
        "cell_count": 392,
        "geometry": geometry,
        "geometry_sha256": pin,
        "expected_inputs": {
            "settings": settings,
            "selected_profile_id": "repository_baseline",
            "effective_vehicle_config": vehicle,
            "base_vehicle_config": vehicle,
        },
        "starting_speed": {"configured_override_mps": None, "resolved_mps": 3.0},
        "record_run_id": run_id,
        "record_sha256": _catalog_digest(["file", context]),
        "record_bytes": 1024,
        "record_unchanged": True,
        "replay": {
            "run_id": run_id,
            "model_agreement": True,
            "replay_completed": True,
            "recorded_sample_count": 392,
            "replayed_sample_count": 392,
            "mismatch_reasons": [],
            "provenance_warnings": ["Synthetic fixture only"],
        },
    }
    _seal_catalog_inputs(row)
    report = {
        "status": "passed",
        "checks": {"catalog_course_grid": True},
        "recipient_catalog_grid": {
            "status": "passed",
            "course_id": course,
            "source": source,
            "source_geometry": geometry,
            "cases": [row],
        },
    }
    # The package reader sees independent objects after JSON decoding.
    return json.loads(json.dumps(report))


def _read_catalog(report):
    before = json.dumps(report, allow_nan=False)
    consume = _catalog_consumer()
    try:
        return consume(report)
    finally:
        assert json.dumps(report, allow_nan=False) == before


def _reject_catalog(report):
    with pytest.raises(RuntimeError, match="Recipient catalog-grid report is invalid"):
        _read_catalog(report)


def test_catalog_consumer_rejects_rehashed_inner_one_metre() -> None:
    report = _catalog_report()
    grid = report["recipient_catalog_grid"]
    row = grid["cases"][0]
    settings = row["expected_inputs"]["settings"]
    settings["solver"]["requested_maximum_cell_length_m"] = 1.0
    _seal_catalog_inputs(row)
    assert row["requested_maximum_cell_length_m"] == 5.0
    assert row["cell_count"] == settings["track"]["cell_count"] == 392
    assert row["geometry"] == settings["track"]["geometry"] == grid["source_geometry"]
    _reject_catalog(report)


@pytest.mark.parametrize(
    "section, field, value",
    [
        pytest.param("solver", "requested_maximum_cell_length_m", 1.0, id="step"),
        pytest.param("driver", "torque_request_fraction", 0.7, id="request"),
    ],
)
def test_catalog_consumer_rejects_identical_wrong_inputs_in_all_packages(
    section, field, value
) -> None:
    reports = [_catalog_report(k) for k in ("wheel", "sdist", "bootstrap")]
    pins = set()
    for report in reports:
        row = report["recipient_catalog_grid"]["cases"][0]
        row["expected_inputs"]["settings"][section][field] = value
        _seal_catalog_inputs(row)
        pins.add(row["recorded_inputs_sha256"])
    assert len(pins) == 1
    for report in reports:
        _reject_catalog(report)


def test_catalog_consumer_rejects_rehashed_mass_in_all_packages() -> None:
    reports = [_catalog_report(k) for k in ("wheel", "sdist", "bootstrap")]
    pins = set()
    for report in reports:
        row = report["recipient_catalog_grid"]["cases"][0]
        inputs = row["expected_inputs"]
        base = inputs["base_vehicle_config"]["fields"]
        effective = inputs["effective_vehicle_config"]["fields"]
        assert base["mass_kg"] == effective["mass_kg"] == 300.0
        effective["mass_kg"] += 1.0
        assert base["mass_kg"] == 300.0 and effective["mass_kg"] == 301.0
        _seal_catalog_inputs(row)
        pin = _catalog_digest(inputs)
        assert row["expected_inputs_sha256"] == row["recorded_inputs_sha256"] == pin
        pins.add(pin)
    assert len(pins) == 1
    for report in reports:
        with pytest.raises(RuntimeError, match="effective vehicle differs from base"):
            _read_catalog(report)


def test_catalog_consumer_compares_canonical_vehicle_values() -> None:
    report = _catalog_report()
    row = report["recipient_catalog_grid"]["cases"][0]
    inputs = row["expected_inputs"]
    # Python equality hides the difference between 300 and 300.0.
    inputs["effective_vehicle_config"]["fields"]["mass_kg"] = 300
    assert inputs["effective_vehicle_config"] == inputs["base_vehicle_config"]
    _seal_catalog_inputs(row)
    with pytest.raises(RuntimeError, match="effective vehicle differs from base"):
        _read_catalog(report)


def test_catalog_consumer_permits_grip_only_without_changing_inputs() -> None:
    report = _catalog_report()
    original = _read_catalog(report)
    row = report["recipient_catalog_grid"]["cases"][0]
    inputs = row["expected_inputs"]
    base = inputs["base_vehicle_config"]["fields"]
    base["tire"]["fields"]["road_grip_multiplier"] = 0.9
    _seal_catalog_inputs(row)
    # The local comparison must leave the full declared input identity intact.
    observed = _read_catalog(report)
    assert observed["cases"][0]["inputs_sha256"] == _catalog_digest(inputs)
    assert observed != original


def test_catalog_consumer_rejects_replay_from_another_saved_run() -> None:
    report = _catalog_report("wheel")
    row = report["recipient_catalog_grid"]["cases"][0]
    other = _catalog_report("sdist")["recipient_catalog_grid"]["cases"][0]
    assert other["record_run_id"] != row["record_run_id"]
    row["replay"] = other["replay"]
    _reject_catalog(report)


def test_catalog_consumer_keeps_record_identity_local() -> None:
    reports = [_catalog_report(k) for k in ("wheel", "sdist", "bootstrap")]
    rows = [r["recipient_catalog_grid"]["cases"][0] for r in reports]
    for name in ("record_run_id", "record_sha256"):
        assert len({row[name] for row in rows}) == 3
    grid = reports[0]["recipient_catalog_grid"]
    expected = {
        "course_id": grid["course_id"],
        "source": grid["source"],
        "source_geometry_sha256": rows[0]["geometry_sha256"],
        "cases": [
            {
                "requested_maximum_cell_length_m": 5.0,
                "cell_count": 392,
                "geometry_sha256": rows[0]["geometry_sha256"],
                "inputs_sha256": rows[0]["expected_inputs_sha256"],
            }
        ],
    }
    for report in reports:
        assert _read_catalog(report) == expected


def test_catalog_consumer_still_compares_unrecognized_inputs() -> None:
    report = _catalog_report()
    original = _read_catalog(report)
    row = report["recipient_catalog_grid"]["cases"][0]
    row["expected_inputs"]["settings"]["solver"]["future_parameter"] = 7
    _seal_catalog_inputs(row)
    assert _read_catalog(report) != original


def _change_catalog_field(target, path, value):
    *parents, key = path.split(".")
    for name in parents:
        target = target[name]
    target[key] = value


@pytest.mark.parametrize(
    "path, value",
    [
        pytest.param("track.id", "another_course", id="track-id"),
        pytest.param("track.cell_count", 391, id="track-count"),
        pytest.param("track.cell_count", 392.0, id="track-float-count"),
        pytest.param("track.length_m", 392, id="track-length"),
        pytest.param("track.closed", 1, id="track-closed"),
        pytest.param("track.geometry_sha256", "a" * 64, id="track-hash"),
        pytest.param(
            "track.source_course.revision",
            "another_revision",
            id="track-source",
        ),
        pytest.param("track.geometry.closed", 1, id="track-shape"),
        pytest.param("profile_id", "prius_2026_le", id="wrong-profile"),
        pytest.param("conditions.road_grip_multiplier", 0.8, id="wrong-grip"),
        pytest.param("conditions.road_grip_multiplier", True, id="boolean-grip"),
        pytest.param(
            "conditions.source",
            "assumed_cellwise_surface_sensitivity",
            id="wrong-source",
        ),
        pytest.param(
            "conditions.cell_road_grip_multiplier",
            [1.0] * 392,
            id="grip-vector",
        ),
        pytest.param("endurance_config.starting_speed_mps", 0, id="explicit-start"),
        pytest.param("endurance_config.laps", 2, id="wrong-laps"),
    ],
)
def test_catalog_consumer_rejects_wrong_setting(path, value) -> None:
    report = _catalog_report()
    row = report["recipient_catalog_grid"]["cases"][0]
    _change_catalog_field(row["expected_inputs"]["settings"], path, value)
    _seal_catalog_inputs(row)
    _reject_catalog(report)


@pytest.mark.parametrize(
    "path, value",
    [
        pytest.param("starting_speed.configured_override_mps", 0, id="override"),
        pytest.param("starting_speed.resolved_mps", -1, id="bad-resolved"),
        pytest.param(
            "expected_inputs.selected_profile_id",
            "prius_2026_le",
            id="selected-profile",
        ),
        pytest.param("requested_maximum_cell_length_m", 1, id="outer-step"),
        pytest.param("cell_count", 391, id="outer-count"),
        pytest.param("geometry.closed", 1, id="outer-shape"),
        pytest.param("expected_inputs_sha256", "a" * 64, id="stale-expected"),
        pytest.param("recorded_inputs_sha256", "b" * 64, id="stale-recorded"),
        pytest.param("record_sha256", "bad", id="bad-record-hash"),
        pytest.param("record_bytes", 0, id="empty-file"),
        pytest.param("record_unchanged", False, id="changed-record"),
        pytest.param("replay.recorded_sample_count", 391, id="recorded-count"),
        pytest.param("replay.replayed_sample_count", 393, id="replayed-count"),
        pytest.param("replay.replayed_sample_count", 392.0, id="float-count"),
        pytest.param("replay.mismatch_reasons", ["mismatch"], id="reasons"),
        pytest.param("replay.mismatch_reasons", None, id="null-reasons"),
        pytest.param("replay.replay_completed", False, id="incomplete"),
        pytest.param("replay.model_agreement", False, id="disagreement"),
    ],
)
def test_catalog_consumer_rejects_wrong_receipt(path, value) -> None:
    report = _catalog_report()
    row = report["recipient_catalog_grid"]["cases"][0]
    _change_catalog_field(row, path, value)
    if path == "expected_inputs.selected_profile_id":
        _seal_catalog_inputs(row)
        with pytest.raises(RuntimeError, match="catalog vehicle, driver, grip"):
            _read_catalog(report)
    else:
        _reject_catalog(report)


@pytest.mark.parametrize("channel", ["distance_m", "x_m", "y_m", "curvature_per_m"])
def test_catalog_consumer_rejects_resealed_demo_geometry(channel: str) -> None:
    report = _catalog_report()
    grid = report["recipient_catalog_grid"]
    row = grid["cases"][0]
    track = row["expected_inputs"]["settings"]["track"]
    for geometry in (grid["source_geometry"], row["geometry"], track["geometry"]):
        geometry[channel][12] += 0.01
    pin = _catalog_digest(grid["source_geometry"])
    grid["source"]["source_geometry_sha256"] = pin
    track["source_course"]["source_geometry_sha256"] = pin
    track["geometry_sha256"] = row["geometry_sha256"] = pin
    _seal_catalog_inputs(row)
    _reject_catalog(report)


def test_catalog_consumer_rejects_matching_invalid_run_ids() -> None:
    report = _catalog_report()
    row = report["recipient_catalog_grid"]["cases"][0]
    row["record_run_id"] = row["replay"]["run_id"] = "z" * 64
    _reject_catalog(report)


def test_catalog_consumer_rejects_effective_tire_mismatch() -> None:
    report = _catalog_report()
    row = report["recipient_catalog_grid"]["cases"][0]
    fields = row["expected_inputs"]["effective_vehicle_config"]["fields"]
    fields["tire"]["fields"]["road_grip_multiplier"] = 0.9
    _seal_catalog_inputs(row)
    _reject_catalog(report)


def test_recipient_catalog_rejects_catalog_only_generic_grid(
    app: LapSimDesktop,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lapsim.ui.course_catalog import solver_track_for_course

    observed_cells = []

    def catalog_only_generic(course_id, track, step):
        if course_id == "synthetic_rounded_rectangle_v1":
            wrong = resample_track(track, step)
            observed_cells.append(wrong.cell_count)
            return wrong
        return solver_track_for_course(course_id, track, step)

    with monkeypatch.context() as patch:
        patch.setattr("lapsim.ui.app.solver_track_for_course", catalog_only_generic)
        imported = desktop._check_imported_course_grid(
            app, tmp_path / "imported-control"
        )
        assert imported["status"] == "passed"
        assert [row["cell_count"] for row in imported["cases"]] == [32, 128]
        with pytest.raises(
            RuntimeError,
            match="Recipient catalog grid cell count or curvature is incorrect",
        ):
            desktop._check_catalog_course_grid(app)
    assert observed_cells == [40]


def _fused_coarse_source_oracle():
    import csv
    from fractions import Fraction

    from lapsim.ui.simulation import ENDURANCE_TRACK_PATH

    path = ENDURANCE_TRACK_PATH
    with path.open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    stations = [Fraction(row["distance_m"]) for row in rows]
    assert stations == [Fraction(index, 2) for index in range(1979)]
    assert rows[-1]["curvature_per_m"] == ""
    curvature = [Fraction(row["curvature_per_m"]) for row in rows[:-1]]
    coarse_stations = [Fraction(index * 5) for index in range(198)]
    coarse_stations.append(Fraction(989))
    indices = [int(station * 2) for station in coarse_stations]
    weighted = []
    for lower, upper, first, stop in zip(
        coarse_stations[:-1],
        coarse_stations[1:],
        indices[:-1],
        indices[1:],
        strict=True,
    ):
        turn = sum(
            (
                curvature[index] * (stations[index + 1] - stations[index])
                for index in range(first, stop)
            ),
            Fraction(0),
        )
        weighted.append(float(turn / (upper - lower)))
    source_geometry = {
        "closed": True,
        "distance_m": [float(value) for value in stations],
        "x_m": [float(row["x_m"]) for row in rows],
        "y_m": [float(row["y_m"]) for row in rows],
        "curvature_per_m": [float(value) for value in curvature],
    }
    coarse = {
        "closed": True,
        "distance_m": [float(value) for value in coarse_stations],
        "x_m": [float(rows[index]["x_m"]) for index in indices],
        "y_m": [float(rows[index]["y_m"]) for index in indices],
        "curvature_per_m": weighted,
    }
    wrong = tuple(float(curvature[index]) for index in indices[:-1])
    assert len(weighted) == len(wrong) == 198
    assert coarse["distance_m"][-1] - coarse["distance_m"][-2] == 4.0
    assert all(
        abs(start_sample - mean) > 1e-12
        for start_sample, mean in zip(wrong, weighted, strict=True)
    )
    return path, source_geometry, coarse, wrong


def _assert_fused_coarse_channels(geometry, oracle) -> None:
    assert geometry["closed"] is True
    assert len(geometry["curvature_per_m"]) == 198
    for name in ("distance_m", "x_m", "y_m"):
        assert geometry[name] == oracle[name]
    for observed, expected in zip(
        geometry["curvature_per_m"],
        oracle["curvature_per_m"],
        strict=True,
    ):
        assert observed == pytest.approx(expected, rel=0.0, abs=1e-12)


def test_recipient_fused_coarse_selects_saves_loads_and_replays(
    app: LapSimDesktop,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from math import isfinite

    from lapsim.experiments import LapRunSettings, lap_replay
    from lapsim.experiments.lap_replay import LapReplayReport
    from lapsim.profiles import snapshot_vehicle_config
    from lapsim.ui import course_catalog
    from lapsim.ui.simulation import (
        apply_uniform_road_grip,
        endurance_run_config,
        path_solver_settings,
    )

    app._select_course("Synthetic loop · AI demo")
    assert app.course_spec.course_id == "synthetic_rounded_rectangle_v1"
    initial_source = json.loads(app.course_source_json)
    assert initial_source["selected_course_id"] == app.course_spec.course_id
    assert initial_source["source_kind"] == "synthetic"
    assert initial_source["source_generator"] == (
        "lapsim.ui.course_catalog._synthetic_demo_track"
    )
    check_fused = desktop._check_fused_course_grid
    path, source_geometry, oracle, _wrong = _fused_coarse_source_oracle()
    files = (path, path.with_suffix(".json"))
    source_before = {
        source: (source.read_bytes(), source.stat().st_mtime_ns) for source in files
    }
    selected, frozen, policies = [], [], []
    replay_reports: list[LapReplayReport] = []
    original_select = LapSimDesktop._select_course
    original_worker = LapSimDesktop._calculate_single
    original_resolve = course_catalog.resolve_solver_grid
    original_replay = lap_replay.replay_lap_record

    def select(instance: LapSimDesktop, label: str) -> None:
        selected.append(label)
        original_select(instance, label)

    def resolve(track, step_m, *, coherent_arcs):
        policies.append((step_m, coherent_arcs))
        return original_resolve(track, step_m, coherent_arcs=coherent_arcs)

    def worker(instance, profile_id, profile_name, setup, step_m, torque, grip):
        assert profile_id == "repository_baseline" and setup is None
        assert profile_name == "Recipient grid self-test"
        assert (step_m, torque, grip) == (5.0, 0.8, 1.0)
        assert instance.course_spec.course_id == "team_endurance_fused_gnss_imu"
        source = json.loads(instance.course_source_json)
        resolved = course_catalog.solver_track_for_course(
            instance.course_spec.course_id, instance.track, step_m
        )
        geometry = {
            "closed": resolved.closed,
            "distance_m": list(resolved.distance_m),
            "x_m": list(resolved.x_m),
            "y_m": list(resolved.y_m),
            "curvature_per_m": list(resolved.curvature_per_m),
        }
        _assert_fused_coarse_channels(geometry, oracle)
        vehicle, manifest = build_vehicle(profile_id)
        apply_uniform_road_grip(vehicle, grip)
        settings = LapRunSettings.from_track(
            resolved,
            track_id=instance.course_spec.course_id,
            solver_step_m=step_m,
            solver_settings=path_solver_settings(vehicle),
            torque_request_fraction=torque,
            road_grip_multiplier=grip,
            endurance_config=endurance_run_config(vehicle),
            profile_id=profile_id,
            profile_label=profile_name,
            source_course=source,
        ).to_dict()
        inputs = json.loads(
            json.dumps(
                {
                    "settings": settings,
                    "effective_vehicle_config": snapshot_vehicle_config(vehicle),
                    "base_vehicle_config": manifest.to_dict()["model_config"],
                    "selected_profile_id": profile_id,
                },
                allow_nan=False,
            )
        )
        frozen.append((source, geometry, inputs))
        return original_worker(
            instance, profile_id, profile_name, setup, step_m, torque, grip
        )

    def capture_replay(record_path: str | Path) -> LapReplayReport:
        result = original_replay(record_path)
        replay_reports.append(result)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(LapSimDesktop, "_select_course", select)
        patch.setattr(LapSimDesktop, "_calculate_single", worker)
        patch.setattr(course_catalog, "resolve_solver_grid", resolve)
        patch.setattr(lap_replay, "replay_lap_record", capture_replay)
        report = check_fused(app, maximum_cell_lengths_m=(5.0,))
    assert selected == ["Fused GNSS/IMU · default"]
    assert policies and all(value == (5.0, False) for value in policies)
    assert len(frozen) == len(replay_reports) == 1
    source, resolved_geometry, inputs = frozen[0]
    assert report["status"] == "passed"
    assert (
        report["course_id"]
        == app.course_spec.course_id
        == "team_endurance_fused_gnss_imu"
    )
    assert report["source"] == source == json.loads(app.course_source_json)
    assert source != initial_source
    assert source["metadata_version"] == 1
    assert source["selected_course_id"] == report["course_id"]
    assert source["source_kind"] == "recorded_fusion_unverified"
    assert source["revision"] == "legacy_unversioned"
    assert source["coordinate_frame"] == "legacy_map_registered_xy_unknown_origin"
    assert source["boundary_status"] == "absent"
    assert source["source_geometry_hash_scope"] == (
        "canonical loaded closed/distance_m/x_m/y_m/curvature_per_m"
    )
    assert (
        source["bundle_id"]
        is source["bundle_sha256"]
        is source["bundle_hash_scope"]
        is None
    )
    assert source["source_artifact_sha256"] == {
        "fused_csv": sha256(source_before[path][0]).hexdigest(),
        "fusion_metadata_json": sha256(
            source_before[path.with_suffix(".json")][0]
        ).hexdigest(),
    }
    assert report["source_geometry"] == source_geometry
    assert (
        source["source_geometry_sha256"]
        == sha256(
            json.dumps(
                source_geometry, sort_keys=True, separators=(",", ":"), allow_nan=False
            ).encode()
        ).hexdigest()
    )
    assert {
        "closed": app.track.closed,
        "distance_m": list(app.track.distance_m),
        "x_m": list(app.track.x_m),
        "y_m": list(app.track.y_m),
        "curvature_per_m": list(app.track.curvature_per_m),
    } == source_geometry
    (row,) = report["cases"]
    assert row["requested_maximum_cell_length_m"] == 5.0 and row["cell_count"] == 198
    _assert_fused_coarse_channels(row["geometry"], oracle)
    assert row["geometry"] == resolved_geometry
    assert (
        row["geometry_sha256"]
        == sha256(
            json.dumps(
                resolved_geometry,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ).encode()
        ).hexdigest()
    )
    assert row["expected_inputs"] == inputs
    assert inputs["settings"]["solver"]["requested_maximum_cell_length_m"] == 5.0
    assert inputs["settings"]["driver"] == {"torque_request_fraction": 0.8}
    assert inputs["settings"]["conditions"]["road_grip_multiplier"] == 1.0
    assert inputs["settings"]["endurance_config"]["starting_speed_mps"] is None
    assert inputs["settings"]["track"]["source_course"] == source
    assert (
        row["expected_inputs_sha256"]
        == row["recorded_inputs_sha256"]
        == sha256(
            json.dumps(
                inputs, sort_keys=True, separators=(",", ":"), allow_nan=False
            ).encode()
        ).hexdigest()
    )
    record_path = default_run_directory() / f"{row['record_run_id']}.json"
    before = record_path.read_bytes(), record_path.stat().st_mtime_ns
    record = RunRecord.load(record_path)
    document = record.to_dict()
    assert record.run_id == row["record_run_id"]
    assert (
        len(before[0]) == row["record_bytes"]
        and sha256(before[0]).hexdigest() == row["record_sha256"]
    )
    assert document["settings"] == inputs["settings"]
    assert (
        document["configuration"]["effective_vehicle_config"]
        == inputs["effective_vehicle_config"]
    )
    assert (
        document["configuration"]["base_profile_manifest"]["model_config"]
        == inputs["base_vehicle_config"]
    )
    assert (
        document["configuration"]["selected_profile_id"]
        == inputs["selected_profile_id"]
    )
    assert row["record_unchanged"] is True
    assert row["starting_speed"]["configured_override_mps"] is None
    assert (
        isfinite(row["starting_speed"]["resolved_mps"])
        and row["starting_speed"]["resolved_mps"] >= 0.0
    )
    assert (
        row["starting_speed"]["resolved_mps"]
        == document["result"]["starting_speed_mps"]
    )
    replay = row["replay"]
    assert replay == replay_reports[0].to_dict()
    assert replay["model_agreement"] is replay["replay_completed"] is True
    assert replay["run_id"] == record.run_id
    assert replay["recorded_sample_count"] == replay["replayed_sample_count"] == 198
    assert not replay["mismatch_reasons"] and replay["metrics"]
    for metric in replay["metrics"]:
        assert metric["passed"] is True
        assert metric["maximum_absolute_error"] is not None
        assert isfinite(metric["maximum_absolute_error"]) and isfinite(
            metric["tolerance"]
        )
        assert metric["maximum_absolute_error"] == 0.0 <= metric["tolerance"]
    assert (record_path.read_bytes(), record_path.stat().st_mtime_ns) == before
    assert {
        source: (source.read_bytes(), source.stat().st_mtime_ns) for source in files
    } == source_before


def test_recipient_fused_coarse_rejects_worker_start_sample_curvature(
    app: LapSimDesktop,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace

    from lapsim.ui import app as app_module

    check_fused = desktop._check_fused_course_grid
    path, _source_geometry, oracle, wrong_curvature = _fused_coarse_source_oracle()
    files = (path, path.with_suffix(".json"))
    source_before = {
        source: (source.read_bytes(), source.stat().st_mtime_ns) for source in files
    }
    original = app_module.solver_track_for_course
    original_worker = LapSimDesktop._calculate_single
    injected = []
    worker_calls = []

    def worker(instance, *args, **kwargs):
        worker_calls.append(True)
        return original_worker(instance, *args, **kwargs)

    def wrong_worker_grid(course_id, track, step_m):
        resolved = original(course_id, track, step_m)
        if course_id == "team_endurance_fused_gnss_imu" and step_m == 5.0:
            assert worker_calls == [True]
            assert resolved.cell_count == 198 and resolved.closed is True
            for name in ("distance_m", "x_m", "y_m"):
                assert list(getattr(resolved, name)) == oracle[name]
            changed = replace(resolved, curvature_per_m=wrong_curvature)
            assert changed.distance_m == resolved.distance_m
            assert changed.x_m == resolved.x_m and changed.y_m == resolved.y_m
            assert changed.cell_count == resolved.cell_count
            injected.append(changed.curvature_per_m)
            return changed
        return resolved

    with monkeypatch.context() as patch:
        patch.setattr(LapSimDesktop, "_calculate_single", worker)
        patch.setattr(app_module, "solver_track_for_course", wrong_worker_grid)
        with pytest.raises(
            RuntimeError,
            match="Recipient fused grid cell count or curvature is incorrect",
        ):
            check_fused(app, maximum_cell_lengths_m=(5.0,))
    assert injected == [wrong_curvature]
    assert worker_calls == [True]
    assert {
        source: (source.read_bytes(), source.stat().st_mtime_ns) for source in files
    } == source_before


def _fused_consumer_report() -> dict:
    from copy import deepcopy

    path, source_geometry, geometry, _wrong = _fused_coarse_source_oracle()

    def digest(value):
        return sha256(
            json.dumps(
                value, sort_keys=True, separators=(",", ":"), allow_nan=False
            ).encode()
        ).hexdigest()

    source = {
        "metadata_version": 1,
        "selected_course_id": "team_endurance_fused_gnss_imu",
        "source_geometry_sha256": digest(source_geometry),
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
        "source_artifact_sha256": {
            "fused_csv": sha256(path.read_bytes()).hexdigest(),
            "fusion_metadata_json": sha256(
                path.with_suffix(".json").read_bytes()
            ).hexdigest(),
        },
    }
    inputs = {
        "settings": {
            "track": {
                "id": source["selected_course_id"],
                "cell_count": 198,
                "length_m": 989.0,
                "closed": True,
                "geometry": deepcopy(geometry),
                "geometry_sha256": digest(geometry),
                "source_course": deepcopy(source),
            },
            "solver": {
                "requested_maximum_cell_length_m": 5.0,
                "future_solver_key": {"value": 7},
            },
            "endurance_config": {"laps": 1},
            "driver": {"torque_request_fraction": 0.8},
            "conditions": {"road_grip_multiplier": 1.0},
        },
        "effective_vehicle_config": {"future_effective_key": [1, 2]},
        "base_vehicle_config": {"future_base_key": {"tag": "fixture"}},
        "selected_profile_id": "repository_baseline",
        "future_top_level_key": {"do_not_drop": True},
    }
    report = {
        "status": "passed",
        "checks": {"fused_course_grid": True},
        "build": None,
        "frozen": False,
        "recipient_fused_grid": {
            "status": "passed",
            "course_id": source["selected_course_id"],
            "source": source,
            "source_geometry": source_geometry,
            "cases": [
                {
                    "requested_maximum_cell_length_m": 5.0,
                    "cell_count": 198,
                    "geometry": geometry,
                    "geometry_sha256": digest(geometry),
                    "expected_inputs": inputs,
                    "expected_inputs_sha256": digest(inputs),
                    "recorded_inputs_sha256": digest(inputs),
                    "record_unchanged": True,
                    "record_run_id": "1" * 64,
                    "replay": {
                        "run_id": "1" * 64,
                        "model_agreement": True,
                        "replay_completed": True,
                        "recorded_sample_count": 198,
                        "replayed_sample_count": 198,
                        "mismatch_reasons": [],
                        "provenance_warnings": ["Synthetic report fixture only"],
                        "metrics": [
                            {
                                "name": name,
                                "maximum_absolute_error": (
                                    0.005 if name == "driving_time_s" else 0.0
                                ),
                                "tolerance": tolerance,
                                "passed": True,
                            }
                            for name, tolerance in (
                                ("driving_time_s", 0.01),
                                ("lap_time_s", 0.01),
                                ("starting_speed_mps", 0.01),
                                ("ending_speed_mps", 0.01),
                                ("pack_energy_kwh", 1e-5),
                                ("final_state_of_charge", 1e-5),
                                ("sample_time_s", 0.01),
                                ("sample_distance_m", 1e-8),
                                ("speed_trace_mps", 0.01),
                                ("path_speed_ceiling_mps", 0.01),
                                ("controls.motor_torque_request_nm", 0.0),
                                ("controls.front_brake_pressure_psi", 0.0),
                                ("controls.rear_brake_pressure_psi", 0.0),
                                (
                                    "controls.rear_regenerative_brake_force_request_n",
                                    0.0,
                                ),
                                ("controls.steering_angle_rad", 0.0),
                                (
                                    "controls.front_regenerative_brake_force_request_n",
                                    0.0,
                                ),
                                ("tire.road_grip_multiplier", 0.0),
                            )
                        ],
                    },
                }
            ],
        },
    }
    fine = deepcopy(report["recipient_fused_grid"]["cases"][0])
    fine.update(
        requested_maximum_cell_length_m=0.5,
        cell_count=1978,
        geometry=deepcopy(source_geometry),
        record_run_id="3" * 64,
    )
    fine["expected_inputs"]["settings"]["track"]["cell_count"] = 1978
    fine["expected_inputs"]["settings"]["solver"]["requested_maximum_cell_length_m"] = (
        0.5
    )
    fine["replay"].update(
        run_id=fine["record_run_id"],
        recorded_sample_count=1978,
        replayed_sample_count=1978,
    )
    report["recipient_fused_grid"]["cases"].append(fine)
    _reseal_fused_consumer_report(report)
    return report


def _fused_consumer():
    import importlib.util

    path = Path(__file__).resolve().parents[1] / "quality/run_package_runtime.py"
    spec = importlib.util.spec_from_file_location("recipient_package_consumer", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module._fused_grid_identity


def _reseal_fused_consumer_report(report: dict) -> None:
    def digest(value):
        return sha256(
            json.dumps(
                value, sort_keys=True, separators=(",", ":"), allow_nan=False
            ).encode()
        ).hexdigest()

    for row in report["recipient_fused_grid"]["cases"]:
        row["geometry_sha256"] = digest(row["geometry"])
        track = row["expected_inputs"]["settings"]["track"]
        track["geometry"] = json.loads(json.dumps(row["geometry"]))
        track["geometry_sha256"] = row["geometry_sha256"]
        track["source_course"] = json.loads(
            json.dumps(report["recipient_fused_grid"]["source"])
        )
        row["expected_inputs_sha256"] = row["recorded_inputs_sha256"] = digest(
            row["expected_inputs"]
        )


@pytest.mark.parametrize("frozen", [False, True])
def test_fused_consumer_context_hashes_stay_local_and_inputs_are_not_mutated(
    frozen: bool,
) -> None:
    from copy import deepcopy
    from math import nextafter

    consume = _fused_consumer()
    first = _fused_consumer_report()
    original = deepcopy(first)
    baseline = consume(first)
    assert first == original
    second = deepcopy(first)
    source = second["recipient_fused_grid"]["source"]
    source["source_artifact_sha256"] = {
        "fused_csv": "a" * 64,
        "fusion_metadata_json": "b" * 64,
    }
    resource_hashes = {
        "analysis/data/track/gnss_imu_endurance_track.csv": "a" * 64,
        "analysis/data/track/gnss_imu_endurance_track.json": "b" * 64,
    }
    second["build"] = {
        "files_sha256": resource_hashes,
        "source_sha256": sha256(
            (
                json.dumps(resource_hashes, sort_keys=True)
                if frozen
                else json.dumps(resource_hashes, sort_keys=True, separators=(",", ":"))
            ).encode()
        ).hexdigest(),
    }
    second["frozen"] = frozen
    row = second["recipient_fused_grid"]["cases"][0]
    row["geometry"]["curvature_per_m"][0] = nextafter(
        row["geometry"]["curvature_per_m"][0], float("inf")
    )
    row["record_run_id"] = "2" * 64
    row["replay"]["run_id"] = row["record_run_id"]
    _reseal_fused_consumer_report(second)
    observed = consume(second)
    assert observed["identity"] == baseline["identity"]
    assert observed["observed"] != baseline["observed"]
    assert (
        observed["observed"]["cases"][0]["expected_inputs_sha256"]
        != baseline["observed"]["cases"][0]["expected_inputs_sha256"]
    )


@pytest.mark.parametrize("channel", ["distance_m", "x_m", "y_m", "curvature_per_m"])
def test_fused_consumer_rejects_truthfully_rehashed_wrong_geometry(
    channel: str,
) -> None:
    report = _fused_consumer_report()
    report["recipient_fused_grid"]["cases"][0]["geometry"][channel][1] += 0.01
    _reseal_fused_consumer_report(report)
    with pytest.raises(RuntimeError, match="independent cell oracle"):
        _fused_consumer()(report)


@pytest.mark.parametrize(
    "section",
    [
        "settings",
        "effective_vehicle_config",
        "base_vehicle_config",
        "future_top_level_key",
    ],
)
def test_fused_consumer_compares_unknown_configuration_keys(section: str) -> None:
    consume = _fused_consumer()
    report = _fused_consumer_report()
    before = consume(report)
    row = report["recipient_fused_grid"]["cases"][0]
    row["expected_inputs"][section]["new_unknown_key"] = {"must_compare": 42}
    _reseal_fused_consumer_report(report)
    assert consume(report)["identity"] != before["identity"]


@pytest.mark.parametrize(
    "fault",
    [
        "check",
        "recorded_hash",
        "resource_hash",
        "replay",
        "record_changed",
        "partial_count",
        "failed_metric",
        "null_error",
        "run_id",
        "mismatch",
        "no_metrics",
        "truncated_metrics",
        "duplicate_metric",
        "altered_tolerance",
    ],
)
def test_fused_consumer_rejects_incomplete_local_evidence(fault: str) -> None:
    report = _fused_consumer_report()
    row = report["recipient_fused_grid"]["cases"][0]
    if fault == "check":
        report["checks"].clear()
    elif fault == "recorded_hash":
        row["recorded_inputs_sha256"] = "0" * 64
    elif fault == "resource_hash":
        report["recipient_fused_grid"]["source"]["source_artifact_sha256"][
            "fused_csv"
        ] = "a" * 64
    elif fault == "replay":
        row["replay"]["model_agreement"] = False
    elif fault == "record_changed":
        row["record_unchanged"] = False
    elif fault == "partial_count":
        row["replay"]["replayed_sample_count"] = 197
    elif fault == "failed_metric":
        row["replay"]["metrics"][0]["passed"] = False
    elif fault == "null_error":
        row["replay"]["metrics"][0]["maximum_absolute_error"] = None
    elif fault == "run_id":
        row["replay"]["run_id"] = "another-run"
    elif fault == "mismatch":
        row["replay"]["mismatch_reasons"] = ["Contradictory local report"]
    elif fault == "no_metrics":
        row["replay"]["metrics"] = []
    elif fault == "truncated_metrics":
        row["replay"]["metrics"] = [row["replay"]["metrics"][2]]
    elif fault == "duplicate_metric":
        row["replay"]["metrics"].append(dict(row["replay"]["metrics"][0]))
    else:
        row["replay"]["metrics"][0].update(
            maximum_absolute_error=100.0, tolerance=1000.0
        )
    with pytest.raises(RuntimeError, match="Recipient fused-grid report is invalid"):
        _fused_consumer()(report)


def test_fused_consumer_binds_actual_source_root_before_normalizing(
    tmp_path: Path,
) -> None:
    consume = _fused_consumer()
    report = _fused_consumer_report()
    baseline = consume(report)
    path, _source, _geometry, _wrong = _fused_coarse_source_oracle()
    target = tmp_path / "analysis/data/track"
    target.mkdir(parents=True)
    for source in (path, path.with_suffix(".json")):
        original = source.read_bytes()
        lf = original.replace(b"\r\n", b"\n")
        changed = lf if original != lf else lf.replace(b"\n", b"\r\n")
        (target / source.name).write_bytes(changed)
    raw = report["recipient_fused_grid"]["source"]["source_artifact_sha256"]
    raw["fused_csv"] = sha256((target / path.name).read_bytes()).hexdigest()
    raw["fusion_metadata_json"] = sha256(
        (target / path.with_suffix(".json").name).read_bytes()
    ).hexdigest()
    _reseal_fused_consumer_report(report)
    with pytest.raises(RuntimeError, match="raw source hashes"):
        consume(report)
    observed = consume(report, source_root=tmp_path)
    assert observed["identity"] == baseline["identity"]
    assert (
        observed["observed"]["raw_source_sha256"]
        != baseline["observed"]["raw_source_sha256"]
    )


@pytest.mark.parametrize("field", ["curvature_per_m", "x_m"])
def test_fused_consumer_rejects_semantic_source_root_with_truthful_raw_hashes(
    field: str,
    tmp_path: Path,
) -> None:
    import csv

    path, _source, _geometry, _wrong = _fused_coarse_source_oracle()
    with path.open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    rows[0][field] = str(float(rows[0][field]) + 0.01)
    target = tmp_path / "analysis/data/track"
    target.mkdir(parents=True)
    with (target / path.name).open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    metadata = target / path.with_suffix(".json").name
    metadata.write_bytes(path.with_suffix(".json").read_bytes())
    report = _fused_consumer_report()
    raw = report["recipient_fused_grid"]["source"]["source_artifact_sha256"]
    raw["fused_csv"] = sha256((target / path.name).read_bytes()).hexdigest()
    raw["fusion_metadata_json"] = sha256(metadata.read_bytes()).hexdigest()
    _reseal_fused_consumer_report(report)
    # Raw hashes and full input hashes are truthful; the claimed264e source is not.
    with pytest.raises(RuntimeError, match="source geometry differs"):
        _fused_consumer()(report, source_root=tmp_path)


def test_recipient_fused_fine_preserves_source_and_replays_saved_record(
    app: LapSimDesktop,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from math import isfinite

    from lapsim.experiments import lap_replay

    path, source_geometry, _coarse, _wrong = _fused_coarse_source_oracle()
    files = (path, path.with_suffix(".json"))
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in files}
    replay_reports = []
    original_replay = lap_replay.replay_lap_record

    def replay(record_path):
        saved = Path(record_path)
        unchanged = saved.read_bytes(), saved.stat().st_mtime_ns
        result = original_replay(record_path)
        assert (saved.read_bytes(), saved.stat().st_mtime_ns) == unchanged
        replay_reports.append(result.to_dict())
        return result

    app._select_course("Synthetic loop · AI demo")
    with monkeypatch.context() as patch:
        patch.setattr(lap_replay, "replay_lap_record", replay)
        report = desktop._check_fused_course_grid(app)

    assert [c["requested_maximum_cell_length_m"] for c in report["cases"]] == [
        5.0,
        0.5,
    ]
    assert [c["cell_count"] for c in report["cases"]] == [198, 1978]
    assert report["source_geometry"] == source_geometry
    assert len(replay_reports) == 2
    fine = report["cases"][1]
    geometry = fine["geometry"]
    assert geometry["closed"] is True
    for name in ("distance_m", "x_m", "y_m"):
        assert geometry[name] == source_geometry[name]
    assert geometry["distance_m"] == [index * 0.5 for index in range(1979)]
    assert len(geometry["curvature_per_m"]) == 1978
    for value, expected in zip(
        geometry["curvature_per_m"], source_geometry["curvature_per_m"], strict=True
    ):
        assert value == pytest.approx(expected, rel=0.0, abs=1e-12)

    saved = default_run_directory() / f"{fine['record_run_id']}.json"
    record_object = RunRecord.load(saved)
    record = record_object.to_dict()
    inputs = fine["expected_inputs"]
    assert record["settings"] == inputs["settings"]
    assert inputs["settings"]["solver"]["requested_maximum_cell_length_m"] == 0.5
    assert inputs["settings"]["track"]["geometry"] == geometry
    assert inputs["settings"]["track"]["source_course"] == report["source"]
    assert inputs["selected_profile_id"] == "repository_baseline"
    assert (
        record["configuration"]["effective_vehicle_config"]
        == inputs["effective_vehicle_config"]
    )
    assert (
        record["configuration"]["base_profile_manifest"]["model_config"]
        == inputs["base_vehicle_config"]
    )
    assert (
        record["configuration"]["selected_profile_id"] == inputs["selected_profile_id"]
    )
    expected_hash = sha256(
        json.dumps(
            inputs, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
    ).hexdigest()
    assert (
        fine["expected_inputs_sha256"]
        == fine["recorded_inputs_sha256"]
        == expected_hash
    )
    assert fine["record_sha256"] == sha256(saved.read_bytes()).hexdigest()
    assert fine["record_bytes"] == saved.stat().st_size
    assert fine["record_unchanged"] is True
    assert fine["replay"] == replay_reports[1]
    replayed = fine["replay"]
    assert replayed["run_id"] == record_object.run_id == fine["record_run_id"]
    assert replayed["model_agreement"] is replayed["replay_completed"] is True
    assert (
        replayed["recorded_sample_count"] == replayed["replayed_sample_count"] == 1978
    )
    assert not replayed["mismatch_reasons"]
    assert (
        len({m["name"] for m in replayed["metrics"]}) == len(replayed["metrics"]) == 17
    )
    expected_tolerances = {
        metric["name"]: metric["tolerance"]
        for metric in _fused_consumer_report()["recipient_fused_grid"]["cases"][0][
            "replay"
        ]["metrics"]
    }
    assert {
        m["name"]: m["tolerance"] for m in replayed["metrics"]
    } == expected_tolerances
    assert all(
        m["passed"] is True
        and isfinite(m["maximum_absolute_error"])
        and 0.0 <= m["maximum_absolute_error"] <= m["tolerance"]
        for m in replayed["metrics"]
    )
    assert {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in files} == before


def test_recipient_fused_fine_rejects_refined_coarse_worker_grid(
    app: LapSimDesktop,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lapsim.ui import app as app_module

    path, source_geometry, _coarse, _wrong = _fused_coarse_source_oracle()
    files = (path, path.with_suffix(".json"))
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in files}
    original = app_module.solver_track_for_course
    original_worker = LapSimDesktop._calculate_single
    injected = []
    worker_requests = []

    def worker(instance, profile_id, profile_name, setup, step_m, *args):
        worker_requests.append(step_m)
        return original_worker(instance, profile_id, profile_name, setup, step_m, *args)

    def worker_grid(course_id, track, step_m):
        resolved = original(course_id, track, step_m)
        if course_id == "team_endurance_fused_gnss_imu" and step_m == 0.5:
            assert worker_requests == [5.0, 0.5]
            wrong = resample_track(original(course_id, track, 5.0), 0.5)
            assert resolved.cell_count == wrong.cell_count == 1978
            assert list(wrong.distance_m) == source_geometry["distance_m"]
            assert all(
                abs(value - expected) > 1e-12
                for value, expected in zip(
                    wrong.curvature_per_m,
                    source_geometry["curvature_per_m"],
                    strict=True,
                )
            )
            assert list(wrong.x_m) != source_geometry["x_m"]
            injected.append(wrong)
            return wrong
        return resolved

    with monkeypatch.context() as patch:
        patch.setattr(LapSimDesktop, "_calculate_single", worker)
        patch.setattr(app_module, "solver_track_for_course", worker_grid)
        with pytest.raises(
            RuntimeError,
            match="Recipient fused grid cell count or curvature is incorrect",
        ):
            desktop._check_fused_course_grid(app)
    assert len(injected) == 1
    assert worker_requests == [5.0, 0.5]
    assert {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in files} == before


def test_fused_consumer_dual_grid_validates_each_case_without_mutation() -> None:
    from copy import deepcopy

    report = _fused_consumer_report()
    before = deepcopy(report)
    result = _fused_consumer()(report)
    assert report == before
    assert [
        (row["requested_maximum_cell_length_m"], row["cell_count"])
        for row in result["identity"]["cases"]
    ] == [(5.0, 198), (0.5, 1978)]
    assert len(result["observed"]["cases"]) == 2
    for actual, expected in zip(
        result["observed"]["cases"],
        report["recipient_fused_grid"]["cases"],
        strict=True,
    ):
        assert actual["record_run_id"] == expected["record_run_id"]
        assert actual["replay"] == expected["replay"]
        assert actual["expected_inputs_sha256"] == expected["recorded_inputs_sha256"]


def test_fused_consumer_dual_grid_keeps_fine_rounding_contextual() -> None:
    from math import nextafter

    consume = _fused_consumer()
    report = _fused_consumer_report()
    before = consume(report)
    fine = report["recipient_fused_grid"]["cases"][1]
    fine["geometry"]["curvature_per_m"][0] = nextafter(
        fine["geometry"]["curvature_per_m"][0], float("inf")
    )
    _reseal_fused_consumer_report(report)
    after = consume(report)
    assert after["identity"] == before["identity"]
    assert after["observed"]["cases"][0] == before["observed"]["cases"][0]
    assert after["observed"]["cases"][1] != before["observed"]["cases"][1]


def test_fused_consumer_dual_grid_compares_fine_unknown_inputs() -> None:
    consume = _fused_consumer()
    report = _fused_consumer_report()
    before = consume(report)["identity"]["cases"]
    fine = report["recipient_fused_grid"]["cases"][1]
    fine["expected_inputs"]["settings"]["future_fine_key"] = {"must_compare": 42}
    _reseal_fused_consumer_report(report)
    after = consume(report)["identity"]["cases"]
    assert after[0] == before[0]
    assert after[1] != before[1]


@pytest.mark.parametrize(
    "fault",
    ["missing", "reversed", "extra", "duplicate", "count", "solver", "tolerance"],
)
def test_fused_consumer_dual_grid_rejects_incomplete_fine_evidence(fault: str) -> None:
    from copy import deepcopy

    report = _fused_consumer_report()
    cases = report["recipient_fused_grid"]["cases"]
    if fault == "missing":
        cases.pop()
    elif fault == "reversed":
        cases.reverse()
    elif fault == "extra":
        cases.append(deepcopy(cases[1]))
    elif fault == "duplicate":
        cases[1] = deepcopy(cases[0])
    elif fault == "count":
        cases[1]["replay"]["replayed_sample_count"] = 1977
    elif fault == "solver":
        cases[1]["expected_inputs"]["settings"]["solver"][
            "requested_maximum_cell_length_m"
        ] = 0.75
        _reseal_fused_consumer_report(report)
    elif fault == "tolerance":
        cases[1]["replay"]["metrics"][0]["tolerance"] = 0.02
    with pytest.raises(RuntimeError, match="Recipient fused-grid report is invalid"):
        _fused_consumer()(report)


@pytest.mark.parametrize("channel", ["distance_m", "x_m", "y_m", "curvature_per_m"])
def test_fused_consumer_dual_grid_rejects_resealed_fine_geometry(channel: str) -> None:
    report = _fused_consumer_report()
    report["recipient_fused_grid"]["cases"][1]["geometry"][channel][1] += 0.01
    _reseal_fused_consumer_report(report)
    with pytest.raises(RuntimeError, match="independent cell oracle"):
        _fused_consumer()(report)
