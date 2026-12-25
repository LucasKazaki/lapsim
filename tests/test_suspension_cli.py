"""Pure normal-CLI contracts; clock fixtures are not native-physics evidence."""

import builtins
import json
from dataclasses import asdict

import pytest

from lapsim.experiments import suspension_study as study
from test_suspension_compare import fixture_record, seal
from test_suspension_study import ClockPlant


@pytest.fixture(scope="module")
def original_record():
    result = study.run_study(
        study.SuspensionScenario(settle_s=1.0, maneuver_s=0.1, plant_step_s=0.001),
        plant_factory=ClockPlant,
    )
    return json.loads(json.dumps(result))


@pytest.fixture
def record(original_record):
    return json.loads(json.dumps(original_record))


@pytest.fixture(autouse=True)
def forbid_optional_engine_import(monkeypatch):
    original_import = builtins.__import__

    def checked_import(name, *args, **kwargs):
        if name.startswith("pychrono") or name == "lapsim.dynamics.chrono_vehicle":
            pytest.fail("CLI contract imported the optional native backend")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", checked_import)


def unexpected_work(*args, **kwargs):
    pytest.fail("Invalid CLI options reached file I/O or simulation work")


@pytest.fixture
def forbid_work(monkeypatch):
    for name in (
        "read_json_bounded",
        "run_study",
        "replay_study",
        "inspect_study_record",
        "write_text_atomic",
    ):
        monkeypatch.setattr(study, name, unexpected_work)


def expected_stdout(record):
    return {
        "content_id": record["content_id"],
        "metrics": record["payload"]["metrics"],
        "execution": record["execution"],
    }


@pytest.mark.parametrize(
    "options,expected",
    [
        (
            [
                "--scenario",
                "drive",
                "--settle",
                "6.003",
                "--maneuver",
                "0.101",
                "--plant-step",
                "0.0005",
                "--controller-period",
                "0.01",
                "--logging-period",
                "0.025",
                "--driveshaft-torque",
                "40",
                "--steering",
                "0.06",
                "--settle-braking",
                "0.2",
            ],
            {
                "scenario_id": "drive",
                "settle_s": 6.003,
                "maneuver_s": 0.101,
                "plant_step_s": 0.0005,
                "controller_period_s": 0.01,
                "logging_period_s": 0.025,
                "driveshaft_torque_nm": 40.0,
                "steering": 0.06,
                "settle_braking": 0.2,
            },
        ),
        (
            [
                "--scenario",
                "steer",
                "--settle",
                "1.003",
                "--maneuver",
                "0.203",
                "--plant-step",
                "0.001",
                "--controller-period",
                "0.007",
                "--logging-period",
                "0.025",
                "--driveshaft-torque",
                "73.5",
                "--steering",
                "-0.12",
                "--settle-braking",
                "0.35",
            ],
            {
                "scenario_id": "steer",
                "settle_s": 1.003,
                "maneuver_s": 0.203,
                "plant_step_s": 0.001,
                "controller_period_s": 0.007,
                "logging_period_s": 0.025,
                "driveshaft_torque_nm": 73.5,
                "steering": -0.12,
                "settle_braking": 0.35,
            },
        ),
    ],
)
def test_fresh_cli_routes_all_nine_scenario_fields_and_keeps_output_contract(
    options, expected, record, tmp_path, monkeypatch, capsys
):
    calls = []

    def run(scenario, *, cancel, progress):
        assert isinstance(scenario, study.SuspensionScenario)
        calls.append(asdict(scenario))
        assert cancel is None
        progress(0.5)
        return record

    monkeypatch.setattr(study, "run_study", run)
    destination = tmp_path / "new-study.json"
    assert study.main([*options, "--output", str(destination)]) == 0
    assert calls == [expected]
    output = capsys.readouterr()
    assert json.loads(output.out) == expected_stdout(record)
    assert "Native suspension study: 50%" in output.err
    assert json.loads(destination.read_text(encoding="utf-8")) == record


def test_fresh_cli_defaults_remain_the_existing_scenario(record, monkeypatch, capsys):
    calls = []

    def run(scenario, **kwargs):
        calls.append(asdict(scenario))
        return record

    monkeypatch.setattr(study, "run_study", run)
    assert study.main([]) == 0
    assert calls == [
        {
            "scenario_id": "drive",
            "settle_s": 6.0,
            "maneuver_s": 2.0,
            "plant_step_s": 0.0005,
            "controller_period_s": 0.01,
            "logging_period_s": 0.02,
            "driveshaft_torque_nm": 40.0,
            "steering": 0.06,
            "settle_braking": 0.2,
        }
    ]
    assert json.loads(capsys.readouterr().out) == expected_stdout(record)


@pytest.mark.parametrize(
    "options,error_field",
    [
        (["--settle", "nan"], "settle_s"),
        (["--maneuver", "0.0995"], "maneuver_s"),
        (["--driveshaft-torque", "inf"], "driveshaft_torque_nm"),
        (["--steering", "0.251"], "steering"),
        (["--settle-braking", "1.001"], "settle_braking"),
        (["--controller-period", "0.01025"], "controller_period_s"),
        (["--logging-period", "0.02525"], "logging_period_s"),
        (["--plant-step", "nan"], "plant_step_s"),
        (
            ["--settle", "10", "--maneuver", "10", "--plant-step", "0.0001"],
            "plant-step budget",
        ),
        (
            [
                "--settle",
                "1.0005",
                "--maneuver",
                "0.9995",
                "--plant-step",
                "0.0005",
                "--controller-period",
                "0.001",
                "--logging-period",
                "0.001",
            ],
            "sample budget",
        ),
    ],
)
def test_fresh_cli_validates_before_any_file_or_engine_work(
    options, error_field, forbid_work, capsys
):
    assert study.main(options) == 1
    output = capsys.readouterr()
    assert error_field in output.err and "Traceback" not in output.err
    assert output.out == ""


@pytest.mark.parametrize("mode", ("--replay", "--inspect"))
@pytest.mark.parametrize(
    "run_options",
    [
        ["--scenario", "drive"],
        ["--plant-step", "0.0005"],
        ["--settle", "6"],
        ["--maneuver", "2"],
        ["--controller-period", "0.01"],
        ["--logging-period", "0.02"],
        ["--driveshaft-torque", "40"],
        ["--steering", "0.06"],
        ["--settle-braking", "0.2"],
    ],
)
def test_saved_modes_reject_explicit_fresh_options_even_when_they_equal_defaults(
    mode, run_options, forbid_work, capsys
):
    assert study.main([mode, "must-not-be-read.json", *run_options]) == 1
    assert mode in capsys.readouterr().err


def test_replay_keeps_saved_scenario_output_and_live_stop_callback(
    record, tmp_path, monkeypatch, capsys
):
    source = tmp_path / "saved.json"
    source.write_text(json.dumps(record), encoding="utf-8")
    before = source.read_bytes(), source.stat().st_mtime_ns
    destination = tmp_path / "replayed.json"
    stop = tmp_path / "STOP"
    calls = []

    def replay(saved, *, cancel):
        calls.append((saved, cancel))
        assert not cancel()
        return saved

    monkeypatch.setattr(study, "run_study", unexpected_work)
    monkeypatch.setattr(study, "replay_study", replay)
    assert (
        study.main(
            [
                "--replay",
                str(source),
                "--output",
                str(destination),
                "--stop-file",
                str(stop),
            ]
        )
        == 0
    )
    assert calls[0][0] == record
    assert calls[0][0]["payload"]["scenario"]["settle_s"] == 1.0
    assert calls[0][0]["payload"]["scenario"]["plant_step_s"] == 0.001
    stop.touch()
    assert calls[0][1]()
    assert json.loads(destination.read_text(encoding="utf-8")) == record
    assert json.loads(capsys.readouterr().out) == expected_stdout(record)
    assert (source.read_bytes(), source.stat().st_mtime_ns) == before


@pytest.mark.parametrize("replay_mode", (False, True))
def test_cancelled_cli_preserves_existing_destination_and_returns_130(
    replay_mode, record, tmp_path, monkeypatch, capsys
):
    source = tmp_path / "saved.json"
    source.write_text(json.dumps(record), encoding="utf-8")
    before = source.read_bytes(), source.stat().st_mtime_ns
    destination = tmp_path / "old-result.json"
    destination.write_bytes(b"keep the old completed result")
    stop = tmp_path / "STOP"
    stop.touch()

    def cancel(*args, cancel, **kwargs):
        assert cancel()
        raise study.StudyCancelled("requested stop")

    monkeypatch.setattr(study, "run_study", cancel)
    monkeypatch.setattr(study, "replay_study", cancel)
    options = ["--output", str(destination), "--stop-file", str(stop)]
    if replay_mode:
        options.extend(["--replay", str(source)])
    assert study.main(options) == 130
    assert destination.read_bytes() == b"keep the old completed result"
    assert (source.read_bytes(), source.stat().st_mtime_ns) == before
    output = capsys.readouterr()
    assert output.out == "" and "requested stop" in output.err


@pytest.mark.parametrize("alias_kind", ("same", "hardlink"))
def test_replay_input_aliases_are_rejected_before_any_read_or_write(
    alias_kind, record, tmp_path, forbid_work, capsys
):
    source = tmp_path / "saved.json"
    source.write_text(json.dumps(record), encoding="utf-8")
    before = source.read_bytes(), source.stat().st_mtime_ns
    destination = source
    if alias_kind == "hardlink":
        destination = tmp_path / "alias.json"
        destination.hardlink_to(source)
    assert study.main(["--replay", str(source), "--output", str(destination)]) == 1
    assert "input" in capsys.readouterr().err
    assert (source.read_bytes(), source.stat().st_mtime_ns) == before


def test_inspect_stays_passive_and_leaves_input_unchanged(
    record, tmp_path, monkeypatch, capsys
):
    source = tmp_path / "saved.json"
    source.write_text(json.dumps(record), encoding="utf-8")
    before = source.read_bytes(), source.stat().st_mtime_ns
    for name in ("run_study", "replay_study", "write_text_atomic"):
        monkeypatch.setattr(study, name, unexpected_work)
    assert study.main(["--inspect", str(source)]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["saved_content_id"] == record["content_id"]
    assert output["checks"]["fresh_native_replay"] == "not run"
    assert (source.read_bytes(), source.stat().st_mtime_ns) == before


def test_replay_and_inspect_remain_mutually_exclusive(forbid_work):
    with pytest.raises(SystemExit) as error:
        study.main(["--replay", "a.json", "--inspect", "b.json"])
    assert error.value.code == 2


def test_help_lists_every_current_scenario_setting_without_native_work(
    forbid_work, capsys
):
    with pytest.raises(SystemExit) as error:
        study.main(["--help"])
    assert error.value.code == 0
    help_text = capsys.readouterr().out
    for option in (
        "--scenario",
        "--plant-step",
        "--settle",
        "--maneuver",
        "--controller-period",
        "--logging-period",
        "--driveshaft-torque",
        "--steering",
        "--settle-braking",
    ):
        assert option in help_text


@pytest.mark.parametrize("mode", ("fresh", "replay"))
@pytest.mark.parametrize("stop_phase", ("execution", "serialization"))
def test_late_stop_preserves_output_and_suppresses_success(
    mode, stop_phase, record, tmp_path, monkeypatch, capsys
):
    source = tmp_path / "saved.json"
    source.write_text(json.dumps(record), encoding="utf-8")
    destination = tmp_path / "existing.json"
    destination.write_text("existing user output", encoding="utf-8")
    before = destination.read_bytes(), destination.stat().st_mtime_ns
    stop = tmp_path / "STOP"

    def execute(*args, **kwargs):
        if stop_phase == "execution":
            stop.touch()
        return record

    canonical_json = study._canonical_json

    def serialize(value):
        text = canonical_json(value)
        if stop_phase == "serialization":
            stop.touch()
        return text

    monkeypatch.setattr(study, "run_study", execute)
    monkeypatch.setattr(study, "replay_study", execute)
    monkeypatch.setattr(study, "_canonical_json", serialize)
    options = ["--output", str(destination), "--stop-file", str(stop)]
    if mode == "replay":
        options.extend(["--replay", str(source)])
    assert study.main(options) == 130
    output = capsys.readouterr()
    assert output.out == ""
    assert "before export" in output.err
    assert (destination.read_bytes(), destination.stat().st_mtime_ns) == before


@pytest.mark.parametrize("mode", ("fresh", "replay"))
@pytest.mark.parametrize("ending", ("\n", "\r\n"), ids=("lf", "crlf"))
@pytest.mark.parametrize("excess", (0, 1), ids=("exact", "over"))
def test_cli_output_byte_boundary(mode, ending, excess, tmp_path, monkeypatch, capsys):
    assert study.MAX_BYTES == 8_000_000
    monkeypatch.setattr(study, "linesep", ending)
    record = fixture_record()
    model = record["payload"]["model"]
    model["padding"] = "\u00e9\n"
    size = len(study._canonical_json(record).encode("utf-8"))
    model["padding"] += "x" * (8_000_000 + excess - len(ending) - size)
    seal(record)
    body = study._canonical_json(record).encode("utf-8")
    expected = body + ending.encode("ascii")
    assert len(expected) == 8_000_000 + excess
    assert len(body) <= 8_000_000
    ids = record["content_id"], record["receipt_id"]
    monkeypatch.setattr(study, "run_study", lambda *args, **kwargs: record)
    destination = tmp_path / "existing.json"
    destination.write_bytes(b"prior output")
    before = destination.read_bytes(), destination.stat().st_mtime_ns
    options = ["--output", str(destination)]
    if mode == "replay":
        # Valid input without a terminator. Output must budget its own terminator.
        source = tmp_path / "saved.json"
        source.write_bytes(body)
        options.extend(["--replay", str(source)])

    writer = study.write_text_atomic
    calls = []

    def checked_write(path, text, *, newline):
        assert not excess and newline == ""
        assert text.encode("utf-8") == expected
        calls.append(path)
        writer(path, text, newline=newline)

    monkeypatch.setattr(study, "write_text_atomic", checked_write)
    status = study.main(options)
    output = capsys.readouterr()
    if excess:
        assert status == 1 and output.out == "" and not calls
        message = "Completed suspension record exceeds the replay byte budget"
        assert message in output.err
        assert (destination.read_bytes(), destination.stat().st_mtime_ns) == before
        too_large = tmp_path / "oversize.json"
        too_large.write_bytes(expected)
        with pytest.raises(ValueError, match="exceeds the size limit"):
            study.read_study_record(too_large)
    else:
        assert status == 0 and calls == [destination]
        assert json.loads(output.out) == expected_stdout(record)
        assert destination.read_bytes() == expected
        reopened = study.read_study_record(destination)
        assert (reopened["content_id"], reopened["receipt_id"]) == ids
        assert reopened == json.loads(body)


def _clock_scenario_with_body_size(monkeypatch, body_bytes):
    """Size one deterministic record without changing the serializer or budget."""
    monkeypatch.setattr(study, "perf_counter", lambda: 0.0)
    monkeypatch.setattr(study, "process_time", lambda: 0.0)
    monkeypatch.setattr(study, "_peak_memory_bytes", lambda: None)
    monkeypatch.setattr(
        study, "_code_identity", lambda: {"code_commit": None, "dirty_worktree": None}
    )
    padding = ""
    monkeypatch.setattr(ClockPlant, "provenance", lambda self: {"pad": padding})
    scenario = study.SuspensionScenario(
        settle_s=1.0, maneuver_s=0.1, plant_step_s=0.001
    )
    seed = study.run_study(scenario, plant_factory=ClockPlant)
    size = len(study._canonical_json(seed).encode("utf-8"))
    assert size < body_bytes
    padding = "x" * (body_bytes - size)
    return scenario


@pytest.mark.parametrize("excess", (0, 1), ids=("exact", "over"))
def test_study_producer_limits_canonical_body(excess, monkeypatch):
    monkeypatch.setattr(study, "linesep", "\r\n")
    scenario = _clock_scenario_with_body_size(monkeypatch, 8_000_000 + excess)
    plant = ClockPlant()
    if excess:
        with pytest.raises(ValueError, match="Completed suspension record exceeds"):
            study.run_study(scenario, plant_factory=lambda: plant)
    else:
        record = study.run_study(scenario, plant_factory=lambda: plant)
        assert len(study._canonical_json(record).encode("utf-8")) == 8_000_000
    assert plant.closed


def test_stop_on_close_precedes_oversize_body_refusal(monkeypatch):
    scenario = _clock_scenario_with_body_size(monkeypatch, 8_000_001)
    plant = ClockPlant()
    with pytest.raises(study.StudyCancelled, match="before completion"):
        study.run_study(
            scenario, plant_factory=lambda: plant, cancel=lambda: plant.closed
        )
    assert plant.closed


@pytest.mark.parametrize("mode", ("fresh", "replay"))
@pytest.mark.parametrize("ending", ("\n", "\r\n"), ids=("lf", "crlf"))
@pytest.mark.parametrize(
    "body_bytes,export",
    [(7_999_999, False), (8_000_000, False), (7_999_999, True)],
)
def test_native_terminator_only_on_export(
    mode, ending, body_bytes, export, tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(study, "linesep", ending)
    scenario = _clock_scenario_with_body_size(monkeypatch, body_bytes)
    real_run = study.run_study
    reference = real_run(scenario, plant_factory=ClockPlant)
    body = study._canonical_json(reference).encode("utf-8")
    assert len(body) == body_bytes
    completed = []

    def clock_run(scenario, *, cancel=None, progress=None):
        plant = ClockPlant()
        result = real_run(
            scenario, cancel=cancel, progress=progress, plant_factory=lambda: plant
        )
        assert plant.closed
        assert study._canonical_json(result).encode("utf-8") == body
        completed.append(result["receipt_id"])
        return result

    monkeypatch.setattr(study, "run_study", clock_run)
    if mode == "replay":
        source = tmp_path / "saved.json"
        source.write_bytes(body)
        options = ["--replay", str(source)]
    else:
        options = ["--settle", "1.0", "--maneuver", "0.1", "--plant-step", "0.001"]
    destination = tmp_path / "existing.json"
    destination.write_bytes(b"prior output")
    before = destination.read_bytes(), destination.stat().st_mtime_ns
    if export:
        options.extend(["--output", str(destination)])
    else:
        monkeypatch.setattr(study, "_serialized_output", unexpected_work)
    if not export or ending == "\r\n":
        monkeypatch.setattr(study, "write_text_atomic", unexpected_work)

    status = study.main(options)
    output = capsys.readouterr()
    assert completed == [reference["receipt_id"]]
    if mode == "replay":
        assert source.read_bytes() == body
    if export and ending == "\r\n":
        assert len(body) + 2 == 8_000_001
        assert status == 1 and not output.out
        assert "Completed suspension record exceeds" in output.err
    else:
        assert status == 0 and json.loads(output.out) == expected_stdout(reference)
    if export and ending == "\n":
        assert destination.stat().st_size == 8_000_000
        assert destination.read_bytes() == body + b"\n"
        reopened = study.read_study_record(destination)
        assert reopened["receipt_id"] == reference["receipt_id"]
    else:
        assert (destination.read_bytes(), destination.stat().st_mtime_ns) == before


def test_stop_during_oversize_serialization_wins(tmp_path, monkeypatch, capsys):
    record = fixture_record()
    record["payload"]["model"]["padding"] = "x" * 8_000_000
    seal(record)
    destination = tmp_path / "existing.json"
    destination.write_bytes(b"prior output")
    before = destination.read_bytes(), destination.stat().st_mtime_ns
    stop = tmp_path / "STOP"
    canonical = study._canonical_json

    def serialize(value):
        text = canonical(value)
        stop.touch()
        return text

    monkeypatch.setattr(study, "run_study", lambda *args, **kwargs: record)
    monkeypatch.setattr(study, "_canonical_json", serialize)
    monkeypatch.setattr(study, "write_text_atomic", unexpected_work)
    assert study.main(["--output", str(destination), "--stop-file", str(stop)]) == 130
    output = capsys.readouterr()
    assert not output.out and "before export" in output.err
    assert (destination.read_bytes(), destination.stat().st_mtime_ns) == before


@pytest.mark.parametrize(
    "mode,existing,interrupt",
    [
        pytest.param("fresh", True, True, id="fresh-existing-stop"),
        pytest.param("fresh", True, False, id="fresh-existing-replace"),
        pytest.param("fresh", False, True, id="fresh-absent-stop"),
        pytest.param("fresh", False, False, id="fresh-absent-replace"),
        pytest.param("replay", True, True, id="replay-existing-stop"),
        pytest.param("replay", True, False, id="replay-existing-replace"),
        pytest.param("replay", False, True, id="replay-absent-stop"),
        pytest.param("replay", False, False, id="replay-absent-replace"),
    ],
)
def test_cli_stop_before_atomic_replace(
    mode, existing, interrupt, tmp_path, monkeypatch, capsys
):
    from contextlib import contextmanager
    from pathlib import Path
    from types import SimpleNamespace

    from lapsim.experiments import record_io

    def snapshot(path):
        return path.read_bytes(), path.stat().st_mtime_ns

    record = fixture_record()
    body = study._canonical_json(record).encode("utf-8")
    expected = body + study.linesep.encode("ascii")
    destination = tmp_path / "result.json"
    stop = tmp_path / "STOP"
    options = ["--output", str(destination), "--stop-file", str(stop)]
    if existing:
        prior = fixture_record(logging=0.05)
        destination.write_bytes(study._canonical_json(prior).encode("utf-8"))
        before = snapshot(destination)
        assert study.read_study_record(destination) == prior
        assert prior["content_id"] != record["content_id"]

    if mode == "replay":
        # Same payload, distinct saved receipt. Replaying must export the new one.
        saved = json.loads(body)
        saved["execution"]["python"] = "previous-fixture"
        seal(saved)
        assert saved["receipt_id"] != record["receipt_id"]
        source = tmp_path / "saved.json"
        source.write_bytes(study._canonical_json(saved).encode("utf-8"))
        source_before = snapshot(source)
        options.extend(["--replay", str(source)])
    else:
        options.extend(
            ["--settle", "1.0", "--maneuver", "0.1", "--plant-step", "0.001"]
        )

    def analytic_run(scenario, *, cancel=None, progress=None):
        assert cancel is not None and asdict(scenario) == record["payload"]["scenario"]
        return record

    real_open, real_exists = Path.open, Path.exists
    real_replace = record_io.os.replace
    opened, events = [], []

    @contextmanager
    def split_write(stream):
        with stream:

            def write(text):
                middle = len(text) // 2
                count = stream.write(text[:middle])
                stream.flush()
                if interrupt:
                    stop.touch()
                events.append(("mid-write", stream.closed, real_exists(stop)))
                return count + stream.write(text[middle:])

            yield SimpleNamespace(write=write)
        events.append(("close", stream.closed))

    def watch_open(path, mode="r", *args, **kwargs):
        stream = real_open(path, mode, *args, **kwargs)
        if (
            mode == "w"
            and path.parent == destination.parent
            and path.name.startswith(destination.name + ".")
            and path.suffix == ".tmp"
        ):
            opened.append((path, stream))
            return split_write(stream)
        return stream

    def watch_exists(path, *args, **kwargs):
        present = real_exists(path, *args, **kwargs)
        if path == stop and opened:
            events.append(("poll", opened[-1][1].closed, present))
        return present

    def watch_replace(src, dst):
        events.append(("replace", src, dst))
        return real_replace(src, dst)

    with monkeypatch.context() as patch:
        patch.setattr(study, "run_study", analytic_run)
        patch.setattr(Path, "open", watch_open)
        patch.setattr(Path, "exists", watch_exists)
        patch.setattr(record_io, "os", SimpleNamespace(replace=watch_replace))
        status = study.main(options)
    output = capsys.readouterr()

    assert len(opened) == 1
    temporary, stream = opened[0]
    assert stream.closed and not temporary.exists()
    assert not list(tmp_path.glob("*.tmp"))
    assert stop.exists() is interrupt
    assert events[:3] == [
        ("mid-write", False, interrupt),
        ("close", True),
        ("poll", True, interrupt),
    ]
    if mode == "replay":
        assert snapshot(source) == source_before
        assert study.read_study_record(source) == saved
    if interrupt:
        assert events[3:] == [] and status == 130
        assert output.out == "" and "Study cancelled before replacement" in output.err
        if existing:
            assert snapshot(destination) == before
            assert study.read_study_record(destination) == prior
        else:
            assert not destination.exists()
    else:
        assert events[3:] == [("replace", temporary, destination)]
        assert status == 0 and json.loads(output.out) == expected_stdout(record)
        assert destination.read_bytes() == expected
        reopened = study.read_study_record(destination)
        assert reopened == json.loads(body)
        assert reopened["content_id"] == record["content_id"]
        assert reopened["receipt_id"] == record["receipt_id"]


def test_study_cli_save_stop_replay_and_reopen_on_clock(tmp_path, monkeypatch, capsys):
    """Exercise the real CLI, writer and passive read gates with a clock-only plant."""
    from lapsim.experiments.suspension_export import require_native_world_si_claims

    source = tmp_path / "study.json"
    destination = tmp_path / "replay.json"
    interrupt = tmp_path / "stop-second"
    real_run = study.run_study
    plants = []

    class InterruptibleClock(ClockPlant):
        def advance(self, step):
            super().advance(step)
            if len(plants) == 2 and self.steps == 10_020:
                interrupt.touch()

    def run_clock(scenario, *, cancel, progress=None):
        assert cancel is not None

        def factory():
            plant = InterruptibleClock()
            plants.append(plant)
            return plant

        return real_run(scenario, cancel=cancel, progress=progress, plant_factory=factory)

    monkeypatch.setattr(study, "run_study", run_clock)
    assert study.main([
        "--scenario", "steer", "--settle", "6", "--maneuver", "0.120",
        "--plant-step", "0.0006", "--controller-period", "0.012",
        "--logging-period", "0.012", "--stop-file", str(tmp_path / "stop-first"),
        "--output", str(source),
    ]) == 0
    saved = study.read_study_record(source)
    assert json.loads(capsys.readouterr().out) == expected_stdout(saved)
    payload = saved["payload"]
    assert payload["capabilities"]["backend_id"] == "clock_fixture"
    assert payload["samples"][500]["command"]["braking"] == 0.2
    assert payload["commands"][500]["request"]["braking"] == 0.0
    assert payload["samples"][501]["command"] == payload["commands"][500]["request"]
    assert payload["samples"][-1]["time_s"] == pytest.approx(6.12, rel=0, abs=1e-9)

    original = source.read_bytes()
    prior = fixture_record(logging=0.05)
    previous = study._canonical_json(prior).encode("utf-8")
    destination.write_bytes(previous)
    assert study.read_study_record(destination) == prior and previous != original
    prior_mtime = destination.stat().st_mtime_ns
    replay = ["--replay", str(source), "--output", str(destination), "--stop-file"]
    assert study.main([*replay, str(interrupt)]) == 130
    stopped = capsys.readouterr()
    assert not stopped.out and "cancelled at plant tick 10020" in stopped.err
    assert plants[1].closed and destination.read_bytes() == previous
    assert destination.stat().st_mtime_ns == prior_mtime
    assert source.read_bytes() == original and interrupt.exists()

    assert study.main([*replay, str(tmp_path / "stop-third")]) == 0
    fresh = study.read_study_record(destination)
    assert json.loads(capsys.readouterr().out) == expected_stdout(fresh)
    assert [p.steps for p in plants] == [10_200, 10_020, 10_200]
    assert all(p.closed for p in plants)
    assert fresh["receipt_id"] != prior["receipt_id"]
    assert fresh["payload"]["samples"] == payload["samples"]
    assert fresh["payload"]["commands"] == payload["commands"]
    assert source.read_bytes() == original and not list(tmp_path.glob("*.tmp"))
    for record in (saved, fresh):
        require_native_world_si_claims(record, context="plots")
        summary = study.inspect_study_record(record)
        assert summary["checks"]["fresh_native_replay"] == "not run"
