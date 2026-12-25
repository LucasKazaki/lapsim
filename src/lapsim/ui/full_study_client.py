"""Optional Four-wheel lab client. No host implementation or process control."""

from __future__ import annotations

import os
import tkinter as tk
from dataclasses import asdict, dataclass
from hashlib import sha256
from pathlib import Path
from stat import S_ISREG
from typing import Protocol
from uuid import uuid4

from lapsim.experiments.basic_dynamics import decode_json
from lapsim.experiments.dynamics_record import _canonical_json, _content_id
from lapsim.experiments.suspension_study import (
    MAX_BYTES, SuspensionScenario, inspect_study_record,
)

from .native_record_viewer import NativeRecordViewer


@dataclass(frozen=True, slots=True)
class StudyPlan:
    """Independent host pins, fixed before Run. Never derived from the output."""

    scenario: SuspensionScenario
    source_id: str          # _content_id(payload["source"])
    backend_id: str         # _content_id([capabilities, model]), including native binaries
    output_allowance: int   # operation-specific grant, never inferred from MAX_BYTES


@dataclass(frozen=True, slots=True)
class StudyRequest:
    request_id: str
    plan: StudyPlan


@dataclass(frozen=True, slots=True)
class Progress:
    operation_id: str
    sequence: int
    percent: int


@dataclass(frozen=True, slots=True)
class ExitNotice:
    operation_id: str
    sequence: int
    evidence_id: str


@dataclass(frozen=True, slots=True)
class Published:
    path: str
    size: int
    sha256: str
    content_id: str
    receipt_id: str


@dataclass(frozen=True, slots=True)
class VerifiedExit:
    """A verified custody result. Never construct this from progress or stdout."""

    request: StudyRequest
    notice: ExitNotice
    exit_code: int
    cause: str
    replaced: bool
    acknowledged_stop_id: str | None
    output: Published | None


class OwnerHandle(Protocol):
    """Host retains ownership through view closure, cleanup and release."""

    output_path: str

    def poll_nowait(self) -> Progress | ExitNotice | None: ...
    def request_stop(self, operation_id: str, stop_id: str) -> None: ...


@dataclass(frozen=True, slots=True)
class Accepted:
    operation_id: str
    owner_handle: OwnerHandle


@dataclass(frozen=True, slots=True)
class Refused:
    reason: str


class StudyHost(Protocol):
    """All methods must return immediately. Only the host can admit a study."""

    plan: StudyPlan

    def start_study(self, request: StudyRequest) -> Refused | Accepted: ...

    def verified_exit(
        self, request: StudyRequest, accepted: Accepted, notice: ExitNotice
    ) -> VerifiedExit | None:
        """Independent exit, publication, cleanup and release evidence, or None."""
        ...


def _invalid_evidence() -> ValueError:
    return ValueError("Full study evidence is missing or inconsistent")


def _require(condition):
    if not condition:
        raise _invalid_evidence()


def _identifier(value):
    return (
        type(value) is str and 0 < len(value) <= 256
        and value.isprintable() and value.strip() == value
    )


def _digest(value):
    return type(value) is str and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def _check_plan(plan):
    _require(type(plan) is StudyPlan and type(plan.scenario) is SuspensionScenario)
    _require(type(plan.scenario.scenario_id) is str)
    SuspensionScenario(**asdict(plan.scenario))  # repeat the stock bounds before submission
    _require(_digest(plan.source_id) and _digest(plan.backend_id))
    _require(type(plan.output_allowance) is int and plan.output_allowance > 0)


def _checked_record(path, output, plan):
    """Reader thread. Hash and decode the very same bytes, without re-opening."""
    cap = min(plan.output_allowance, MAX_BYTES)
    _require(path == Path(output.path) and path.is_absolute())
    _require(type(output.size) is int and 0 < output.size <= cap)
    _require(all(_digest(x) for x in (output.sha256, output.content_id, output.receipt_id)))
    with path.open("rb", buffering=0) as stream:
        info = os.fstat(stream.fileno())
        _require(S_ISREG(info.st_mode) and info.st_size == output.size)
        raw = stream.read(output.size)
        _require(os.fstat(stream.fileno()).st_size == output.size)
    _require(len(raw) == output.size and sha256(raw).hexdigest() == output.sha256)
    record = decode_json(raw, maximum_bytes=cap)
    summary = inspect_study_record(record)  # validates both hashes, structure and clocks
    _require(record["content_id"] == output.content_id and record["receipt_id"] == output.receipt_id)
    payload = record["payload"]
    _require(_content_id(payload["scenario"]) == _content_id(asdict(plan.scenario)))
    source = payload["source"]
    _require(source["code_commit"] is not None and type(source["dirty_worktree"]) is bool)
    _require(_content_id(source) == plan.source_id)
    _require(summary["checks"]["current_implementation_files"] == "match")
    caps, model = payload["capabilities"], payload["model"]
    # The backend identity covers an ordered pair, not a record object.
    backend_bytes = _canonical_json([caps, model]).encode("utf-8")
    _require(sha256(backend_bytes).hexdigest() == plan.backend_id)
    _require(caps["backend_id"] == "chrono_vehicle_10_cpu_v1" and caps["device"] == "CPU")
    _require(caps["topology_id"] == "synthetic_rear_driveshaft_open_differential")
    _require(model["profile_id"] == "chrono10_synthetic_sedan_shafts_brakes_v1")
    engine = model["engine"]
    _require(engine["name"] == "pychrono" and engine["version"] == "10.0.0")
    _require(engine["build"] == "py312h418371c_0" and engine["subdir"] == "win-64")
    modules = engine["native_modules_sha256"]
    _require(type(modules) is dict and len(modules) == 2 and all(map(_digest, modules.values())))
    _require(record["execution"]["platform"] == "Windows")
    return record, summary


class _OutputViewer(NativeRecordViewer):
    """Only the first primary generation has a verified-operation expectation."""

    def __init__(self, parent, dark, plan, output: Published):
        super().__init__(parent, dark=dark)
        self.plan = plan
        self.output = output
        self.expected_generation = self.generation + 1
        self.checked_pair = None
        self.record_shown = False
        self.displayed = False

    def _load(self, path, generation):
        if generation != self.expected_generation:
            return super()._load(path, generation)
        try:
            value = _checked_record(path, self.output, self.plan)
        except Exception:
            self._publish(generation, "record", None, "Saved bytes or study evidence did not verify.")
        else:
            self.checked_pair = value
            self._publish(generation, "record", value, None)

    def _accept_result(self, generation, kind, value, error):
        first = (
            kind == "record" and generation == self.expected_generation
            and generation == self.active_job == self.generation and not self.closed
        )
        if first and error is None and (value is None or value is not self.checked_pair):
            value, error = None, "Unexpected saved study result."
        super()._accept_result(generation, kind, value, error)
        if first:
            self.checked_pair = None
            self.record_shown = (
                error is None and value is not None
                and self.record is value[0] and self.summary is value[1]
                and self.selected_sample is value[0]["payload"]["samples"][0]
            )
            # A channel change can redraw the plot before the client's next poll.
            self.displayed = self.record_shown and self.force_plot_available is True


class FullStudyClient(tk.Frame):
    """One explicit fresh operation at a time, separate from planar A/B."""

    def __init__(self, parent, host: StudyHost, dark):
        super().__init__(parent, padx=10, pady=3)
        self.host, self.dark = host, dark
        self.closed = self.busy = False
        self.pending = self.accepted = self.viewer = None
        self.seen = set()
        self.run_button = tk.Button(self, text="Run Full study", command=self.run)
        self.run_button.pack(side="left")
        self.stop_button = tk.Button(self, text="Stop", state="disabled", command=self.stop)
        self.stop_button.pack(side="left", padx=5)
        self.status = tk.StringVar(self, "Ready")
        self.bind("<Destroy>", self._detach, add="+")
        try:
            self.plan = host.plan
            _check_plan(self.plan)
            s = self.plan.scenario
            label = (
                f"Chrono · {s.scenario_id} · settle {s.settle_s:g} s + {s.maneuver_s:g} s"
                f" · {s.driveshaft_torque_nm:g} N·m · steer {s.steering:g} · brake {s.settle_braking:g}"
                f"\nPlant / control / log (s) · {s.plant_step_s:g} / {s.controller_period_s:g} / {s.logging_period_s:g}"
            )
            tk.Label(self, text=label).pack(side="left", padx=4)
        except Exception:
            self.plan = None
            self.run_button.configure(state="disabled")
            self.status.set("No usable host study plan")
        tk.Label(self, textvariable=self.status, wraplength=350).pack(side="left", padx=4)

    def _detach(self, event):
        if event.widget is self:
            self.closed = True
            if self.pending is not None:
                self.after_cancel(self.pending)
            # No Stop, release or transfer of worker ownership on view closure.

    def _finish(self, message):
        self.status.set(message)
        self.stop_button.configure(state="disabled")
        self.accepted = self.viewer = None
        self.busy = False
        self.run_button.configure(state="normal")

    def _unresolved(self):
        # Keep admission locked. Missing evidence never implies a worker exit.
        self.status.set("Unresolved · host reconciliation required")

    def run(self):
        if self.closed or self.busy or self.plan is None:
            return
        self.busy = True
        self.run_button.configure(state="disabled")
        self.status.set("Requesting Full study")
        self.sequence, self.percent = 0, -1
        self.stop_id = None
        try:
            _check_plan(self.plan)
            self.request = StudyRequest(uuid4().hex, self.plan)
            response = self.host.start_study(self.request)
            if self.closed:
                return
            if type(response) is Refused:
                reason = response.reason if _identifier(response.reason) else "Host declined"
                self._finish("Refused · " + reason)
                return
            if type(response) is not Accepted:
                raise _invalid_evidence()
            _require(_identifier(response.operation_id))
            _require(response.operation_id not in self.seen)
            self.seen.add(response.operation_id)
            self.accepted = response
            self.path = response.owner_handle.output_path
            _require(type(self.path) is str and Path(self.path).is_absolute())
            self.status.set("Study accepted · awaiting progress")
            self.stop_button.configure(state="normal")
            self.pending = self.after(80, self._poll)
        except Exception:
            if not self.closed:
                self._unresolved()

    def stop(self):
        if self.closed or self.accepted is None or self.stop_id is not None:
            return
        self.stop_id = uuid4().hex
        self.stop_button.configure(state="disabled")
        self.status.set("Stop requested · awaiting confirmed outcome")
        try:
            self.accepted.owner_handle.request_stop(self.accepted.operation_id, self.stop_id)
        except Exception:
            if not self.closed:
                self.status.set("Stop delivery uncertain · awaiting confirmed outcome")

    def _poll(self):
        self.pending = None
        if self.closed:
            return
        try:
            if self.viewer is not None:
                self._check_display()
            else:
                if self.accepted is None:
                    raise _invalid_evidence()
                event = self.accepted.owner_handle.poll_nowait()
                if self.closed:
                    return
                if event is not None:
                    self._event(event)
        except Exception:
            if not self.closed:
                self._unresolved()
            return
        if self.busy and not self.closed:
            self.pending = self.after(80, self._poll)

    def _event(self, event: Progress | ExitNotice):
        _require(type(event) in (Progress, ExitNotice))
        _require(_identifier(event.operation_id) and type(event.sequence) is int)
        if self.accepted is None:
            raise _invalid_evidence()
        if event.operation_id != self.accepted.operation_id:
            return
        if type(event) is Progress and event.sequence <= self.sequence:
            return
        _require(event.sequence == self.sequence + 1)
        self.sequence = event.sequence
        if type(event) is Progress:
            _require(type(event.percent) is int and self.percent < event.percent <= 100)
            self.percent = event.percent
            if self.stop_id is None:
                self.status.set(f"Progress {self.percent}% · awaiting exit and save")
            return

        if type(event) is not ExitNotice:
            raise _invalid_evidence()
        _require(_identifier(event.evidence_id))
        result = self.host.verified_exit(self.request, self.accepted, event)
        if self.closed:
            return
        if type(result) is not VerifiedExit or type(result.notice) is not ExitNotice:
            raise _invalid_evidence()
        _require(type(result.notice.sequence) is int and result.notice == event)
        _require(type(result.request) is StudyRequest and type(result.cause) is str)
        _require(_content_id(asdict(result.request)) == _content_id(asdict(self.request)))
        _require(type(result.exit_code) is int and type(result.replaced) is bool)
        self.stop_button.configure(state="disabled")
        if result.exit_code == 130:
            _require(result.cause == "cooperative_stop" and self.stop_id is not None)
            _require(type(result.acknowledged_stop_id) is str and result.acknowledged_stop_id == self.stop_id)
            _require(not result.replaced and result.output is None)
            self._finish("Cancelled · worker exited, no save replaced")
            return
        _require(result.acknowledged_stop_id is None)
        if result.exit_code != 0:
            _require(result.cause == "failed" and not result.replaced and result.output is None)
            self._finish(f"Study failed · worker exit {result.exit_code}")
            return

        output = result.output
        _require(result.cause == "completed" and result.replaced)
        if type(output) is not Published:
            raise _invalid_evidence()
        _require(type(output.path) is str and output.path == self.path)
        self.accepted = None
        self.status.set("Worker exited · verifying saved study")
        self.viewer = _OutputViewer(self.winfo_toplevel(), self.dark.get(), self.plan, output)
        if not self.viewer.load_path(self.path):
            self._finish("Worker exited · record reader could not start")

    def _check_display(self):
        view = self.viewer
        if view is None:
            raise _invalid_evidence()
        if view.closed or view.generation != view.expected_generation:
            self._finish("Worker exited · study display unconfirmed")
        elif not view.busy:
            if not view.record_shown:
                self._finish("Worker exited · saved study could not be verified and displayed")
                return
            if not view.displayed or view.force_plot_available is not True:
                saved = "Stop did not cancel the save" if self.stop_id else "Saved"
                detail = "initial force plot unavailable" if not view.displayed else "force plot unavailable"
                self._finish(
                    f"{saved} · partial display · {detail} · verified receipt {view.output.receipt_id[:12]}"
                )
                return
            prefix = "Stop did not cancel the save" if self.stop_id else "Study complete"
            self._finish(f"{prefix} · opened verified receipt {view.output.receipt_id[:12]}")
