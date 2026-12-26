"""R269 source cases. The saved_laps fixture itself performs numerical work."""
from __future__ import annotations

from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
import sys

import pytest

from lapsim import desktop
from lapsim.experiments import lap_replay, run_record
from test_lap_replay import _mutated_record, saved_laps as saved_laps


@pytest.fixture
def lap(saved_laps, tmp_path):
    source = tmp_path / "saved lap.json"
    source.write_bytes(saved_laps["repository_baseline"].read_bytes())
    return source


def _pins(path):
    data = path.read_bytes()
    return json.loads(data)["run_id"], sha256(data).hexdigest()


def _args(source, dest, pins=None):
    return [
        "--replay-retained-lap", str(source), *(pins or _pins(source)), str(dest)
    ]


def _invoke(monkeypatch, args):
    monkeypatch.setattr(sys, "argv", ["LapSim", *args])
    for name in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
        monkeypatch.setenv(name, "1")
    return desktop.main()


def _read(path):
    return json.loads(path.read_bytes().decode("utf-8"))


def _forbidden(*args, **kwargs):
    pytest.fail("unexpected execution path")


def _unchanged(path):
    return path.read_bytes(), path.stat().st_mtime_ns


def test_retained_match_uses_one_loaded_record(lap, tmp_path, monkeypatch):
    dest = tmp_path / "fresh report.json"
    before = _unchanged(lap)
    args = _args(lap, dest)
    reader = lap_replay._replay_loaded_lap
    calls = []

    def observe(record):
        calls.append(record.run_id)
        return reader(record)

    monkeypatch.setattr(lap_replay, "_replay_loaded_lap", observe)
    monkeypatch.setattr(run_record.RunRecord, "load", _forbidden)
    monkeypatch.setattr(desktop, "self_test", _forbidden)
    assert _invoke(monkeypatch, args) == 0
    report = _read(dest)
    assert calls == [report["run_id"]] == [args[2]]
    assert report["format"] == "lapsim.retained-lap.v1"
    assert report["status"] == "passed" and report["record_unchanged"] is True
    assert report["file_sha256"] == args[3]
    assert report["record_bytes"] == len(before[0])
    result = report["replay"]
    assert result["run_id"] == args[2]
    assert result["replay_completed"] is result["model_agreement"] is True
    assert result["recorded_sample_count"] == result["replayed_sample_count"] > 0
    assert result["metrics"] and all(m["passed"] for m in result["metrics"])
    assert not result["mismatch_reasons"]
    assert _unchanged(lap) == before


@pytest.mark.parametrize("fault", [
    "id", "digest", "newlines", "corrupt", "forged", "duplicate", "limit"
])
def test_retained_refuses_before_replay(fault, lap, tmp_path, monkeypatch):
    dest = tmp_path / "out.json"
    run_id, digest = _pins(lap)
    failure = "file_sha256"
    if fault == "id":
        run_id = "0" * 64
        failure = "run_id"
    elif fault == "digest":
        digest = "0" * 64
    elif fault == "newlines":
        lap.write_bytes(lap.read_bytes() + b"\n")
        assert _pins(lap)[0] == run_id
    elif fault in ("forged", "duplicate"):
        body = json.loads(lap.read_bytes())
        if fault == "forged":
            body["result"]["pack_energy_kwh"] += 1.0
            raw = json.dumps(body)
        else:
            raw = '{"schema_version":2,' + json.dumps(body)[1:]
        lap.write_bytes(raw.encode("utf-8"))
        digest = sha256(lap.read_bytes()).hexdigest()
        failure = "decode"
    elif fault == "corrupt":
        lap.write_bytes(b"{")
        digest = sha256(b"{").hexdigest()
        failure = "decode"
    else:
        monkeypatch.setattr(run_record, "_MAX_RUN_RECORD_BYTES", lap.stat().st_size - 1)
        failure = "read"
    before = _unchanged(lap)
    monkeypatch.setattr(lap_replay, "_replay_loaded_lap", _forbidden)
    assert _invoke(monkeypatch, _args(lap, dest, (run_id, digest))) == 1
    result = _read(dest)
    assert result["failure"] == failure and result["replay"] is None
    assert _unchanged(lap) == before


@pytest.mark.parametrize("fault", ["v1", "failed", "unfinished", "bad-reason"])
def test_retained_rejects_ineligible_before_model(fault, lap, tmp_path, monkeypatch):
    def mutate(data):
        if fault == "v1":
            data["schema_version"] = 1
        elif fault == "failed":
            data["result"]["status"] = "failed"
        elif fault == "unfinished":
            data["result"]["completed_laps"] = 0
        else:
            data["result"]["termination_reason"] = "stopped"

    source = _mutated_record(lap, tmp_path / "ineligible.json", mutate)
    dest = tmp_path / "out.json"
    before = _unchanged(source)
    monkeypatch.setattr(lap_replay, "_restore_config", _forbidden)
    assert _invoke(monkeypatch, _args(source, dest)) == 1
    report = _read(dest)
    assert report["failure"] == "replay" and report["error_type"] == "ValueError"
    assert report["replay"] is None
    assert _unchanged(source) == before


@pytest.mark.parametrize(
    "mode", ["map", "self-test", "native", "repeat", "extra", "short-id", "short-sha"]
)
def test_retained_rejects_mixed_or_incomplete_arguments(mode, tmp_path, monkeypatch):
    dest = tmp_path / "out.json"
    args = _args(tmp_path / "lap.json", dest, ("a" * 64, "b" * 64))
    if mode == "map":
        args.insert(0, "--flow-map")
    elif mode == "self-test":
        args[:0] = ["--self-test", str(dest)]
    elif mode == "native":
        args.extend(["--self-test-native-record", "native.json"])
    elif mode == "repeat":
        args += args[:]
    elif mode == "extra":
        args.append("another.json")
    elif mode == "short-id":
        args[2] = "a" * 63
    else:
        args[3] = "b" * 63
    monkeypatch.setattr(desktop, "_retained_lap_report", _forbidden)
    monkeypatch.setattr(desktop, "self_test", _forbidden)
    assert _invoke(monkeypatch, args) == 2
    assert not dest.exists()


@pytest.mark.parametrize("kind", ["same", "existing", "hardlink", "dangling"])
def test_retained_refuses_occupied_destinations(kind, lap, tmp_path, monkeypatch):
    dest = tmp_path / "out.json"
    if kind == "same":
        dest = lap
    elif kind == "existing":
        dest.write_bytes(b"keep")
    elif kind == "hardlink":
        os.link(lap, dest)
    else:
        try:
            dest.symlink_to(tmp_path / "absent")
        except OSError:
            pytest.skip("symbolic links unavailable")
    before = _unchanged(lap)
    monkeypatch.setattr(desktop, "_retained_lap_report", _forbidden)
    assert _invoke(monkeypatch, _args(lap, dest)) == 3
    assert _unchanged(lap) == before
    if kind == "dangling":
        assert dest.is_symlink() and not dest.exists()
    else:
        assert dest.read_bytes() == (b"keep" if kind == "existing" else before[0])


def test_retained_refuses_swap_after_decode(lap, tmp_path, monkeypatch):
    dest = tmp_path / "out.json"
    args = _args(lap, dest)
    decode = run_record.RunRecord._from_bytes

    def swap(data):
        record = decode(data)
        lap.write_bytes(b"replacement")
        return record

    monkeypatch.setattr(run_record.RunRecord, "_from_bytes", staticmethod(swap))
    monkeypatch.setattr(lap_replay, "_replay_loaded_lap", _forbidden)
    assert _invoke(monkeypatch, args) == 1
    assert _read(dest)["failure"] == "input_changed"
    assert lap.read_bytes() == b"replacement"


def test_retained_rechecks_source_after_model(lap, tmp_path, monkeypatch):
    dest = tmp_path / "out.json"
    args = _args(lap, dest)
    reader = lap_replay._replay_loaded_lap

    def swap(record):
        lap.write_bytes(b"replacement")
        return reader(record)

    monkeypatch.setattr(lap_replay, "_replay_loaded_lap", swap)
    assert _invoke(monkeypatch, args) == 1
    report = _read(dest)
    assert report["failure"] == "input_changed"
    assert report["replay"]["run_id"] == args[2]
    assert report["replay"]["model_agreement"] is True
    assert report["record_unchanged"] is False
    assert lap.read_bytes() == b"replacement"


def test_retained_records_disagreement(lap, tmp_path, monkeypatch):
    def mutate(data):
        data["result"]["pack_energy_kwh"] += 1.0

    source = _mutated_record(lap, tmp_path / "different.json", mutate)
    dest = tmp_path / "out.json"
    assert _invoke(monkeypatch, _args(source, dest)) == 1
    report = _read(dest)
    assert report["failure"] == "disagreement"
    replay = report["replay"]
    assert replay["replay_completed"] is True and replay["model_agreement"] is False
    metric = next(m for m in replay["metrics"] if m["name"] == "pack_energy_kwh")
    assert metric["maximum_absolute_error"] > metric["tolerance"]
    assert not metric["passed"] and replay["mismatch_reasons"]


def test_retained_keeps_provenance_separate(lap, tmp_path, monkeypatch):
    def mutate(data):
        data["configuration"]["base_profile_manifest"]["code_commit"] = "0" * 40

    source = _mutated_record(lap, tmp_path / "warning.json", mutate)
    dest = tmp_path / "out.json"
    monkeypatch.setattr(lap_replay, "_code_identity", lambda: ("1" * 40, False))
    assert _invoke(monkeypatch, _args(source, dest)) == 0
    report = _read(dest)
    assert report["source_runtime_match"] is False
    assert report["replay"]["model_agreement"] is True
    assert any("commit differs" in w for w in report["replay"]["provenance_warnings"])


@pytest.mark.parametrize("fault", ["incomplete", "wrong-run"])
def test_retained_rejects_inconsistent_result(fault, lap, tmp_path, monkeypatch):
    dest = tmp_path / "out.json"
    reader = lap_replay._replay_loaded_lap

    def changed(record):
        result = reader(record)
        if fault == "incomplete":
            return replace(result, replay_completed=False)
        return replace(result, run_id="0" * 64)

    monkeypatch.setattr(lap_replay, "_replay_loaded_lap", changed)
    assert _invoke(monkeypatch, _args(lap, dest)) == 1
    expected = "incomplete" if fault == "incomplete" else "replay_identity"
    assert _read(dest)["failure"] == expected


@pytest.mark.parametrize("fault", ["sync", "publish", "race"])
def test_retained_write_failure_never_passes(fault, lap, tmp_path, monkeypatch):
    dest = tmp_path / "out.json"
    before = _unchanged(lap)
    link = os.link

    def fail(*args, **kwargs):
        raise OSError("injected write failure")

    def collide(stage, path):
        with dest.open("xb") as stream:
            stream.write(b"other writer")
        link(stage, path)

    if fault == "sync":
        monkeypatch.setattr(os, "fsync", fail)
    else:
        monkeypatch.setattr(os, "link", collide if fault == "race" else fail)
    assert _invoke(monkeypatch, _args(lap, dest)) == 3
    if fault == "race":
        assert dest.read_bytes() == b"other writer"
    else:
        assert not dest.exists()
    assert _unchanged(lap) == before
    assert not list(tmp_path.glob(".lapsim-report-*"))


@pytest.mark.parametrize(
    "target", ["fresh", "occupied", "stream", "backing", "race", "write-error"]
)
def test_retained_windows_input_refusal(target, tmp_path, monkeypatch):
    from pathlib import PureWindowsPath
    from types import SimpleNamespace

    source = r"C:\laps\lap.json:extra"
    dest = tmp_path / "report.json"
    if target == "occupied":
        dest.write_bytes(b"keep")
    elif target == "stream":
        dest = tmp_path / "report.json:extra"
    elif target == "backing":
        source = str(dest) + ":extra"

    expected = ("a" * 64, "b" * 64)
    checked = []
    published = []
    invalid = desktop._invalid_retained_name
    resolve = Path.resolve
    publish = desktop._publish_lap_report

    def check_name(path):
        # Use Windows lexical components for the stream spelling on any host.
        # The predicate, output directory and publication are production code.
        if str(path).endswith(":extra"):
            path = PureWindowsPath(str(path))
            checked.append(str(path))
        return invalid(path)

    def guard_resolve(path, *args, **kwargs):
        if str(path).endswith(":extra"):
            pytest.fail("an unsupported stream must never be resolved")
        return resolve(path, *args, **kwargs)

    def observe(path, report):
        published.append(path)
        if target == "race":
            with path.open("xb") as stream:
                stream.write(b"other writer")
        return publish(path, report)

    def fail_link(*args, **kwargs):
        raise OSError("injected publication failure")

    monkeypatch.setattr(desktop, "_invalid_retained_name", check_name)
    monkeypatch.setattr(Path, "resolve", guard_resolve)
    monkeypatch.setattr(desktop, "_publish_lap_report", observe)
    monkeypatch.setattr(desktop, "_retained_lap_report", _forbidden)
    monkeypatch.setattr(desktop, "_retained_bytes", _forbidden)
    monkeypatch.setattr(lap_replay, "_replay_loaded_lap", _forbidden)
    monkeypatch.setattr(desktop, "self_test", _forbidden)
    monkeypatch.setattr(desktop, "argparse", SimpleNamespace(ArgumentParser=_forbidden))
    if target == "write-error":
        monkeypatch.setattr(os, "link", fail_link)

    code = _invoke(monkeypatch, _args(source, dest, expected))
    if target == "fresh":
        assert code == 1
        assert checked == [source]
        assert published == [tmp_path.resolve() / dest.name]
        assert list(tmp_path.iterdir()) == [dest]
        assert _read(dest) == {
            "format": "lapsim.retained-lap.v1",
            "status": "failed",
            "expected_run_id": expected[0],
            "expected_file_sha256": expected[1],
            "record_unchanged": None,
            "replay": None,
            "source_runtime_match": None,
            "failure": "input_name",
        }
    else:
        assert code == 3
        assert len(published) == (1 if target in ("race", "write-error") else 0)
        if target == "occupied":
            assert dest.read_bytes() == b"keep"
        elif target == "race":
            assert dest.read_bytes() == b"other writer"
        else:
            assert not list(tmp_path.iterdir())
        if target == "stream":
            assert checked == [str(PureWindowsPath(str(dest)))]


@pytest.mark.parametrize("relation", ["same-parent", "distinct-parent", "identity-error"])
def test_retained_windows_parent_identity(relation, tmp_path, monkeypatch):
    from pathlib import PureWindowsPath
    from types import SimpleNamespace

    source = r"\\?\C:\laps\lap.json:extra"
    target = r"C:\laps\lap.json"
    laps = tmp_path / "laps"
    laps.mkdir()
    output = laps
    if relation != "same-parent":
        target = r"C:\reports\lap.json"
        output = tmp_path / "reports"
        output.mkdir()
    dest = output / "lap.json"
    source_parent = PureWindowsPath(source).parent
    assert source_parent != PureWindowsPath(target).parent
    lookups = []
    results = []
    published = []
    publish = desktop._publish_lap_report

    class StreamPath(PureWindowsPath):
        # Only the parent maps to a real directory. Never touch a source leaf.
        resolve = open = read_bytes = stat = _forbidden

        def is_dir(self):
            if self != source_parent:
                pytest.fail("unexpected directory probe")
            return laps.is_dir()

        def samefile(self, other):
            lookups.append((str(self), other))
            if relation == "identity-error":
                raise PermissionError("directory identity unavailable")
            result = laps.samefile(other)
            results.append(result)
            return result

    def route(raw):
        if raw == source:
            return StreamPath(raw)
        if raw == target:
            return dest
        return Path(raw)  # Production report staging.

    def observe(path, report):
        published.append(path)
        return publish(path, report)

    monkeypatch.setattr(desktop, "Path", route)
    monkeypatch.setattr(desktop, "_publish_lap_report", observe)
    monkeypatch.setattr(desktop, "_retained_lap_report", _forbidden)
    monkeypatch.setattr(desktop, "_retained_bytes", _forbidden)
    monkeypatch.setattr(lap_replay, "_replay_loaded_lap", _forbidden)
    monkeypatch.setattr(desktop, "self_test", _forbidden)
    monkeypatch.setattr(desktop, "argparse", SimpleNamespace(ArgumentParser=_forbidden))

    pins = ("a" * 64, "b" * 64)
    code = _invoke(monkeypatch, _args(source, target, pins))
    assert lookups == [(str(source_parent), output.resolve())]
    assert results == ([] if relation == "identity-error" else [relation == "same-parent"])
    assert not list(laps.iterdir())
    if relation == "distinct-parent":
        assert code == 1
        assert published == [output.resolve() / dest.name]
        assert list(output.iterdir()) == [dest]
        assert _read(dest) == {
            "format": "lapsim.retained-lap.v1",
            "status": "failed",
            "expected_run_id": pins[0],
            "expected_file_sha256": pins[1],
            "record_unchanged": None,
            "replay": None,
            "source_runtime_match": None,
            "failure": "input_name",
        }
    else:
        assert code == 3
        assert published == []
        assert not list(output.iterdir())


@pytest.mark.filterwarnings("error::DeprecationWarning")
@pytest.mark.parametrize("leaf, invalid", [
    ("replay.json", False), ("lap λ.json", False),
    ("CON.json", True), ("com1", True), ("nul", True),
    ("run.json:extra", True), ("result.json.", True), ("report.json ", True),
])
def test_windows_retained_names_across_python_versions(leaf, invalid):
    from pathlib import PureWindowsPath

    path = PureWindowsPath(r"C:\saved laps") / leaf
    assert desktop._invalid_retained_name(path) is invalid


def test_windows_path_and_handle_keep_both_clocks(monkeypatch, tmp_path):
    # CPython 3.15 exposes creation time as path ctime and Windows
    # ChangeTime as handle ctime. Model these two views of one real file.
    from types import SimpleNamespace

    source = tmp_path / "input.json"
    source.write_bytes(b"{}")
    original = source.stat()
    fields = dict(
        st_mode=original.st_mode, st_dev=2**49 + 17, st_ino=2**111 + 25,
        st_size=original.st_size, st_mtime_ns=original.st_mtime_ns,
        st_birthtime_ns=100,
    )
    def entry():
        return SimpleNamespace(**fields, st_ctime_ns=100)

    def descriptor(_fd):
        return SimpleNamespace(**fields, st_ctime_ns=200)

    path = SimpleNamespace(lstat=entry, open=source.open)
    system = SimpleNamespace(name="nt", fstat=descriptor)
    monkeypatch.setattr(desktop, "os", system)
    data, stamp = desktop._retained_bytes(path, 2)
    assert data == b"{}" and desktop._retained_bytes(path, 2) == (data, stamp)
    assert stamp[0] == desktop._lap_file_stamp(entry())
    assert stamp[1] == desktop._lap_file_stamp(descriptor(None))
    assert stamp[0] != stamp[1]
    for field, changed in (
        ("st_dev", 17), ("st_ino", 25), ("st_size", 1),
        ("st_mtime_ns", original.st_mtime_ns + 1), ("st_birthtime_ns", 101),
    ):
        altered = descriptor(None)
        setattr(altered, field, changed)
        system.fstat = lambda _: altered
        with pytest.raises(ValueError, match="while opening"):
            desktop._retained_bytes(path, 2)

    changed_handle = descriptor(None)
    changed_handle.st_ctime_ns += 1
    reads = iter((descriptor(None), changed_handle))
    system.fstat = lambda _: next(reads)
    with pytest.raises(ValueError, match="while reading"):
        desktop._retained_bytes(path, 2)
    system.fstat = lambda _: changed_handle
    assert desktop._retained_bytes(path, 2) != (data, stamp)
    system.fstat = descriptor
    second = entry()
    second.st_ctime_ns += 1
    reads = iter((entry(), second))
    path.lstat = lambda: next(reads)
    with pytest.raises(ValueError, match="while reading"):
        desktop._retained_bytes(path, 2)
    path.lstat = entry
    system.name = "posix"
    with pytest.raises(ValueError, match="while opening"):
        desktop._retained_bytes(path, 2)
