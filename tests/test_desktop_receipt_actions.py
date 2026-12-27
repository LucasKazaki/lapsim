"""Receipt verification remains local, exact and independent of the displayed lap."""

from hashlib import sha256
import json
from pathlib import Path
from queue import Queue
from unittest.mock import Mock

import pytest

from lapsim import desktop
from lapsim.ui import app
from test_lap_replay import saved_laps as saved_laps


@pytest.fixture
def receipt(tmp_path, monkeypatch):
    folder = tmp_path / "local runs"
    folder.mkdir()
    monkeypatch.setattr(app, "default_run_directory", lambda: folder)
    source = folder / ("d" * 64 + ".json")
    source.write_bytes(b"synthetic")
    fields = dict(
        run_id=source.stem, file_sha256=sha256(source.read_bytes()).hexdigest(),
        path=str(source), byte_count=source.stat().st_size,
    )
    return tmp_path / "receipt.json", fields


@pytest.mark.parametrize("change", [
    {"run_id": "../other"}, {"file_sha256": "A" * 64}, {"byte_count": True},
    {"byte_count": 0}, {"byte_count": 9.0}, {"unexpected": "field"},
    {"path": "somewhere-else.json"}, {"run_id": "0" * 64},
])
def test_invalid_receipt_cannot_select_a_file(receipt, monkeypatch, change):
    path, fields = receipt
    path.write_text(json.dumps(fields | change), encoding="utf-8")
    replay = Mock()
    monkeypatch.setattr(desktop, "_retained_lap_report", replay)
    with pytest.raises(ValueError):
        app._verify_local_receipt(path)
    replay.assert_not_called()


def test_duplicate_keys_are_rejected(receipt):
    path, fields = receipt
    path.write_text('{"byte_count":9,' + json.dumps(fields)[1:], encoding="utf-8")
    with pytest.raises(ValueError):
        app._verify_local_receipt(path)


@pytest.mark.parametrize("fault", ["size", "hash", "missing"])
def test_changed_run_refuses_before_solver(receipt, monkeypatch, fault):
    from lapsim.experiments import lap_replay

    path, fields = receipt
    path.write_text(json.dumps(fields), encoding="utf-8")
    source = Path(fields["path"])
    if fault == "missing":
        source.unlink()
    else:
        source.write_bytes(b"x" * (9 if fault == "hash" else 10))
    replay = Mock()
    monkeypatch.setattr(lap_replay, "_replay_loaded_lap", replay)
    assert app._verify_local_receipt(path).startswith("Replay failed")
    replay.assert_not_called()


@pytest.mark.parametrize("moved", [False, True], ids=["local", "moved"])
@pytest.mark.parametrize("change", ["unchanged", "replace", "delete", "oversize"])
def test_receipt_custody_through_replay(saved_laps, tmp_path, monkeypatch, moved, change):
    from lapsim.experiments import lap_replay
    from lapsim.experiments.run_record import RunRecord

    monkeypatch.setattr(app, "default_run_directory", lambda: tmp_path)
    record = RunRecord.load(saved_laps["repository_baseline"])
    saved = record.save_with_receipt(tmp_path / f"{record.run_id}.json")
    receipt_path = tmp_path / "receipt.json"
    desktop._publish_lap_report(receipt_path, app._receipt_fields(saved))
    original = receipt_path.read_bytes()
    lap = saved.path.rename(tmp_path / "renamed.json") if moved else saved.path
    before = lap.read_bytes(), lap.stat().st_mtime_ns
    replay = lap_replay._replay_loaded_lap
    completed = []

    def during(loaded):
        result = replay(loaded)
        assert result.model_agreement and result.replay_completed
        completed.append(result.run_id)
        if change == "replace":
            # Identical bytes must not hide a new directory entry.
            other = tmp_path / "other.json"
            other.write_bytes(original)
            other.replace(receipt_path)
        elif change == "delete":
            receipt_path.unlink()
        elif change == "oversize":
            receipt_path.write_bytes(b"x" * (256 * 1024 + 1))
        return result

    monkeypatch.setattr(lap_replay, "_replay_loaded_lap", during)
    if moved:
        status = app._verify_receipt(receipt_path, moved_lap=lap)
    else:
        status = app._verify_local_receipt(receipt_path)
    assert completed == [saved.run_id]
    assert (lap.read_bytes(), lap.stat().st_mtime_ns) == before
    if change == "unchanged":
        assert status.startswith("Replay passed · 32 samples · 17 metrics · ")
        assert status.endswith(saved.run_id[:12])
    else:
        retry = "Choose both files again." if moved else "Choose the original receipt again."
        assert status == f"Replay failed · receipt missing or changed. {retry}"
    if change == "delete":
        assert not receipt_path.exists()
    elif change == "oversize":
        assert receipt_path.stat().st_size == 256 * 1024 + 1
    else:
        assert receipt_path.read_bytes() == original


def _recovery_files(saved_laps, tmp_path, monkeypatch, moved, case):
    from lapsim.experiments.run_record import RunRecord, _canonical_json, _sha256_json

    payload = RunRecord.load(saved_laps["repository_baseline"]).to_dict()
    payload.pop("run_id")
    if case.startswith("model"):
        config = payload["configuration"]
        snapshot = config["effective_vehicle_config"]
        component = snapshot if case == "model root" else snapshot["fields"]["aero"]
        component["class"] = {
            "model type": 17, "model empty": "", "model invalid": "Bad\nName",
            "model root": "ExternalVehicle",
        }.get(case, "ExternalAero")
        if case == "model keyword":
            component["fields"]["class"] = 1
        if case == "model in number":
            snapshot["fields"]["mass_kg"] = snapshot["fields"]["aero"]
            snapshot["fields"]["aero"] = config["base_profile_manifest"]["model_config"]["fields"]["aero"]
        if case != "model bad hash":
            config["effective_vehicle_config_sha256"] = _sha256_json(snapshot)
    elif case == "v1":
        payload["schema_version"] = 1
        payload["settings"]["track"].pop("geometry")
    elif case == "future":
        payload["schema_version"] = 3
    elif case == "wrong schema type":
        payload["schema_version"] = "3"
    elif case == "failed":
        payload["result"].update(status="failed", completed_laps=0, lap_times_s=[], termination_reason="stalled")
    elif case == "conflicting":
        payload["result"]["status"] = "failed"
    elif case == "missing":
        payload["result"].pop("status")
    elif case == "geometry":
        payload["settings"]["track"]["geometry"]["x_m"][0] += 1.0
    elif case == "disagreement":
        payload["result"]["pack_energy_kwh"] += 0.125
    else:
        assert case == "runtime"
    record = RunRecord(_sha256_json(payload), _canonical_json(payload))
    monkeypatch.setattr(app, "default_run_directory", lambda: tmp_path)
    saved = record.save_with_receipt(tmp_path / f"{record.run_id}.json")
    sidecar = tmp_path / "receipt.json"
    desktop._publish_lap_report(sidecar, app._receipt_fields(saved))
    lap = saved.path.rename(tmp_path / "relocated.json") if moved else saved.path
    return sidecar, lap, saved


_BAD_RECORD = "Cannot validate the lap data. Get a fresh copy and its receipt."


@pytest.mark.parametrize("moved", [False, True], ids=["local", "moved"])
@pytest.mark.parametrize(("case", "advice"), [
    ("model", "This lap uses an unsupported model. Try the version that saved it."),
    ("model root", "This lap uses an unsupported model. Try the version that saved it."),
    ("model keyword", _BAD_RECORD),
    ("model type", _BAD_RECORD),
    ("model empty", _BAD_RECORD),
    ("model invalid", _BAD_RECORD),
    ("model bad hash", _BAD_RECORD),
    ("model in number", _BAD_RECORD),
    ("v1", "This v1 lap cannot replay. Choose a completed v2 lap."),
    ("future", "This file reports a newer format. Check the saving version and the original files."),
    ("wrong schema type", _BAD_RECORD),
    ("failed", "This lap did not finish. Choose a completed lap."),
    ("conflicting", _BAD_RECORD),
    ("missing", _BAD_RECORD),
    ("geometry", _BAD_RECORD),
    ("disagreement", "Replay results differ. Check the model and settings before using this lap."),
    ("runtime", "Replay could not finish. Retry or check the local installation."),
])
def test_receipt_recovery_advice(saved_laps, tmp_path, monkeypatch, moved, case, advice):
    from lapsim.experiments import lap_replay

    receipt_path, lap, saved = _recovery_files(saved_laps, tmp_path, monkeypatch, moved, case)
    if case == "runtime":
        def unrelated_error(record):
            raise RuntimeError("unsupported model class in snapshot: 'ExternalAero'")

        monkeypatch.setattr(lap_replay, "_replay_loaded_lap", unrelated_error)
    before = [(p.read_bytes(), p.stat().st_mtime_ns) for p in (receipt_path, lap)]
    if moved:
        status = app._verify_receipt(receipt_path, moved_lap=lap)
    else:
        status = app._verify_local_receipt(receipt_path)
    assert status == "Replay failed · " + advice
    assert [(p.read_bytes(), p.stat().st_mtime_ns) for p in (receipt_path, lap)] == before
    if case in ("model", "model root", "model keyword", "v1", "failed", "future"):
        # The public retained-lap JSON keeps the original stage and error shape.
        report = desktop._retained_lap_report(lap, saved.run_id, saved.file_sha256)
        expected = desktop._empty_lap_report(saved.run_id, saved.file_sha256)
        expected.update(record_bytes=saved.byte_count, file_sha256=saved.file_sha256,
                        failure="decode" if case == "future" else "replay", error_type="ValueError")
        if case != "future":
            expected["run_id"] = saved.run_id
        assert report == expected


@pytest.mark.parametrize("moved", [False, True], ids=["local", "moved"])
@pytest.mark.parametrize("case", ["v1", "geometry"])
@pytest.mark.parametrize("target", ["receipt", "lap"])
@pytest.mark.parametrize("action", ["replace", "remove"])
def test_receipt_rechecks_both_files_on_refusal(
    saved_laps, tmp_path, monkeypatch, moved, case, target, action,
):
    from lapsim.experiments import lap_replay
    from lapsim.experiments.run_record import RunRecord

    sidecar, lap, _ = _recovery_files(saved_laps, tmp_path, monkeypatch, moved, case)
    selected = sidecar if target == "receipt" else lap
    replacement = tmp_path / "replacement"
    replacement.write_bytes(selected.read_bytes())

    owner, method = ((lap_replay, "_replay_loaded_lap") if case == "v1" else (RunRecord, "_from_bytes"))
    original = getattr(owner, method)

    def change_on_refusal(data):
        try:
            return original(data)
        except ValueError:
            if action == "replace":
                replacement.replace(selected)
            else:
                selected.unlink()
            raise

    monkeypatch.setattr(owner, method, change_on_refusal)
    if moved:
        status = app._verify_receipt(sidecar, moved_lap=lap)
    else:
        status = app._verify_local_receipt(sidecar)
    if target == "receipt":
        retry = "Choose both files again." if moved else "Choose the original receipt again."
        assert status == f"Replay failed · receipt missing or changed. {retry}"
    else:
        assert status == "Replay failed · original lap missing or changed. Check the receipt and saved lap."


def test_receipt_distinguishes_solver_nonconvergence(comparison_files, tmp_path, monkeypatch):
    from lapsim.experiments.run_record import RunRecord, _canonical_json, _sha256_json

    payload = json.loads(comparison_files[0])
    payload.pop("run_id")
    payload["settings"]["solver"]["path_constraint_settings"]["maximum_passes"] = 1
    record = RunRecord(_sha256_json(payload), _canonical_json(payload))
    monkeypatch.setattr(app, "default_run_directory", lambda: tmp_path)
    saved = record.save_with_receipt(tmp_path / f"{record.run_id}.json")
    sidecar = tmp_path / "receipt.json"
    desktop._publish_lap_report(sidecar, app._receipt_fields(saved))
    assert app._verify_local_receipt(sidecar) == (
        "Replay failed · The replay did not finish. Check the model and settings, then retry."
    )


def test_local_lap_failure_precedes_late_receipt_change(receipt, monkeypatch):
    path, fields = receipt
    path.write_text(json.dumps(fields), encoding="utf-8")
    Path(fields["path"]).unlink()
    original = desktop._retained_lap_report

    def failed_read(*args, **kwargs):
        report = original(*args, **kwargs)
        assert report["failure"] == "read"
        path.unlink()
        return report

    monkeypatch.setattr(desktop, "_retained_lap_report", failed_read)
    assert app._verify_local_receipt(path) == (
        "Replay failed · original lap missing or changed. Check the receipt and saved lap."
    )
    assert not path.exists()


@pytest.mark.parametrize("moved", [False, True], ids=["local", "moved"])
@pytest.mark.parametrize(("case", "expected"), [
    ("match", "source and runtime match"),
    ("different", "Different — commit, Python, platform, dependencies"),
    ("unknown", "Unknown — commit, saved worktree, dependencies"),
    ("mixed", "Different — Python, platform · Uncommitted — saved worktree · Unknown — other platform details"),
])
def test_receipt_distinguishes_provenance(saved_laps, tmp_path, monkeypatch, moved, case, expected):
    from lapsim.experiments import lap_replay
    from lapsim.experiments.run_record import RunRecord

    data = RunRecord.load(saved_laps["repository_baseline"]).to_dict()
    data.pop("run_id")
    source = data["configuration"]["base_profile_manifest"]
    source.update(code_commit="1" * 40, dirty_worktree=False)
    monkeypatch.setattr(lap_replay, "_code_identity", lambda: ("1" * 40, False))
    if case == "different":
        source["code_commit"] = "2" * 40
        data["runtime"]["python"]["version"] = "3.6.0"
        data["runtime"]["platform"]["machine"] = "other-machine"
        data["runtime"]["dependencies"]["numpy"] = "1.7.0"
    elif case == "unknown":
        source.pop("code_commit")
        source.pop("dirty_worktree")
        data["runtime"]["dependencies"].pop("scipy")
    elif case == "mixed":
        source["dirty_worktree"] = True
        data["runtime"]["python"]["version"] = "3.6.0"
        data["runtime"]["platform"]["machine"] = "other-machine"
        data["runtime"]["platform"]["release"] = None
    canonical = json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False)
    data["run_id"] = sha256(canonical.encode()).hexdigest()
    record = RunRecord._from_bytes(json.dumps(data).encode())
    monkeypatch.setattr(app, "default_run_directory", lambda: tmp_path)
    receipt = record.save_with_receipt(tmp_path / f"{record.run_id}.json")
    sidecar = tmp_path / "receipt.json"
    desktop._publish_lap_report(sidecar, app._receipt_fields(receipt))
    selected = receipt.path.rename(tmp_path / "moved.json") if moved else receipt.path
    before = [(p.read_bytes(), p.stat().st_mtime_ns) for p in (selected, sidecar)]
    if moved:
        status = app._verify_receipt(sidecar, moved_lap=selected)
    else:
        status = app._verify_local_receipt(sidecar)
    assert status == f"Replay passed · 32 samples · 17 metrics · {expected} · {record.run_id[:12]}"
    assert [(p.read_bytes(), p.stat().st_mtime_ns) for p in (selected, sidecar)] == before


@pytest.mark.parametrize("on_current", [False, True])
@pytest.mark.parametrize("bad", [None, 0, False, {}, [], "", " ", "untrusted\nvalue"])
def test_incomplete_runtime_is_not_a_known_difference(monkeypatch, on_current, bad):
    from lapsim.experiments import lap_replay

    first, second = lap_replay._runtime_identity(), lap_replay._runtime_identity()
    incomplete = second if on_current else first
    incomplete["python"]["implementation"] = bad
    incomplete["platform"]["release"] = bad
    incomplete["dependencies"]["scipy"] = bad
    source = {"code_commit": "a" * 40, "dirty_worktree": False}
    payload = {"configuration": {"base_profile_manifest": source}, "runtime": first}
    monkeypatch.setattr(lap_replay, "_code_identity", lambda: ("a" * 40, False))
    monkeypatch.setattr(lap_replay, "_runtime_identity", lambda: second)
    warnings = lap_replay._provenance_warnings(payload)
    assert app._receipt_provenance(False, warnings) == "Unknown — Python, platform, dependencies"


def test_mixed_runtime_and_worktree_evidence(monkeypatch):
    from lapsim.experiments import lap_replay

    first, second = lap_replay._runtime_identity(), lap_replay._runtime_identity()
    first["dependencies"]["scipy"] = "not a version"
    first["dependencies"]["numpy"] = "1.7.0"
    second["python"]["version"] = "not a version"
    first["platform"] = ["unknown"]
    source = {"code_commit": "not a commit", "dirty_worktree": 1}
    payload = {"configuration": {"base_profile_manifest": source}, "runtime": first}
    monkeypatch.setattr(lap_replay, "_code_identity", lambda: ("a" * 40, True))
    monkeypatch.setattr(lap_replay, "_runtime_identity", lambda: second)
    warnings = lap_replay._provenance_warnings(payload)
    assert app._receipt_provenance(False, warnings) == (
        "Different — dependencies · Uncommitted — current worktree · "
        "Unknown — commit, saved worktree, Python, platform, other dependency versions"
    )
    assert app._receipt_provenance(False, ("unrecognized warning with private data",)) == "Unknown — provenance"
    with pytest.raises(ValueError, match="runtime must be an object"):
        lap_replay._provenance_warnings(dict(payload, runtime=[]))


@pytest.mark.parametrize(("version", "known"), [
    ("3.13garbage", False),
    ("1.2.BAD", False),
    ("1.7.1", True),
    ("3.14.0b3", True),
    ("3.15.0rc1", True),
    ("2.5.0.post1", True),
    ("1!2.3.4rc1.post2.dev3+linux.x86_64", True),
])
def test_runtime_version_shape(version, known):
    from lapsim.experiments.lap_replay import _runtime_value_known

    assert _runtime_value_known("python", "version", version) is known
    assert _runtime_value_known("dependencies", "numpy", version) is known


def test_recognize_release_versions_and_bound_malformed_data(monkeypatch):
    from lapsim.experiments import lap_replay

    first, second = lap_replay._runtime_identity(), lap_replay._runtime_identity()
    for runtime in (first, second):
        runtime["python"]["version"] = "3.15.0rc1"
        runtime["dependencies"]["numpy"] = "2.4.0.dev35+git.abc123"
    source = {"code_commit": "a" * 40, "dirty_worktree": False}
    payload = {"configuration": {"base_profile_manifest": source}, "runtime": first}
    monkeypatch.setattr(lap_replay, "_code_identity", lambda: ("a" * 40, False))
    monkeypatch.setattr(lap_replay, "_runtime_identity", lambda: second)
    assert not lap_replay._provenance_warnings(payload)
    second["python"]["implementation"] = "PyPy"
    second["python"]["version"] = "3." * 50000 + "!"
    warnings = lap_replay._provenance_warnings(payload)
    assert app._receipt_provenance(False, warnings) == "Different — Python · Unknown — other Python details"


def _window():
    window = object.__new__(app.LapSimDesktop)
    window.root = Mock()
    window._closed = window.run_in_progress = False
    window.result_queue = Queue()
    window._displayed_run_records = (("Lap result", "c" * 64),)
    window._evidence_window = Mock()
    window.status_text = Mock()
    window._set_busy = Mock(side_effect=lambda busy: setattr(window, "run_in_progress", busy))
    window._schedule_after = Mock()
    window._poll_live_progress = window._poll_pose_progress = Mock()
    return window


def test_cancel_and_late_close_do_not_launch(monkeypatch):
    window = _window()
    monkeypatch.setattr(app.filedialog, "askopenfilename", lambda **kwargs: "")
    window._verify_saved_lap()
    assert window._lap_job is None

    def closing(**kwargs):
        window._closed = True
        return "receipt.json"

    monkeypatch.setattr(app.filedialog, "askopenfilename", closing)
    window._verify_saved_lap()
    assert window._lap_job is None
    window._set_busy.assert_not_called()


def test_save_requires_fresh_destination_and_unchanged_selection(receipt, monkeypatch):
    path, fields = receipt
    window = _window()
    original = app.RunSaveReceipt(**(fields | {"path": Path(fields["path"])}))
    window._displayed_save_receipt = original
    window._displayed_run_records = (("Lap result", original.run_id),)
    owner = window._evidence_window
    guidance = Mock()
    monkeypatch.setattr(app.filedialog, "asksaveasfilename", lambda **kwargs: str(path))
    window._save_lap_receipt(owner, original, guidance)
    assert json.loads(path.read_bytes()) == fields
    path.write_bytes(b"unchanged")
    window._save_lap_receipt(owner, original, guidance)
    assert path.read_bytes() == b"unchanged"
    assert "unused" in guidance.configure.call_args.kwargs["text"]

    def stale(**kwargs):
        window._displayed_save_receipt = None
        return str(path.with_suffix(".other"))

    monkeypatch.setattr(app.filedialog, "asksaveasfilename", stale)
    window._save_lap_receipt(owner, original, guidance)
    assert not path.with_suffix(".other").exists()


def test_close_during_replay_and_failure_preserve_results(receipt, monkeypatch):
    path, _ = receipt
    path.write_bytes(b"bad")
    window = _window()
    prior = window._displayed_run_records
    monkeypatch.setattr(app.filedialog, "askopenfilename", lambda **kwargs: str(path))
    window._verify_saved_lap()
    job = window._lap_job
    assert job.kind == "verify_receipt"
    window._request_close()
    assert window.run_in_progress and not window._closed
    job.worker.join(timeout=5)
    assert not job.worker.is_alive()
    window._poll_result()
    assert window.status_text.set.call_args.args[0].startswith("Replay failed")
    assert window._displayed_run_records is prior
    assert window._lap_job is None and not window.run_in_progress
    window._schedule_after.assert_called_once()


@pytest.mark.parametrize("prefix", [
    "/another user's/λ/", "C:\\Users\\Team Lap\\λ\\",
    "/Lap\u00a0Data/runs/", "C:\\Lap\u00a0Data\\runs\\",
])
def test_moved_receipt_replays_only_explicit_file(comparison_files, tmp_path, monkeypatch, prefix):
    from lapsim.experiments.run_record import RunRecord

    record = RunRecord._from_bytes(comparison_files[0])
    saved = record.save_with_receipt(tmp_path / f"{record.run_id}.json")
    fields = app._receipt_fields(saved)
    # Exercise either sender's path grammar, independent of the reader platform.
    fields["path"] = prefix + saved.path.name
    path = tmp_path / "original receipt.json"
    desktop._publish_lap_report(path, fields)
    moved = saved.path.rename(tmp_path / "renamed lap λ.json")
    before = [(p.read_bytes(), p.stat().st_mtime_ns) for p in (path, moved)]
    with pytest.raises(ValueError, match="run directory"):
        app._verify_local_receipt(path)

    read = desktop._retained_bytes
    reads = []

    def protected_read(source, cap):
        assert source in (path, moved)
        reads.append(source)
        return read(source, cap)

    monkeypatch.setattr(desktop, "_retained_bytes", protected_read)
    monkeypatch.setattr(app, "default_run_directory", lambda: pytest.fail("unexpected local lookup"))
    message = app._verify_receipt(path, moved_lap=moved)
    assert message.startswith("Replay passed · 392 samples · 17 metrics · ")
    assert message.endswith(saved.run_id[:12])
    assert reads == [path, moved, moved, path]
    assert [(p.read_bytes(), p.stat().st_mtime_ns) for p in (path, moved)] == before
    assert set(tmp_path.iterdir()) == {path, moved}


@pytest.mark.parametrize("original", [
    None, 5, "", "/elsewhere/wrong.json", "relative/", "/a/../", "/a/./", "//host/",
    "/a\n/", "/a/\x00/", "/a\\b/", "file:///a/", "\\\\server\\share\\", "\\\\?\\C:\\",
    "C:relative\\", "C:\\..\\", "C:\\folder:stream\\", "C:\\aux.txt\\", "C:\\a.\\",
    "/\u00a0Data/", "/Lap\u00a0/", "/Lap\u00a0Data/../", "C:\\\u00a0Data\\", "C:\\Lap\u00a0\\",
    "C:\\Lap\u00a0Data\\NUL.txt\\", "/Lap\u00a0Data/a\nb/", "/Lap\u200bData/",
    "/Lap\u2028Data/", "/Lap\u2029Data/", "/Lap\u202fData/", "/Lap\u3000Data/",
    "/Lap \u00a0Data/", "/Lap\u00a0 Data/", "C:\\Lap\u00a0\u00a0Data\\",
])
def test_moved_receipt_rejects_invalid_original_name(receipt, monkeypatch, original):
    path, fields = receipt
    if isinstance(original, str) and original.endswith(("/", "\\")):
        original += fields["run_id"] + ".json"
    path.write_text(json.dumps(fields | {"path": original}), encoding="utf-8")
    replay = Mock()
    monkeypatch.setattr(desktop, "_retained_lap_report", replay)
    with pytest.raises(ValueError, match="original lap filename"):
        app._verify_receipt(path, moved_lap=Path(fields["path"]))
    replay.assert_not_called()


@pytest.mark.parametrize("fault", ["count", "digest", "id", "same_size"])
def test_moved_receipt_requires_all_pins_before_model(comparison_files, tmp_path, monkeypatch, fault):
    from lapsim.experiments import lap_replay

    data = comparison_files[0]
    moved = tmp_path / "moved.json"
    moved.write_bytes(data if fault != "same_size" else b"!" + data[1:])
    rid = "0" * 64 if fault == "id" else json.loads(data)["run_id"]
    path = tmp_path / "receipt.json"
    desktop._publish_lap_report(path, {
        "path": f"/old/{rid}.json", "run_id": rid,
        "byte_count": len(data) + int(fault == "count"),
        "file_sha256": "0" * 64 if fault == "digest" else sha256(data).hexdigest(),
    })
    model = Mock()
    monkeypatch.setattr(lap_replay, "_replay_loaded_lap", model)
    assert app._verify_receipt(path, moved_lap=moved).startswith("Replay failed")
    model.assert_not_called()


@pytest.mark.parametrize("target", ["receipt", "lap"])
def test_moved_receipt_rejects_identical_replacement_during_replay(
    comparison_files, tmp_path, monkeypatch, target,
):
    from lapsim.experiments import lap_replay
    from lapsim.experiments.run_record import RunRecord

    record = RunRecord._from_bytes(comparison_files[0])
    saved = record.save_with_receipt(tmp_path / f"{record.run_id}.json")
    path = tmp_path / "original receipt.json"
    desktop._publish_lap_report(path, app._receipt_fields(saved))
    moved = saved.path.rename(tmp_path / "selected.json")
    replace = path if target == "receipt" else moved
    other = tmp_path / "other"
    other.write_bytes(replace.read_bytes())
    replay = lap_replay._replay_loaded_lap

    def swap(loaded):
        result = replay(loaded)
        assert result.model_agreement and result.replay_completed
        other.replace(replace)
        return result

    monkeypatch.setattr(lap_replay, "_replay_loaded_lap", swap)
    assert app._verify_receipt(path, moved_lap=moved).startswith("Replay failed")
    assert not other.exists()


@pytest.mark.parametrize("decision", ["cancel", "closed", "invalid"])
def test_moved_dialog_and_worker_preserve_display_and_block_reentry(tmp_path, monkeypatch, decision):
    window = _window()
    prior = window._displayed_run_records
    selected = tmp_path / "bad.json", tmp_path / "lap.json"
    selected[0].write_bytes(b"bad receipt")
    draft = Mock()
    draft.get.return_value = "1e-"
    window.inputs = {"mass_kg": draft}
    status, busy, schedule = window.status_text.set, window._set_busy, window._schedule_after
    assert isinstance(status, Mock) and isinstance(busy, Mock) and isinstance(schedule, Mock)
    calls = []

    def choose(owner):
        calls.append(owner)
        assert owner._receipt_dialog and owner._launch_or_close_blocked()
        owner._request_close()
        owner._verify_saved_lap()
        owner._verify_moved_lap()
        assert not owner._closed and owner._lap_job is None
        if decision == "closed":
            owner._closed = True
        return None if decision == "cancel" else selected

    monkeypatch.setattr(app.desktop_views, "choose_moved_lap", choose)
    window._verify_moved_lap()
    assert calls == [window] and not window._receipt_dialog
    if decision == "invalid":
        job = window._lap_job
        assert job is not None and job.worker is not None and job.kind == "verify_receipt"
        window._request_close()
        assert window.run_in_progress and not window._closed
        job.worker.join(timeout=5)
        assert not job.worker.is_alive()
        window._poll_result()
        assert status.call_args.args[0].startswith("Replay failed")
        assert window._lap_job is None and not window.run_in_progress
        schedule.assert_called_once()
    else:
        assert window._lap_job is None
        status.assert_not_called()
        busy.assert_not_called()
    assert window._displayed_run_records is prior
    assert window.inputs["mass_kg"] is draft and draft.get() == "1e-"
    draft.set.assert_not_called()
    assert list(tmp_path.iterdir()) == [selected[0]]
    assert selected[0].read_bytes() == b"bad receipt"


@pytest.fixture(scope="module")
def comparison_files(tmp_path_factory):
    """Real desktop Compare production path, with no Tk or private courses."""
    folder = tmp_path_factory.mktemp("pair")
    window = object.__new__(app.LapSimDesktop)
    course = "synthetic_rounded_rectangle_v1"
    window.course_spec = next(spec for spec in app.COURSE_OPTIONS if spec.course_id == course)
    window.track = app.load_course(course)
    window.course_source_json = json.dumps(app.course_source_metadata(window.course_spec, window.track))
    window.result_queue = Queue()
    window.progress_queue = Queue(maxsize=1)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(app, "default_run_directory", lambda: folder)
        window._calculate_comparison((
            ("prius_2026_le", "Prius", app.VehicleSetup(torque_request_fraction=0.8)),
            ("repository_baseline", "Baseline", None),
        ), 1.0, 0.8)
    kind, payload, error = window.result_queue.get_nowait()
    assert kind == "comparison" and error is None, error
    return tuple((folder / f"{rid}.json").read_bytes() for rid in payload[3])


@pytest.fixture
def comparison(tmp_path, monkeypatch, comparison_files):
    from lapsim.ui import comparison_replay

    monkeypatch.setattr(comparison_replay, "default_run_directory", lambda: tmp_path)
    a, b = (json.loads(data)["run_id"] for data in comparison_files)
    for rid, data in zip((a, b), comparison_files, strict=True):
        (tmp_path / f"{rid}.json").write_bytes(data)
    return comparison_replay.verify_comparison, a, b


def test_verify_comparison_replays_both_and_detects_late_change(
    comparison, comparison_files, tmp_path, monkeypatch,
):
    verify, a, b = comparison
    original = desktop._retained_lap_report
    reports = {}

    def capture(path, run_id, *args, **kwargs):
        reports[run_id] = original(path, run_id, *args, **kwargs)
        return reports[run_id]

    monkeypatch.setattr(desktop, "_retained_lap_report", capture)
    text = verify(a, b)
    assert list(reports) == [a, b]
    assert text.startswith("Comparison verified\n")
    assert "A · Prius" in text and "B · Baseline" in text
    assert text.count("392 samples · 17 metrics") == 2
    assert text.count(
        "Driver request: 80%\nRequested maximum cell length: 1 m\n"
        "Assumed uniform road grip: 100%\n"
    ) == 1
    assert text.count("Provenance:") == 2
    for metric in reports[a]["replay"]["metrics"]:
        line = next(line for line in text.splitlines() if line.startswith(metric["name"] + ":"))
        assert "A " in line and " · B " in line and f"limit {metric['tolerance']:g}" in line
    ra, rb = (json.loads(data)["result"] for data in comparison_files)
    assert f"Shared start: {ra['starting_speed_mps']:.6f} m/s" in text
    assert (
        f"B − A: {rb['driving_time_s'] - ra['driving_time_s']:+.6f} s · "
        f"{rb['pack_energy_kwh'] - ra['pack_energy_kwh']:+.6f} kWh"
    ) in text
    for rid, data in zip((a, b), comparison_files, strict=True):
        assert rid in text and sha256(data).hexdigest() in text
        assert (tmp_path / f"{rid}.json").read_bytes() == data
    assert len(list(tmp_path.iterdir())) == 2

    def replace_during_b(path, run_id, *args, **kwargs):
        if run_id == b:
            (tmp_path / f"{a}.json").write_bytes(b"changed")
        return reports[run_id]

    monkeypatch.setattr(desktop, "_retained_lap_report", replace_during_b)
    with pytest.raises(ValueError, match="changed"):
        verify(a, b)
    (tmp_path / f"{a}.json").write_bytes(comparison_files[0])
    monkeypatch.setattr(desktop, "_retained_lap_report", lambda path, rid, *args, **kw: reports[rid])
    reports[b]["replay"]["metrics"] = reports[b]["replay"]["metrics"][:-1]
    with pytest.raises(ValueError, match="metrics"):
        verify(a, b)


def test_comparison_refuses_unsafe_or_damaged_identity(comparison, tmp_path, monkeypatch):
    verify, a, b = comparison
    replay = Mock()
    monkeypatch.setattr(desktop, "_retained_lap_report", replay)
    for invalid in (a, b.upper(), "../" + b, b[:-1], "0" * 64):
        with pytest.raises(ValueError):
            verify(a, invalid)
    (tmp_path / f"{b}.json").write_bytes(b"broken")
    with pytest.raises(ValueError, match="missing or damaged"):
        verify(a, b)
    replay.assert_not_called()


@pytest.mark.parametrize("field,value", [
    ("settings.path_planning", {"mode": "experimental_racing_line"}),
    ("settings.endurance_config.starting_speed_mps", None),
    ("settings.driver.torque_request_fraction", 0.7),
    ("settings.conditions.road_grip_multiplier", 0.9),
    ("settings.solver.requested_maximum_cell_length_m", 2.0),
    ("settings.solver.path_constraint_settings.gravity_mps2", 9.5),
    ("settings.endurance_config.maximum_brake_pressure_psi", 100),
    ("settings.track.source_course.revision", "changed"),
    ("configuration.selected_profile_id", "prius_2026_le"),
    ("result.completed_laps", True),
    ("torque_sample", 0.7),
    ("opening_ceiling", 0.1),
])
def test_incompatible_pair_refused_before_replay(
    comparison, comparison_files, tmp_path, monkeypatch, field, value,
):
    verify, a, _ = comparison
    replay = Mock()
    monkeypatch.setattr(desktop, "_retained_lap_report", replay)
    payload = json.loads(comparison_files[1])
    payload.pop("run_id")
    channels = payload["telemetry"]["channels"]
    if field == "torque_sample":
        channels["endurance.torque_request_fraction"]["values"][50] = value
    elif field == "opening_ceiling":
        channels["endurance.path_speed_ceiling_mps"]["values"][-1] = value
    else:
        node = payload
        *parents, key = field.split(".")
        for parent in parents:
            node = node[parent]
        node[key] = value
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    bad = sha256(canonical.encode()).hexdigest()
    (tmp_path / f"{bad}.json").write_text(json.dumps(payload | {"run_id": bad}), encoding="utf-8")
    with pytest.raises(ValueError, match="Incompatible laps"):
        verify(a, bad)
    replay.assert_not_called()


@pytest.mark.parametrize("request_fraction, length, grip, details", [
    (0.75, 1.0, 1.0, "Driver request: A 80% · B 75%"),
    (0.8, 5.0, 1.0, "Requested maximum cell length: A 1 m · B 5 m"),
    (0.8, 1.0, 0.9, "Assumed uniform road grip: A 100% · B 90%"),
    (0.8000000000000002, 1.0000000000000002, 0.9999999999999999,
     ("Driver request: A 80% · B 80.00000000000002%\n"
      "Requested maximum cell length: A 1 m · B 1.0000000000000002 m\n"
      "Assumed uniform road grip: A 100% · B 99.99999999999999%")),
])
def test_comparison_identifies_saved_input_differences_before_replay(
    comparison, comparison_files, tmp_path, monkeypatch, request_fraction, length, grip, details,
):
    from lapsim.experiments.run_record import _sha256_json

    verify, a, _ = comparison
    replay = Mock()
    monkeypatch.setattr(desktop, "_retained_lap_report", replay)
    payload = json.loads(comparison_files[1])
    payload.pop("run_id")
    settings = payload["settings"]
    settings["driver"]["torque_request_fraction"] = request_fraction
    settings["solver"]["requested_maximum_cell_length_m"] = length
    settings["conditions"]["road_grip_multiplier"] = grip
    requests = payload["telemetry"]["channels"]["endurance.torque_request_fraction"]
    requests["values"] = [request_fraction] * len(requests["values"])
    other = _sha256_json(payload)
    path = tmp_path / f"{other}.json"
    path.write_text(json.dumps(payload | {"run_id": other}), encoding="utf-8")
    with pytest.raises(ValueError) as error:
        verify(a, other)
    assert str(error.value) == "Incompatible laps: saved values differ (not replayed).\n" + details
    replay.assert_not_called()


def test_pre_grip_v2_requires_the_whole_legacy_schema_on_both_sides(
    comparison, comparison_files, tmp_path,
):
    from lapsim.experiments.run_record import _sha256_json

    verify, a, b = comparison

    def legacy(data, keep=None):
        payload = json.loads(data)
        payload.pop("run_id")
        config = payload["configuration"]
        vehicle = config["effective_vehicle_config"]
        base = config["base_profile_manifest"]["model_config"]
        for marker, node, key in (
            ("conditions", payload["settings"], "conditions"),
            ("channel", payload["telemetry"]["channels"], "tire.road_grip_multiplier"),
            ("profile", config, "profile_fields_differ_from_base"),
            ("effective", vehicle["fields"]["tire"]["fields"], "road_grip_multiplier"),
            ("base", base["fields"]["tire"]["fields"], "road_grip_multiplier"),
        ):
            if marker != keep:
                del node[key]
        config["effective_vehicle_config_sha256"] = _sha256_json(vehicle)
        rid = _sha256_json(payload)
        (tmp_path / f"{rid}.json").write_text(json.dumps(payload | {"run_id": rid}), encoding="utf-8")
        return rid

    old_a, old_b = map(legacy, comparison_files)
    text = verify(old_a, old_b)
    assert "Legacy v2" in text and "road grip not recorded" in text
    assert "Driver request: 80%\nRequested maximum cell length: 1 m\n" in text
    assert "Assumed uniform road grip:" not in text and "Replay assumes 1.0." in text
    assert text.count("392 samples · 16 metrics") == 2
    assert text.count(" · limit ") == 16 and "tire.road_grip_multiplier" not in text
    for pair in ((a, old_b), (old_a, b)):
        with pytest.raises(ValueError, match="Incompatible laps"):
            verify(*pair)
    for marker in ("conditions", "channel", "profile", "effective", "base"):
        with pytest.raises(ValueError, match="Incompatible laps"):
            verify(old_a, legacy(comparison_files[1], keep=marker))
