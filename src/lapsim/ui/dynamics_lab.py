"""Top-down, synthetic four-wheel maneuver comparison for the desktop app."""

from __future__ import annotations

import queue
import threading
from concurrent.futures import CancelledError
import tkinter as tk
from dataclasses import dataclass, field
from functools import partial
from math import degrees, isfinite, radians
from pathlib import Path
from tkinter import messagebox
from typing import TYPE_CHECKING, Any, Callable

from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
from matplotlib.figure import Figure

from lapsim.dynamics import (
    PlanarControls,
    PlanarEnvironment,
    PlanarRoad,
    PlanarRun,
    PlanarState,
    PlanarVehicleConfig,
    RectangularGripPatch,
    evaluate_planar_dynamics,
    run_planar_dynamics,
)
from lapsim.experiments.dynamics_record import (
    capture_dynamics_comparison,
    default_dynamics_run_directory,
)

from .lab_replay import verify_lab_record

if TYPE_CHECKING:
    from .lab_history import LabHistory


SYNTHETIC_CONFIG = {
    "mass_kg": 300.0,
    "yaw_inertia_kgm2": 160.0,
    "cg_to_front_axle_m": 0.8,
    "cg_to_rear_axle_m": 0.8,
    "front_track_m": 1.2,
    "rear_track_m": 1.2,
    "wheel_radius_m": 0.2,
    "wheel_inertia_kgm2": 0.3,
    "tire_mu": 1.5,
    "longitudinal_stiffness_n_per_slip": 7000.0,
    "cornering_stiffness_n_per_rad": 8000.0,
}
WHEEL_ABBREVIATIONS = ("FL", "FR", "RL", "RR")
FONT = ("Segoe UI", 10)
FONT_BOLD = ("Segoe UI", 10, "bold")


@dataclass(frozen=True, slots=True)
class ManeuverSettings:
    config: PlanarVehicleConfig
    initial_speed_mps: float
    steering_angle_rad: float
    duration_s: float
    output_step_s: float
    torque_a_nm: tuple[float, float, float, float]
    torque_b_nm: tuple[float, float, float, float]
    equal_total_required: bool = True
    environment: PlanarEnvironment = field(default_factory=PlanarEnvironment)

    def __post_init__(self) -> None:
        if not isinstance(self.config, PlanarVehicleConfig):
            raise ValueError("config must be PlanarVehicleConfig")
        if not isinstance(self.environment, PlanarEnvironment):
            raise ValueError("environment must be PlanarEnvironment")
        if not all(
            isfinite(value)
            for value in (
                self.initial_speed_mps,
                self.steering_angle_rad,
                self.duration_s,
                self.output_step_s,
                *self.torque_a_nm,
                *self.torque_b_nm,
            )
        ):
            raise ValueError("Maneuver inputs must be finite")
        if not 0.0 <= self.initial_speed_mps <= 40.0:
            raise ValueError("Starting speed must be between 0 and 40 m/s")
        if abs(degrees(self.steering_angle_rad)) > 30.0:
            raise ValueError("Steering must be within ±30° for this synthetic study")
        if not 0.0 < self.duration_s <= 10.0:
            raise ValueError("Duration must be greater than 0 and at most 10 s")
        if not 0.002 <= self.output_step_s <= 0.1:
            raise ValueError("Output step must be between 0.002 and 0.1 s")
        if any(abs(value) > 500.0 for value in (*self.torque_a_nm, *self.torque_b_nm)):
            raise ValueError("Each wheel torque must be within ±500 Nm")
        count = self.duration_s / self.output_step_s
        if not 1 <= round(count) <= 2000 or abs(count - round(count)) > 1e-8:
            raise ValueError("Duration must be an exact multiple of step, from 1 to 2000 steps")
        if self.equal_total_required and abs(sum(self.torque_a_nm) - sum(self.torque_b_nm)) > 1e-9:
            raise ValueError("A and B must have equal total wheel torque")

    @property
    def step_count(self) -> int:
        return round(self.duration_s / self.output_step_s)

    def controls(self, scenario: str) -> PlanarControls:
        if scenario not in {"A", "B"}:
            raise ValueError("scenario must be A or B")
        torques = self.torque_a_nm if scenario == "A" else self.torque_b_nm
        return PlanarControls(
            steering_angles_rad=(
                self.steering_angle_rad,
                self.steering_angle_rad,
                0.0,
                0.0,
            ),
            drive_torques_nm=torques,
        )


def run_maneuver_pair(
    settings: ManeuverSettings, *, progress: Callable[[str, int, int], None] | None = None,
) -> tuple[PlanarRun, PlanarRun]:
    """Run the same synthetic car/steering maneuver with two torque vectors."""

    starting_wheel_speed = settings.initial_speed_mps / settings.config.wheel_radius_m
    initial_state = PlanarState(
        u_mps=settings.initial_speed_mps,
        wheel_speeds_rad_s=(starting_wheel_speed,) * 4,
    )
    runs = []
    for scenario in ("A", "B"):
        controls = settings.controls(scenario)
        runs.append(
            run_planar_dynamics(
                settings.config,
                initial_state,
                (controls,) * settings.step_count,
                settings.output_step_s,
                environment=settings.environment,
                progress=None if progress is None else partial(progress, scenario),
            )
        )
    return runs[0], runs[1]


class _LabJob:
    """One worker ticket with a private terminal slot for this lab only."""

    def __init__(self) -> None:
        self.worker: threading.Thread | None = None
        self.starting = True
        self.start_error: Exception | None = None
        self._token = object()
        self._terminal: tuple[object, Any] | None = None
        self._lock = threading.Lock()
        self._pending = True

    @property
    def result(self):
        packet = self._terminal
        if packet is not None and packet[0] is self._token:
            return packet[1]
        return None

    def claim(self) -> bool:
        # Either the worker enters or startup failure revokes its ticket.
        with self._lock:
            if not self._pending:
                return False
            self._pending = False
            return True


class _HistoryJob(_LabJob):
    def __init__(self, run_id: str) -> None:
        super().__init__()
        self.run_id = run_id
        self.error: Exception | None = None

        self._progress: tuple[str, int, int] | None = None
        self.cancel_requested = False
        self.cancelled = False

    @property
    def progress(self) -> tuple[str, int, int] | None:
        with self._lock:
            return self._progress

    def request_cancel(self) -> bool:
        # Serialize the request with publication. A completed result belongs to
        # this job even if the Tk poll has not yet observed the worker exit.
        with self._lock:
            if (self.cancel_requested or self._terminal is not None
                    or self.error is not None or self.start_error is not None):
                return False
            self.cancel_requested = True
            return True

    def _checkpoint(self, side: str, completed: int, total: int) -> None:
        # A single latest value keeps the worker independent of the Tk clock.
        with self._lock:
            self._progress = (side, completed, total)
            if self.cancel_requested:
                raise CancelledError

    def run(self) -> None:
        if not self.claim():
            return
        with self._lock:
            if self.cancel_requested:
                self.cancelled = True
                return
        try:
            result = verify_lab_record(self.run_id, progress=self._checkpoint)
        except Exception as error:
            with self._lock:
                if isinstance(error, CancelledError) and self.cancel_requested:
                    self.cancelled = True
                else:
                    self.error = error
        else:
            with self._lock:
                # Also honor a request during the final report or file recheck.
                if self.cancel_requested:
                    self.cancelled = True
                else:
                    self._terminal = (self._token, result)


class _ComparisonJob(_LabJob):
    def __init__(
        self, settings: ManeuverSettings, previous_status: str, source_run_id: str | None = None,
    ) -> None:
        super().__init__()
        self.source_run_id = source_run_id
        self.settings = settings
        self.previous_status = previous_status

        self._progress: tuple[str, int, int] | None = None
        self.cancel_requested = False
        self.cancelled = False
        self.committing = False
        self.published = False
        self.save_warning: str | None = None
        self.fields: dict[str, str | bool] | None = None

    @property
    def progress(self) -> tuple[str, int, int] | None:
        with self._lock:
            return self._progress

    def request_cancel(self) -> bool:
        with self._lock:
            if (self.cancel_requested or self.committing
                    or self._terminal is not None or self.start_error is not None):
                return False
            self.cancel_requested = True
            return True

    def _checkpoint(self, side: str, completed: int, total: int) -> None:
        with self._lock:
            self._progress = (side, completed, total)
            if self.cancel_requested:
                raise CancelledError

    def _begin_commit(self) -> None:
        # The worker and Tk contend only for this decision. Never hold the
        # lock across disk I/O, even if the filesystem stalls or rejects it.
        with self._lock:
            if self.cancel_requested:
                raise CancelledError
            self.committing = True

    def _published(self) -> None:
        self.published = True

    def run(self) -> None:
        if not self.claim():
            return
        try:
            if self.cancel_requested:
                result = (None, None, None, CancelledError())
            else:
                result = DynamicsLab._compare_and_save(self.settings, self.source_run_id, job=self)
        except BaseException as error:
            # Keep even an interrupted worker's failure tied to this job.
            with self._lock:
                self._terminal = (self._token, (None, None, None, error))
            raise
        with self._lock:
            self.cancelled = (self.cancel_requested and not self.committing
                              and isinstance(result[3], CancelledError))
            self._terminal = (self._token, result)


class DynamicsLab:
    """A small desktop workspace for inspectable four-wheel dynamics studies."""

    _history: LabHistory | None = None
    history_button: tk.Button | None = None
    source_run_id: str | None = None
    open_draft: Callable[[
        tuple[str, ManeuverSettings] | tuple[str | None, dict[str, str | bool]],
    ], bool] | None = None
    _draft_baseline: dict[str, str | bool] | None = None
    _approved_draft: dict[str, str | bool] | None = None
    _root_review = False
    _desktop_disposing = False
    _draft_prompting = False
    close_dialog: tk.Toplevel | None = None
    draft_dialog: tk.Toplevel | None = None
    _draft_paths: list[Path]
    _previewed: tuple[Path, dict[str, str | bool], str | None] | None = None
    save_draft_button: tk.Button | None = None

    def __init__(self, parent: tk.Tk, *, dark: bool = False, study_host=None) -> None:
        self.window = tk.Toplevel(parent)
        self.window.title("LapSim · Four-wheel dynamics lab")
        width = max(984, min(1380, parent.winfo_screenwidth() - 40))
        height = max(666, min(870, parent.winfo_screenheight() - 102))
        position = "+12+8" if width < 1380 or height < 870 else ""
        self.window.minsize(984, 666)
        self.window.geometry(f"{width}x{height}{position}")
        self.is_dark = tk.BooleanVar(value=dark)
        self.config_vars = {
            key: tk.StringVar(value=f"{value:g}")
            for key, value in SYNTHETIC_CONFIG.items()
        }
        self.maneuver_vars = {
            "initial_speed_mps": tk.StringVar(value="12"),
            "steering_angle_deg": tk.StringVar(value="1"),
            "duration_s": tk.StringVar(value="1"),
            "output_step_s": tk.StringVar(value="0.01"),
        }
        default_torque = {
            "A": (0.0, 0.0, 120.0, 120.0),
            "B": (0.0, 0.0, 110.0, 130.0),
        }
        self.torque_vars = {
            scenario: tuple(tk.StringVar(value=f"{value:g}") for value in values)
            for scenario, values in default_torque.items()
        }
        self.equal_total = tk.BooleanVar(value=True)
        self.environment_vars = {
            "wind_world_x_mps": tk.StringVar(value="0"),
            "wind_world_y_mps": tk.StringVar(value="0"),
            "air_density_kgpm3": tk.StringVar(value="1.225"),
            "drag_area_m2": tk.StringVar(value="0.8"),
            "base_friction_multiplier": tk.StringVar(value="1"),
            "x_min_m": tk.StringVar(value="4"),
            "x_max_m": tk.StringVar(value="9"),
            "y_min_m": tk.StringVar(value="-1.5"),
            "y_max_m": tk.StringVar(value="0"),
            "patch_friction_multiplier": tk.StringVar(value="0.6"),
        }
        self.patch_enabled = tk.BooleanVar(value=False)
        self.inspected_scenario = tk.StringVar(value="A")
        self.status = tk.StringVar(value="Ready · synthetic model, not a team-car calibration")
        self.result_queue: queue.Queue[
            tuple[
                ManeuverSettings | None,
                tuple[PlanarRun, PlanarRun] | None,
                str | None,
                BaseException | None,
            ]
        ] = queue.Queue()
        self._comparison: _ComparisonJob | _HistoryJob | None = None
        self._close_requested = False
        self.settings: ManeuverSettings | None = None
        self.runs: tuple[PlanarRun, PlanarRun] | None = None
        self.figure: Figure | None = None
        self.canvas: FigureCanvasTkAgg | None = None
        self.view_note = tk.StringVar(master=self.window)
        self.draft_notice = tk.StringVar(master=self.window)
        self._study_host = study_host
        self._draft_baseline = self._draft_fields()
        self._build_window()
        self._prepare_layout(width, height)
        self._watch_inputs()
        self.view_notice.bind("<Destroy>", self._unwatch_inputs, add="+")
        self._apply_theme()
        self._closed = False
        self._poll_id = self.window.after(100, self._poll_result)
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        self.window.bind("<Destroy>", self._on_destroy, add="+")
        if self.canvas is not None:
            self.canvas.get_tk_widget().bind("<Destroy>", self._cancel_canvas_callbacks, add="+")

    def _build_window(self) -> None:
        header = self.header = tk.Frame(self.window, padx=10, pady=8)
        header.pack(fill="x")
        header.grid_columnconfigure(1, weight=1)
        tk.Label(
            header, text="Four-wheel dynamics lab", font=("Segoe UI", 16, "bold")
        ).grid(row=0, column=0)
        subtitle = tk.Label(
            header, text="SYNTHETIC MANEUVER · A/B TORQUE ALLOCATION",
            font=("Segoe UI", 9), anchor="w", justify="left", wraplength=240,
        )
        subtitle.grid(row=0, column=1, sticky="ew", padx=8)
        subtitle.bind("<Configure>", self._wrap_label)
        tk.Checkbutton(
            header, text="Dark mode", variable=self.is_dark,
            command=self._apply_theme, font=FONT,
        ).grid(row=0, column=4)
        self.control_study_button = tk.Button(
            header, text="Controlled A/B study", command=self._open_control_study,
            font=FONT, padx=8, pady=4,
        )
        self.control_study_button.grid(row=0, column=3, padx=6)
        self.component_study_button = tk.Button(
            header, text="Component materials", command=self._open_component_study,
            font=FONT, padx=8, pady=4,
        )
        self.component_study_button.grid(row=0, column=2)

        saved_actions = self.saved_actions = tk.Frame(self.window, padx=10, pady=4)
        saved_actions.pack(fill="x")
        for column in (2, 3):
            saved_actions.grid_columnconfigure(column, weight=1, uniform="notices")
        self.history_button = tk.Button(
            saved_actions, text="Open saved A/B…", command=self._open_history,
            font=FONT, padx=8, pady=4,
        )
        self.history_button.grid(row=0, column=0, padx=(0, 6))
        self.native_record_button = tk.Button(
            saved_actions, text="Open native record…", command=self._open_native_record,
            font=FONT, padx=8, pady=4,
        )
        self.native_record_button.grid(row=0, column=1)
        self.drafts_button = tk.Button(
            saved_actions, text="Drafts…", command=self._open_drafts, font=FONT, padx=8, pady=4,
        )
        self.drafts_button.grid(row=0, column=4, padx=(6, 0))
        self.native_note = tk.Label(
            saved_actions, font=FONT, anchor="w", justify="left", wraplength=290,
            text=("View saved records only · Chrono unavailable here"
                  if self._study_host is None else "Saved suspension telemetry · passive inspection"),
        )
        self.native_note.grid(row=0, column=2, sticky="ew", padx=8)
        self.view_notice = tk.Label(
            saved_actions, textvariable=self.view_note, font=FONT_BOLD,
            anchor="e", justify="right", wraplength=290,
        )
        self.view_notice.grid(row=0, column=3, sticky="ew")
        for notice in (self.native_note, self.view_notice):
            notice.bind("<Configure>", self._wrap_label)

        if self._study_host is not None:
            from .full_study_client import FullStudyClient

            self.full_study = FullStudyClient(self.window, self._study_host, self.is_dark)
            self.full_study.pack(fill="x")

        body = self.body = tk.Frame(self.window, padx=10, pady=4)
        body.pack(fill="both", expand=True)
        body.grid_columnconfigure(1, weight=1)
        body.grid_rowconfigure(0, weight=1)
        sidebar = tk.Frame(body, width=340)
        sidebar.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
        sidebar.grid_propagate(False)
        sidebar.grid_rowconfigure(0, weight=1)
        sidebar.grid_columnconfigure(0, weight=1)
        scroll_canvas = self.settings_canvas = tk.Canvas(sidebar, highlightthickness=0, bd=0)
        scroll_canvas.grid(row=0, column=0, sticky="nsew")
        scrollbar = self.settings_scrollbar = tk.Scrollbar(
            sidebar, orient="vertical", command=scroll_canvas.yview,
        )
        scrollbar.grid(row=0, column=1, sticky="ns")
        scroll_canvas.configure(yscrollcommand=scrollbar.set)
        panel = tk.Frame(scroll_canvas)
        panel_id = scroll_canvas.create_window((0, 0), window=panel, anchor="nw")
        panel.bind(
            "<Configure>",
            lambda _event: scroll_canvas.configure(scrollregion=scroll_canvas.bbox("all")),
        )
        scroll_canvas.bind(
            "<Configure>",
            lambda event: scroll_canvas.itemconfigure(panel_id, width=event.width),
        )
        self._build_inputs(panel)
        self.run_button = tk.Button(
            sidebar, text="Compare A and B", command=self._start_run,
            font=FONT_BOLD, relief="raised", bd=1, pady=5,
        )
        self.run_button.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(5, 0))
        self.cancel_button = tk.Button(
            sidebar, text="Cancel", command=self._cancel_comparison, state="disabled",
            font=FONT_BOLD, relief="raised", bd=1, pady=5,
        )
        self.cancel_button.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(5, 0))
        self.cancel_button.grid_remove()
        draft_bar = tk.Frame(sidebar)
        draft_bar.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(5, 0))
        self.save_draft_button = tk.Button(
            draft_bar, text="Save draft", font=FONT, padx=8, pady=3, command=self._save_draft_now,
        )
        self.save_draft_button.pack(side="left")
        self.draft_notice_label = tk.Label(
            draft_bar, textvariable=self.draft_notice, anchor="e", font=("Segoe UI", -12),
        )
        self.draft_notice_label.pack(side="right", fill="x", expand=True, padx=(6, 0))
        x11 = self.window.tk.call("tk", "windowingsystem") == "x11"
        for widget in (scroll_canvas, panel, *self._walk_widgets(panel)):
            widget.bind(
                "<MouseWheel>",
                lambda event: scroll_canvas.yview_scroll(-int(event.delta / 120), "units"),
            )
            if x11:
                widget.bind("<Button-4>", lambda _event: scroll_canvas.yview_scroll(-1, "units"))
                widget.bind("<Button-5>", lambda _event: scroll_canvas.yview_scroll(1, "units"))
        plot_frame = tk.Frame(body)
        plot_frame.grid(row=0, column=1, sticky="nsew")
        plot_frame.grid_rowconfigure(1, weight=1)
        plot_frame.grid_columnconfigure(0, weight=1)
        toolbar = self.toolbar = tk.Frame(plot_frame)
        toolbar.grid(row=0, column=0, sticky="ew", pady=(0, 4))
        tk.Label(toolbar, text="Inspect car").pack(side="left")
        self.scenario_menu = tk.OptionMenu(
            toolbar, self.inspected_scenario, "A", "B",
            command=lambda _value: self._draw_results(),
        )
        self.scenario_menu.configure(width=5, relief="raised", bd=1)
        self.scenario_menu.pack(side="left", padx=5)
        tk.Label(
            toolbar, text="Slide time cursor to inspect wheel forces and slip",
        ).pack(side="left", padx=8)
        self.figure = Figure(figsize=(9.4, 6.8), dpi=100, constrained_layout=True)
        # Reserve room below for the individual wheel callouts at the cursor.
        (self.ax_path, self.ax_yaw), (self.ax_slip, self.ax_car) = self.figure.subplots(
            2, 2, height_ratios=(0.68, 1.32),
        )
        self.canvas = FigureCanvasTkAgg(self.figure, master=plot_frame)
        self.canvas.get_tk_widget().grid(row=1, column=0, sticky="nsew")
        self.time_index = tk.IntVar(value=0)
        self.time_scale = tk.Scale(
            plot_frame, from_=0, to=1, orient="horizontal",
            variable=self.time_index, command=lambda _value: self._draw_results(),
            showvalue=False, label="Time cursor",
        )
        self.time_scale.grid(row=2, column=0, sticky="ew")
        metrics = self.metrics = tk.LabelFrame(
            plot_frame, text="Selected car at cursor", font=FONT_BOLD,
            padx=6, pady=5, bd=1, relief="solid",
        )
        metrics.grid(row=3, column=0, sticky="ew", pady=(3, 0))
        self.metric_values: dict[str, tk.StringVar] = {}
        for index, (key, label) in enumerate((
            ("time", "Time (s)"),
            ("forward", "Forward (m/s)"),
            ("lateral", "Leftward (m/s)"),
            ("heading", "Heading (deg)"),
            ("yaw", "Yaw rate (deg/s)"),
            ("moment", "Yaw moment (Nm)"),
            ("utilization", "Peak tire use (%)"),
            ("residual", "Power residual (W)"),
            ("airspeed", "Air speed (m/s)"),
            ("aero_x", "Aero Fx (N)"),
            ("aero_y", "Aero Fy (N)"),
            ("road", "Road coverage"),
        )):
            column = index % 4
            row = (index // 4) * 2
            tk.Label(metrics, text=label, font=("Segoe UI", 8)).grid(
                row=row, column=column, sticky="ew", padx=3,
            )
            value = tk.StringVar(value="—")
            self.metric_values[key] = value
            tk.Label(
                metrics, textvariable=value, relief="solid", bd=1,
                font=("Consolas", 10), padx=4, pady=2,
            ).grid(row=row + 1, column=column, sticky="ew", padx=3, pady=(0, 3))
            metrics.grid_columnconfigure(column, weight=1, uniform="metrics")
        self._draw_results()
        self.status_label = tk.Label(
            self.window,
            textvariable=self.status,
            anchor="w", padx=10, pady=5, font=("Segoe UI", 9), justify="left", wraplength=940,
        )
        self.status_label.pack(side="bottom", fill="x", before=body)
        self.status_label.bind("<Configure>", self._wrap_label)

    @staticmethod
    def _wrap_label(event: tk.Event) -> None:
        label = event.widget
        if isinstance(label, tk.Label) and event.width > 1:
            padding = label.winfo_pixels(label.cget("padx"))
            width = max(1, event.width - 2 * padding - 4)
            if label.winfo_pixels(label.cget("wraplength")) != width:
                label.configure(wraplength=width)

    def _prepare_layout(self, width: int, height: int) -> None:
        # Use the desktop's pixel-size convention without changing shared fonts,
        # the optional study host, or the sizes of any later child windows.
        self.compact_layout = False
        self._large_text = self.window.winfo_fpixels("1i") > 110
        self._compact_options: dict[tk.Widget, dict[str, Any]] = {
            self.header: {"padx": 6, "pady": 3},
            self.saved_actions: {"padx": 6, "pady": 2},
            self.body: {"padx": 6, "pady": 2},
            self.time_scale: {"font": ("Segoe UI", -12), "width": 12},
            self.status_label: {"font": ("Segoe UI", -12), "pady": 2},
        }
        for group in (self.header, self.saved_actions, self.body):
            for widget in self._walk_widgets(group):
                if not isinstance(widget, (
                    tk.Button, tk.Checkbutton, tk.Entry, tk.Label, tk.LabelFrame, tk.Menubutton,
                )):
                    continue
                font = self.window.tk.splitlist(str(widget.cget("font")))
                family = "Consolas" if "Consolas" in font else "Segoe UI"
                size = -18 if "16" in font else -11 if "8" in font else -12
                if family == "Consolas":
                    size = -13
                options = self._compact_options.setdefault(widget, {})
                options["font"] = (family, size, "bold" if "bold" in font else "normal")
                if isinstance(widget, (tk.Button, tk.Checkbutton, tk.Menubutton)):
                    options.update(padx=4, pady=2, highlightthickness=1)
                elif isinstance(widget, tk.LabelFrame):
                    options.update(padx=5, pady=3)
                elif isinstance(widget, tk.Label) and widget.master is self.metrics:
                    options.update(pady=1)
        self._ordinary_options = {
            widget: {key: widget.cget(key) for key in options}
            for widget, options in self._compact_options.items()
        }
        self._fit_layout(width, height)
        self.window.bind("<Configure>", self._on_resize, add="+")

    def _on_resize(self, event: tk.Event) -> None:
        if event.widget is self.window:
            self._fit_layout(event.width, event.height)

    def _fit_layout(self, width: int, height: int) -> None:
        compact = width < 1200 or height < 820 or self._large_text
        if compact == self.compact_layout:
            return
        self.compact_layout = compact
        styles = self._compact_options if compact else self._ordinary_options
        for widget, options in styles.items():
            widget.configure(**options)

    def _watch_inputs(self) -> None:
        # Successful presentation and recovery also update status. Compare
        # the effective values to the displayed settings, even after a late edit.
        variables = (
            *self.config_vars.values(), *self.maneuver_vars.values(),
            *self.environment_vars.values(), *self.torque_vars["A"],
            *self.torque_vars["B"], self.equal_total, self.patch_enabled, self.status,
        )
        self._view_traces = [
            (variable, variable.trace_add("write", self._refresh_view_note))
            for variable in variables
        ]

    def _unwatch_inputs(self, _event=None) -> None:
        for variable, token in self._view_traces:
            variable.trace_remove("write", token)
        self._view_traces.clear()

    def _refresh_view_note(self, *_args: str) -> None:
        if (hasattr(self, "draft_notice") and self.draft_notice.get()
                and self._draft_fields() != self._draft_baseline):
            self.draft_notice.set("")
        if self.settings is None:
            self.view_note.set("")
            return
        try:
            changed = self._read_settings() != self.settings
        except (ValueError, OverflowError):
            # Partially typed values cannot describe the saved result.
            changed = True
        self.view_note.set("Inputs changed · plots show the saved comparison" if changed else "")

    def _open_control_study(self):
        from .control_lab import ControlLab
        self.latest_control_study = ControlLab(self.window, dark=self.is_dark.get())
        return self.latest_control_study

    def _open_component_study(self):
        from .component_lab import ComponentLab
        self.latest_component_study = ComponentLab(self.window)
        return self.latest_component_study

    def _open_native_record(self):
        from .native_record_viewer import NativeRecordViewer
        self.latest_native_record_viewer = NativeRecordViewer(self.window, dark=self.is_dark.get())
        self.latest_native_record_viewer.open()
        return self.latest_native_record_viewer

    def _cancel_canvas_callbacks(self, _event=None):
        if self.canvas is None:
            return
        widget = self.canvas.get_tk_widget()
        for attribute in ("_idle_draw_id", "_event_loop_id"):
            identifier = getattr(self.canvas, attribute, None)
            if identifier is not None:
                widget.after_cancel(identifier)
                setattr(self.canvas, attribute, None)
        # Tk images must be released on their owning thread, including when
        # root.destroy() closes the window without using its close button.
        photo = getattr(self.canvas, "_tkphoto", None)
        if photo is not None and photo.name:
            photo.tk.call("image", "delete", photo.name)
            photo.name = None

    def _on_destroy(self, event):
        if event.widget is self.window:
            self._closed = True
            if self._poll_id is not None:
                self.window.after_cancel(self._poll_id)
                self._poll_id = None

    def _draft_variables(self) -> dict[str, tk.Variable]:
        return {
            **{f"config.{k}": v for k, v in self.config_vars.items()},
            **{f"maneuver.{k}": v for k, v in self.maneuver_vars.items()},
            **{f"environment.{k}": v for k, v in self.environment_vars.items()},
            **{f"torque.{side}.{i}": v for side, variables in self.torque_vars.items()
               for i, v in enumerate(variables)},
            "equal_total": self.equal_total,
            "patch_enabled": self.patch_enabled,
        }

    def _draft_fields(self) -> dict[str, str | bool]:
        # Preserve unfinished edits, significant digits and inactive patch fields.
        return {key: variable.get() for key, variable in self._draft_variables().items()}

    def _record_saved_inputs(self, job: _ComparisonJob) -> None:
        if job.fields is None or self._draft_baseline is None:
            return
        baseline = job.fields.copy()
        # Disabled rectangle bounds never entered the record. They still need
        # saving if the user edited them since opening this lab or draft.
        if not baseline["patch_enabled"]:
            for key in ("x_min_m", "x_max_m", "y_min_m", "y_max_m", "patch_friction_multiplier"):
                name = "environment." + key
                baseline[name] = self._draft_baseline[name]
        self._draft_baseline = baseline

    def _ask_draft(self) -> str:
        answer = "cancel"
        dialog = self.close_dialog = tk.Toplevel(self.window)
        dialog.withdraw()
        try:
            dialog.title("Unsaved Four-wheel settings")
            if self.window.winfo_viewable():
                dialog.transient(self.window)
            panel = tk.Frame(dialog, padx=18, pady=16)
            panel.pack(fill="both", expand=True)
            tk.Label(panel, text="Save these edits before closing?", font=FONT_BOLD).pack(anchor="w")
            tk.Label(
                panel, text="Save draft keeps the input fields, even unfinished values. "
                "It won’t run a comparison. Open Drafts… in the lab to resume. "
                "Discard leaves saved drafts and comparison results untouched.",
                wraplength=390, justify="left", font=FONT,
            ).pack(anchor="w", pady=(6, 16))
            row = tk.Frame(panel)
            row.pack(fill="x")

            def finish(choice: str) -> None:
                nonlocal answer
                answer = choice
                dialog.destroy()

            self.close_buttons = {}
            for choice, text in (("save", "Save draft"), ("discard", "Discard"), ("cancel", "Cancel")):
                button = tk.Button(row, text=text, command=partial(finish, choice), font=FONT, padx=10)
                button.pack(side="left", padx=4)
                self.close_buttons[choice] = button
            dialog.protocol("WM_DELETE_WINDOW", partial(finish, "cancel"))
            dialog.bind("<Escape>", lambda _: finish("cancel"))
            dialog.deiconify()
            dialog.wait_visibility()
            dialog.grab_set()
            self.close_buttons["cancel"].focus_set()
            dialog.wait_window()
            return answer
        finally:
            self.close_dialog = None
            self.close_buttons = {}
            if not self._closed and dialog.winfo_exists():
                dialog.destroy()

    def _plan_close_edits(self) -> tuple[dict[str, str | bool], str] | None:
        """Collect consent for these exact inputs without saving during another prompt."""
        if self._draft_prompting:
            return None
        if self._draft_baseline is None:
            return {}, "keep"
        self._draft_prompting = True
        try:
            fields = self._draft_fields()
            if fields == self._draft_baseline or fields == self._approved_draft:
                return fields, "keep"
            decision = self._ask_draft()
            if (decision not in ("save", "discard") or self._closed
                    or fields != self._draft_fields()):
                return None
            return fields, decision
        except (OSError, ValueError, tk.TclError) as error:
            self._draft_error(error)
            return None
        finally:
            self._draft_prompting = False

    def _draft_error(self, error: Exception) -> None:
        if not self._closed:
            messagebox.showerror("Lab stayed open", f"Your edits are still open. {error}",
                                 parent=self.window)

    def _commit_close_edits(self, fields: dict[str, str | bool], decision: str) -> bool:
        from .lab_draft import save_draft

        if self._closed or self._draft_prompting:
            return False
        if self._draft_baseline is None:
            return True
        self._draft_prompting = True
        try:
            if fields != self._draft_fields():
                return False
            if decision == "save":
                save_draft(fields, self.source_run_id)
                self._draft_baseline = fields
            self._approved_draft = fields
            return True
        except (OSError, ValueError, tk.TclError) as error:
            self._draft_error(error)
            return False
        finally:
            self._draft_prompting = False

    def _resolve_edits(self) -> bool:
        plan = self._plan_close_edits()
        return plan is not None and self._commit_close_edits(*plan)

    def _save_draft_now(self) -> None:
        """Save the form without retiring the lab or accepting it as a calculation."""
        from .lab_draft import save_draft

        if (self._closed or self._close_requested or self._root_review
                or self._draft_prompting or self._comparison is not None):
            return
        self._draft_prompting = True
        try:
            fields = self._draft_fields()
            path = save_draft(fields, self.source_run_id)
        except (OSError, ValueError, tk.TclError) as error:
            if not self._closed:
                messagebox.showerror("Cannot confirm draft", f"Your edits are still open. {error}",
                                     parent=self.window)
            return
        finally:
            self._draft_prompting = False
        self._draft_baseline = fields
        self._approved_draft = None
        if not self._closed:
            clock = path.stem.split("_", 1)[1][:6]
            saved = f"Saved {clock[:2]}:{clock[2:4]}:{clock[4:]} UTC"
            self.draft_notice.set(saved if fields == self._draft_fields() else "Newer edits unsaved")
            if self.draft_dialog is not None and self.draft_dialog.winfo_exists():
                self._refresh_drafts()

    def _refresh_drafts(self) -> None:
        from .lab_draft import list_drafts

        self.draft_list.delete(0, "end")
        self._draft_paths = []
        try:
            self._draft_paths = list_drafts()
        except (OSError, ValueError) as error:
            self._clear_preview(f"Cannot list drafts. {error}")
            return
        for path in self._draft_paths:
            self.draft_list.insert("end", path.stem)
        self._clear_preview("Select a draft to preview its inputs." if self._draft_paths else
                            "No drafts yet. Choose Save draft in the lab.")

    def _clear_preview(self, message: str) -> None:
        self._previewed = None
        self.resume_button.configure(state="disabled")
        self.draft_preview.configure(state="normal")
        self.draft_preview.delete("1.0", "end")
        self.draft_preview.configure(state="disabled")
        self.draft_status.set(message)

    def _preview_draft(self, _event=None) -> None:
        from .lab_draft import load_draft, preview_rows

        self._clear_preview("Select a draft to preview its inputs.")
        selection = self.draft_list.curselection()
        if not selection:
            return
        path = self._draft_paths[selection[0]]
        try:
            fields, source = load_draft(path, self._draft_fields())
            rows = preview_rows(fields)
        except (OSError, ValueError) as error:
            self.draft_status.set(f"Cannot preview. {error}")
            return
        self.draft_preview.configure(state="normal")
        self.draft_preview.insert("1.0", "\n".join(f"{k}\t{v}" for k, v in rows))
        self.draft_preview.yview_moveto(0)
        self.draft_preview.configure(state="disabled")
        origin = f" · Copied from {source[:12]}…" if source else ""
        self.draft_status.set(f"{len(rows)} fields · Inputs only, may be unfinished{origin}")
        self._previewed = (path, fields, source)
        self.resume_button.configure(state="normal")

    def _resume_draft(self) -> None:
        from .lab_draft import load_draft

        if (self._closed or self._close_requested or self._root_review or self._draft_prompting
                or self._comparison is not None or self._previewed is None or self.open_draft is None):
            return
        selection = self.draft_list.curselection()
        path, fields, source = self._previewed
        try:
            # A list event may still be queued, or another process may have
            # changed the file since selection. Never open unseen inputs.
            if (not selection or self._draft_paths[selection[0]] != path
                    or load_draft(path, self._draft_fields()) != (fields, source)):
                raise ValueError("The selection changed. Select a draft again.")
        except (OSError, ValueError) as error:
            self._clear_preview(f"Cannot resume. {error}")
            return
        try:
            if self.open_draft((source, fields)) and self.draft_dialog is not None:
                self.draft_dialog.destroy()
        except (OSError, ValueError, tk.TclError) as error:
            self._clear_preview(f"Cannot open draft. {error}")

    def _open_drafts(self) -> None:
        if (self._closed or self._close_requested or self._root_review or self._draft_prompting
                or self._comparison is not None or self.open_draft is None):
            return
        if self.draft_dialog is not None and self.draft_dialog.winfo_exists():
            self.draft_dialog.lift()
            return
        dialog = self.draft_dialog = tk.Toplevel(self.window)
        dialog.title("Four-wheel drafts")
        dialog.minsize(520, 390)
        container = tk.Frame(dialog, padx=12, pady=12)
        container.pack(fill="both", expand=True)
        tk.Label(container, text="Saved drafts · newest first (UTC)", font=FONT_BOLD).pack(anchor="w")
        listing = tk.Frame(container)
        listing.pack(fill="x", pady=(5, 10))
        scrollbar = tk.Scrollbar(listing)
        scrollbar.pack(side="right", fill="y")
        self.draft_list = tk.Listbox(
            listing, width=58, height=4, exportselection=False, font=("Consolas", -14),
            yscrollcommand=scrollbar.set,
        )
        self.draft_list.pack(side="left", fill="both", expand=True)
        scrollbar.configure(command=self.draft_list.yview)
        self.draft_list.bind("<<ListboxSelect>>", self._preview_draft)
        actions = tk.Frame(container)
        actions.pack(side="bottom", fill="x", pady=(10, 0))
        self.resume_button = tk.Button(
            actions, text="Resume in new lab", font=FONT, command=self._resume_draft,
            state="disabled",
        )
        self.resume_button.pack(side="left")
        self.cancel_draft_button = tk.Button(actions, text="Cancel", font=FONT, command=dialog.destroy)
        self.cancel_draft_button.pack(side="right")
        dialog.bind("<Escape>", lambda _event: dialog.destroy())
        self.draft_status = tk.StringVar(master=dialog)
        status = tk.Label(container, textvariable=self.draft_status, font=FONT,
                          anchor="w", justify="left", wraplength=480)
        status.pack(fill="x", pady=(0, 5))
        status.bind("<Configure>", self._wrap_label)
        pane = tk.Frame(container)
        pane.pack(fill="both", expand=True)
        scroll = tk.Scrollbar(pane)
        scroll.pack(side="right", fill="y")
        self.draft_preview = tk.Text(
            pane, width=70, height=15, state="disabled", wrap="char",
            font=("Consolas", -14), tabs=(276,), padx=8, pady=6, spacing1=2,
            yscrollcommand=scroll.set,
        )
        self.draft_preview.pack(fill="both", expand=True)
        scroll.configure(command=self.draft_preview.yview)
        self._refresh_drafts()

    def restore_draft(self, source: str | None, fields: dict[str, str | bool]) -> None:
        for key, variable in self._draft_variables().items():
            variable.set(fields[key])
        if self._draft_fields() != fields:
            raise ValueError("Could not restore the exact draft inputs.")
        self.source_run_id = source
        self._draft_baseline = fields.copy()
        self.window.title("LapSim · Four-wheel lab · Resumed draft")
        self.status.set("Draft restored · inputs only. Compare to validate and save a result.")
        self.window.lift()

    def close(self):
        if self._closed or self._draft_prompting or self._root_review:
            return
        if self._comparison is not None:
            if not self._close_requested:
                self._close_requested = True
                if isinstance(self._comparison, _HistoryJob):
                    self.status.set("Waiting for the saved comparison replay to finish before closing…")
                else:
                    self.status.set("Waiting for the comparison and save to finish before closing…")
            return
        # The desktop approved a specific snapshot. A failed teardown can
        # leave a live window. Further changes need another desktop decision.
        if self._desktop_disposing and self._approved_draft is not None:
            if self._draft_fields() != self._approved_draft:
                self.status.set("Edits changed. Close LapSim again to review them.")
                return
        else:
            if not self._resolve_edits():
                self._close_requested = False
                self._approved_draft = None
                return
        if self._comparison is not None or self._closed:
            return
        self._close_requested = True
        try:
            self._cancel_canvas_callbacks()
            self.window.destroy()
        finally:
            if not self._desktop_disposing and not self._closed:
                self._close_requested = False
                self._approved_draft = None

    def _build_inputs(self, parent: tk.Widget) -> None:
        maneuver = tk.LabelFrame(
            parent, text="Maneuver", font=FONT_BOLD, padx=7, pady=6,
            bd=1, relief="solid",
        )
        maneuver.pack(fill="x", pady=(0, 8))
        labels = (
            ("Starting speed", "initial_speed_mps", "m/s"),
            ("Front steer", "steering_angle_deg", "deg"),
            ("Duration", "duration_s", "s"),
            ("Output step", "output_step_s", "s"),
        )
        for row, (label, key, unit) in enumerate(labels):
            tk.Label(maneuver, text=label, anchor="w").grid(row=row, column=0, sticky="w")
            tk.Entry(
                maneuver, textvariable=self.maneuver_vars[key], width=10,
                justify="right", relief="solid", bd=1,
            ).grid(row=row, column=1, sticky="ew", padx=5, pady=2)
            tk.Label(maneuver, text=unit, width=5, anchor="w").grid(
                row=row, column=2, sticky="w"
            )
        maneuver.grid_columnconfigure(1, weight=1)

        torques = tk.LabelFrame(
            parent, text="Wheel torque requests (Nm)", font=FONT_BOLD,
            padx=7, pady=6, bd=1, relief="solid",
        )
        torques.pack(fill="x", pady=(0, 8))
        for column, label in enumerate(("Wheel", "A", "B")):
            tk.Label(torques, text=label, font=FONT_BOLD).grid(
                row=0, column=column, sticky="ew", padx=3
            )
        for row, wheel in enumerate(WHEEL_ABBREVIATIONS, start=1):
            tk.Label(torques, text=wheel).grid(row=row, column=0, sticky="w", padx=3)
            for column, scenario in enumerate(("A", "B"), start=1):
                tk.Entry(
                    torques, textvariable=self.torque_vars[scenario][row - 1],
                    width=9, justify="right", relief="solid", bd=1,
                ).grid(row=row, column=column, sticky="ew", padx=3, pady=2)
        tk.Checkbutton(
            torques, text="Require equal total torque", variable=self.equal_total,
        ).grid(row=5, column=0, columnspan=3, sticky="w", pady=(4, 0))
        torques.grid_columnconfigure(1, weight=1)
        torques.grid_columnconfigure(2, weight=1)

        environment = tk.LabelFrame(
            parent, text="Wind and road · synthetic", font=FONT_BOLD,
            padx=7, pady=6, bd=1, relief="solid",
        )
        environment.pack(fill="x", pady=(0, 8))
        condition_labels = (
            ("Wind world X", "wind_world_x_mps", "m/s"),
            ("Wind world Y", "wind_world_y_mps", "m/s"),
            ("Air density", "air_density_kgpm3", "kg/m³"),
            ("Drag area CdA", "drag_area_m2", "m²"),
            ("Base grip scale", "base_friction_multiplier", "×"),
        )
        for row, (label, key, unit) in enumerate(condition_labels):
            tk.Label(environment, text=label, anchor="w").grid(row=row, column=0, sticky="w")
            tk.Entry(
                environment, textvariable=self.environment_vars[key], width=9,
                justify="right", relief="solid", bd=1,
            ).grid(row=row, column=1, sticky="ew", padx=5, pady=2)
            tk.Label(environment, text=unit, width=7, anchor="w").grid(
                row=row, column=2, sticky="w",
            )
        tk.Checkbutton(
            environment, text="Enable low-grip rectangle", variable=self.patch_enabled,
        ).grid(row=5, column=0, columnspan=3, sticky="w", pady=(4, 0))
        patch_labels = (
            ("Patch X min", "x_min_m", "m"),
            ("Patch X max", "x_max_m", "m"),
            ("Patch Y min", "y_min_m", "m"),
            ("Patch Y max", "y_max_m", "m"),
            ("Patch grip scale", "patch_friction_multiplier", "×"),
        )
        for row, (label, key, unit) in enumerate(patch_labels, start=6):
            tk.Label(environment, text=label, anchor="w").grid(row=row, column=0, sticky="w")
            tk.Entry(
                environment, textvariable=self.environment_vars[key], width=9,
                justify="right", relief="solid", bd=1,
            ).grid(row=row, column=1, sticky="ew", padx=5, pady=2)
            tk.Label(environment, text=unit, width=7, anchor="w").grid(
                row=row, column=2, sticky="w",
            )
        environment.grid_columnconfigure(1, weight=1)

        config = tk.LabelFrame(
            parent, text="Synthetic vehicle and tire", font=FONT_BOLD,
            padx=7, pady=6, bd=1, relief="solid",
        )
        config.pack(fill="x", pady=(0, 8))
        config_labels = (
            ("Mass", "mass_kg", "kg"),
            ("Yaw inertia", "yaw_inertia_kgm2", "kg·m²"),
            ("CG to front axle", "cg_to_front_axle_m", "m"),
            ("CG to rear axle", "cg_to_rear_axle_m", "m"),
            ("Front track", "front_track_m", "m"),
            ("Rear track", "rear_track_m", "m"),
            ("Wheel radius", "wheel_radius_m", "m"),
            ("Wheel inertia", "wheel_inertia_kgm2", "kg·m²"),
            ("Tire μ", "tire_mu", "—"),
            ("Longitudinal stiffness", "longitudinal_stiffness_n_per_slip", "N/slip"),
            ("Cornering stiffness", "cornering_stiffness_n_per_rad", "N/rad"),
        )
        for row, (label, key, unit) in enumerate(config_labels):
            tk.Label(config, text=label, anchor="w").grid(row=row, column=0, sticky="w")
            tk.Entry(
                config, textvariable=self.config_vars[key], width=9,
                justify="right", relief="solid", bd=1,
            ).grid(row=row, column=1, sticky="ew", padx=5, pady=2)
            tk.Label(config, text=unit, anchor="w").grid(
                row=row, column=2, sticky="w"
            )
        config.grid_columnconfigure(1, weight=1)
        tk.Label(
            parent,
            text="Independent wheel spin and planar yaw. Constant static normal loads; "
                 "no motor, inverter, pack, suspension, load transfer, or measured "
                 "tire calibration. Synthetic results are for model checks only.",
            justify="left", anchor="w", wraplength=305, font=("Segoe UI", 9),
        ).pack(fill="x")

    def _read_settings(self) -> ManeuverSettings:
        try:
            config_values = {
                key: float(variable.get())
                for key, variable in self.config_vars.items()
            }
            maneuver_values = {
                key: float(variable.get())
                for key, variable in self.maneuver_vars.items()
            }
            torque_a = tuple(float(item.get()) for item in self.torque_vars["A"])
            torque_b = tuple(float(item.get()) for item in self.torque_vars["B"])
            environment_keys = (
                "wind_world_x_mps", "wind_world_y_mps", "air_density_kgpm3",
                "drag_area_m2", "base_friction_multiplier",
            )
            if self.patch_enabled.get():
                environment_keys += (
                    "x_min_m", "x_max_m", "y_min_m", "y_max_m",
                    "patch_friction_multiplier",
                )
            environment_values = {
                key: float(self.environment_vars[key].get())
                for key in environment_keys
            }
        except ValueError as error:
            raise ValueError("Enter a number in every maneuver, torque, car, wind, and road field") from error
        road_patches = ()
        if self.patch_enabled.get():
            road_patches = (RectangularGripPatch(
                x_min_m=environment_values["x_min_m"],
                x_max_m=environment_values["x_max_m"],
                y_min_m=environment_values["y_min_m"],
                y_max_m=environment_values["y_max_m"],
                friction_multiplier=environment_values["patch_friction_multiplier"],
                material_id="assumed_low_grip",
            ),)
        environment = PlanarEnvironment(
            wind_world_x_mps=environment_values["wind_world_x_mps"],
            wind_world_y_mps=environment_values["wind_world_y_mps"],
            air_density_kgpm3=environment_values["air_density_kgpm3"],
            drag_area_m2=environment_values["drag_area_m2"],
            road=PlanarRoad(
                base_friction_multiplier=environment_values["base_friction_multiplier"],
                patches=road_patches,
            ),
        )
        return ManeuverSettings(
            config=PlanarVehicleConfig(**config_values),
            initial_speed_mps=maneuver_values["initial_speed_mps"],
            steering_angle_rad=radians(maneuver_values["steering_angle_deg"]),
            duration_s=maneuver_values["duration_s"],
            output_step_s=maneuver_values["output_step_s"],
            torque_a_nm=torque_a,
            torque_b_nm=torque_b,
            equal_total_required=self.equal_total.get(),
            environment=environment,
        )

    def populate_draft(self, run_id: str, settings: ManeuverSettings) -> None:
        """Initialize the newly registered sibling before returning it to Tk."""
        from .lab_draft import steering_degrees

        env = settings.environment
        for key, variable in self.config_vars.items():
            variable.set(repr(getattr(settings.config, key)))
        for key, variable in self.maneuver_vars.items():
            value = (steering_degrees(settings.steering_angle_rad)
                     if key == "steering_angle_deg" else getattr(settings, key))
            variable.set(repr(value))
        for name, torques in (("A", settings.torque_a_nm), ("B", settings.torque_b_nm)):
            for variable, value in zip(self.torque_vars[name], torques, strict=True):
                variable.set(repr(value))
        self.equal_total.set(settings.equal_total_required)
        for key in ("wind_world_x_mps", "wind_world_y_mps", "air_density_kgpm3", "drag_area_m2"):
            self.environment_vars[key].set(repr(getattr(env, key)))
        self.environment_vars["base_friction_multiplier"].set(repr(env.road.base_friction_multiplier))
        self.patch_enabled.set(bool(env.road.patches))
        if env.road.patches:
            patch, = env.road.patches
            for key in ("x_min_m", "x_max_m", "y_min_m", "y_max_m"):
                self.environment_vars[key].set(repr(getattr(patch, key)))
            self.environment_vars["patch_friction_multiplier"].set(repr(patch.friction_multiplier))
        if self._read_settings() != settings:
            raise ValueError("This setup cannot be copied exactly.")
        self.source_run_id = run_id
        self._draft_baseline = self._draft_fields()
        self.window.title(f"LapSim · Four-wheel lab · Copy of {run_id[:12]}")
        self.status.set(
            f"Unsaved copy of {run_id[:12]} · Edit inputs or compare as is. "
            "Compare saves a new result."
        )
        self.window.lift()

    def _new_from_history(self, draft: tuple[str, ManeuverSettings]) -> bool:
        if self._closed or self._close_requested or self._draft_prompting or self._comparison is not None:
            return False
        return self.open_draft is not None and self.open_draft(draft)

    def _open_history(self) -> None:
        if self._closed or self._close_requested or self._draft_prompting or self._comparison is not None:
            return
        if self._history is None or not self._history.window.winfo_exists():
            from .lab_history import LabHistory

            self._history = LabHistory(
                self.window, self._verify_history,
                self._new_from_history if self.open_draft is not None else None,
            )
        if not self._history.choosing:
            self._history.present()

    def _verify_history(self, run_id: str) -> None:
        view = self._history
        if (
            self._closed or self._close_requested or self._draft_prompting
            or view is None or view.choosing
            or not view.window.winfo_exists()
        ):
            return
        if self._comparison is not None:
            if not isinstance(self._comparison, _HistoryJob):
                view.finish(None, "Wait for the current comparison to finish.")
            return
        self._launch_job(_HistoryJob(run_id))

    def _start_run(self) -> None:
        if self._closed or self._comparison is not None or self._close_requested or self._draft_prompting:
            return
        try:
            settings = self._read_settings()
        except ValueError as error:
            messagebox.showerror("Check dynamics inputs", str(error), parent=self.window)
            return
        job = _ComparisonJob(settings, self.status.get(), self.source_run_id)
        if self._draft_baseline is not None:
            job.fields = self._draft_fields()
        self._launch_job(job)

    def _cancel_comparison(self) -> None:
        job = self._comparison
        if self._closed or self._close_requested or not isinstance(job, _ComparisonJob):
            return
        self.cancel_button.configure(state="disabled")
        if job.request_cancel():
            self.status.set("Cancelling comparison…")
        elif job.committing:
            self.status.set("Saving comparison…")

    def _show_comparison_progress(self, job: _ComparisonJob) -> None:
        if job.cancel_requested:
            return
        if job.committing:
            self.cancel_button.configure(state="disabled")
            self.status.set("Saving comparison…")
            return
        progress = job.progress
        if progress is None:
            return
        phase, completed, total = progress
        if phase == "check B" and completed == total:
            self.status.set("Preparing comparison record…")
        else:
            action = "Checking" if phase.startswith("check ") else "Comparing"
            side = phase.removeprefix("check ")
            self.status.set(f"{action} {side} · {completed}/{total} steps")

    def _launch_job(self, job: _ComparisonJob | _HistoryJob) -> None:
        # Root and lab shutdown both wait on this owner until Thread.run exits.
        self._comparison = job
        self.run_button.configure(state="disabled")
        if self.history_button is not None:
            self.history_button.configure(state="disabled")
        if self.save_draft_button is not None:
            self.save_draft_button.configure(state="disabled")
            self.drafts_button.configure(state="disabled")
        if isinstance(job, _HistoryJob):
            if self._history is not None:
                self._history.busy(True, job.request_cancel)
        else:
            self.run_button.grid_remove()
            self.cancel_button.configure(state="normal")
            self.cancel_button.grid()
            self.status.set("Starting comparison…")
        try:
            job.worker = threading.Thread(target=job.run, daemon=True)
            job.worker.start()
        except Exception as error:
            # start() may raise after the target has claimed or even saved.
            if job.claim():
                job.start_error = error
        finally:
            job.starting = False

    def _calculate(self, settings: ManeuverSettings) -> None:
        # Existing direct-call API. Managed jobs never consume this queue.
        if getattr(self, "_comparison", None) is not None:
            raise RuntimeError("Comparison already in progress")
        self.result_queue.put(self._compare_and_save(settings, self.source_run_id))

    @staticmethod
    def _compare_and_save(
        settings: ManeuverSettings, source_run_id: str | None = None, *,
        job: _ComparisonJob | None = None,
    ):
        try:
            progress = job._checkpoint if job is not None else None
            runs = run_maneuver_pair(settings, progress=progress)
            record = capture_dynamics_comparison(
                config=settings.config,
                environment=settings.environment,
                initial_state=runs[0].states[0],
                controls_a=(settings.controls("A"),) * settings.step_count,
                controls_b=(settings.controls("B"),) * settings.step_count,
                output_step_s=settings.output_step_s,
                run_a=runs[0],
                run_b=runs[1],
                equal_total_required=settings.equal_total_required,
                source_run_id=source_run_id,
                progress=progress,
            )
            path = default_dynamics_run_directory() / f"{record.run_id}.json"
            try:
                record.save(
                    path, exclusive=source_run_id is not None,
                    before_commit=job._begin_commit if job is not None else None,
                    after_commit=job._published if job is not None else None,
                )
            except Exception as error:
                if job is None or not job.published:
                    raise
                # A cleanup failure after publication cannot unsave the file.
                job.save_warning = f"Temporary file cleanup failed: {error}"
            return settings, runs, record.run_id, None
        except Exception as error:
            return None, None, None, error

    def _resume_controls(self) -> None:
        self.cancel_button.grid_remove()
        self.run_button.grid()
        self.run_button.configure(state="normal")
        if self.history_button is not None:
            self.history_button.configure(state="normal")
        if self.save_draft_button is not None:
            self.save_draft_button.configure(state="normal")
            self.drafts_button.configure(state="normal")

    def _poll_result(self) -> None:
        if self._closed or self._poll_id is None:
            return
        self._poll_id = None
        try:
            job = self._comparison
            if job is None or job.starting:
                return
            if job.worker is not None and job.worker.is_alive():
                if isinstance(job, _ComparisonJob) and not self._close_requested:
                    self._show_comparison_progress(job)
                elif isinstance(job, _HistoryJob) and not self._close_requested:
                    view = self._history
                    progress = job.progress
                    if view is not None and progress is not None and not job.cancel_requested:
                        view.show_progress(*progress)
                return
            if isinstance(job, _ComparisonJob) and job.start_error is None and (
                job.result is None
                or (job.result[3] is None and job.result[0] is not job.settings)
            ):
                self.status.set("Worker exited without a matching result · save outcome unknown")
                return
            if isinstance(job, _ComparisonJob):
                self.cancel_button.configure(state="disabled")
            # Keep the owner through any nested Tk loop in a result dialog.
            try:
                if isinstance(job, _HistoryJob):
                    self._present_history(job)
                else:
                    self._present_comparison(job)
            finally:
                self._comparison = None
                if not self._closed:
                    try:
                        if self._close_requested and not self._root_review:
                            self.close()
                    finally:
                        if not self._closed and not self._close_requested:
                            self._resume_controls()
        finally:
            if not self._closed:
                self._poll_id = self.window.after(100, self._poll_result)

    def _present_history(self, job: _HistoryJob) -> None:
        view = self._history
        if view is None or not view.window.winfo_exists():
            return
        view.busy(False)
        if job.cancelled:
            view.cancelled()
        elif job.start_error is not None:
            view.finish(None, "Could not start verification. Try again.")
        elif job.error is not None:
            message = str(job.error) if isinstance(job.error, ValueError) else "Could not replay this file."
            view.finish(None, message)
        elif job.result is None or job.result[1].get("run_id") != job.run_id:
            view.finish(None, "The worker returned no matching run.")
        else:
            view.finish(job.result, None)

    def _present_comparison(self, job: _ComparisonJob) -> None:
        if job.cancelled:
            text = "Comparison cancelled · nothing saved"
            if self.runs is not None and not job.previous_status.startswith(text):
                text += " · Previous: " + job.previous_status
            elif self.runs is not None:
                text = job.previous_status
            self.status.set(text)
            return
        if job.start_error is not None:
            detail = f"Could not start comparison. Try again. {job.start_error}"
            self.status.set(job.previous_status if self.runs is not None else detail)
            messagebox.showerror("Comparison did not start", detail, parent=self.window)
            return
        result = job.result
        if result is None:
            self.status.set("Worker exited without a matching result · save outcome unknown")
            return
        settings, runs, record_id, error = result
        if error is not None:
            self.status.set(
                job.previous_status if self.runs is not None else f"Calculation failed: {error}"
            )
            messagebox.showerror("Dynamics calculation failed", str(error), parent=self.window)
        elif settings is None or runs is None or record_id is None:
            self.status.set("Incomplete comparison result · save outcome unknown")
        else:
            self._record_saved_inputs(job)
            previous = self.settings, self.runs, self.time_index.get(), self.time_scale.cget("to")
            previous_metrics = {key: value.get() for key, value in self.metric_values.items()}
            try:
                self.settings = settings
                self.runs = runs
                self.time_scale.configure(to=settings.step_count)
                self.time_index.set(0)
                self._draw_results(immediate=True)
            except Exception as failure:
                # A display failure cannot undo a save or justify another one.
                self.settings, self.runs, index, limit = previous
                detail = f"Saved {record_id[:12]}, but the new view failed: {failure}"
                if job.save_warning:
                    detail += "\n" + job.save_warning
                if not all(run.road_valid for run in runs):
                    detail += "\nINVALID ROAD DOMAIN · A/B ranking withheld"
                try:
                    self.time_scale.configure(to=limit)
                    self.time_index.set(index)
                    self.status.set(job.previous_status)
                    # A first failed comparison can leave the empty view with new metrics.
                    for key, text in previous_metrics.items():
                        self.metric_values[key].set(text)
                    self._draw_results(immediate=True)
                except Exception as redraw_error:
                    detail += f"\nCould not redraw the previous view: {redraw_error}"
                if not self._closed:
                    messagebox.showerror("Comparison saved", detail, parent=self.window)
                return
            yaw_a = degrees(runs[0].states[-1].yaw_rate_rad_s)
            yaw_b = degrees(runs[1].states[-1].yaw_rate_rad_s)
            residual = max(
                abs(item.energy_balance_residual_w)
                for run in runs for item in run.evaluations
            )
            if not all(run.road_valid for run in runs):
                invalid_count = sum(run.invalid_road_queries for run in runs)
                self.status.set(
                    f"INVALID ROAD DOMAIN · {invalid_count} wheel-force queries outside "
                    f"the supported area · A/B ranking withheld · saved {record_id[:12]}"
                )
                if self._close_requested:
                    messagebox.showwarning("Invalid road domain", self.status.get(), parent=self.window)
            else:
                self.status.set(
                    f"A final yaw rate {yaw_a:.2f}°/s · B {yaw_b:.2f}°/s · "
                    f"B − A {yaw_b - yaw_a:+.2f}°/s · "
                    f"max equation residual {residual:.2e} W · saved {record_id[:12]}"
                )

            if job.save_warning and not self._closed:
                messagebox.showwarning("Comparison saved", job.save_warning, parent=self.window)

    def _theme_colors(self) -> tuple[str, str]:
        return ("#000000", "#ffffff") if self.is_dark.get() else ("#ffffff", "#000000")

    def _walk_widgets(self, parent: tk.Widget | tk.Toplevel):
        for child in parent.winfo_children():
            yield child
            yield from self._walk_widgets(child)

    def _apply_theme(self) -> None:
        background, foreground = self._theme_colors()
        self.window.configure(background=background)
        for widget in self._walk_widgets(self.window):
            kind = widget.winfo_class()
            if kind == "Scrollbar":
                options = {
                    "background": background,
                    "activebackground": foreground,
                    "troughcolor": background,
                }
            elif kind in {"Frame", "Canvas"}:
                options = {"background": background}
            else:
                options = {"background": background, "foreground": foreground}
            if kind == "Entry":
                options.update(
                    insertbackground=foreground,
                    selectbackground=foreground,
                    selectforeground=background,
                    disabledbackground=background,
                    disabledforeground=foreground,
                )
            if kind in {"Button", "Checkbutton", "Menubutton", "Menu"}:
                options.update(activebackground=foreground, activeforeground=background)
            if kind == "Scale":
                options.update(activebackground=foreground, troughcolor=background)
            if kind == "Checkbutton":
                options["selectcolor"] = background
            try:
                widget.configure(**options)
            except tk.TclError:
                pass
        self._draw_results()

    def _draw_results(self, *, immediate: bool = False) -> None:
        if self.figure is None or self.canvas is None:
            if immediate:
                raise RuntimeError("Comparison canvas is unavailable")
            return
        if immediate:
            # This draw supersedes an older TkAgg refresh. Keep the image and event loop.
            pending = getattr(self.canvas, "_idle_draw_id", None)
            if pending is not None:
                self.canvas.get_tk_widget().after_cancel(pending)
                self.canvas._idle_draw_id = None
        background, foreground = self._theme_colors()
        self.figure.set_facecolor(background)
        # TkAgg can raise the figure DPI on a scaled display. Keep the lab's
        # annotations within the same pixel budget as its compact Tk controls.
        point = min(1.0, 100.0 / self.figure.dpi)
        for axis in (self.ax_path, self.ax_yaw, self.ax_slip, self.ax_car):
            axis.clear()
            axis.set_facecolor(background)
            axis.tick_params(axis="both", colors=foreground, labelsize=8 * point)
            for spine in axis.spines.values():
                spine.set_color(foreground)
        if self.runs is None or self.settings is None:
            self.ax_path.text(
                0.5, 0.5, "Run A/B to see the paths", color=foreground,
                ha="center", va="center", transform=self.ax_path.transAxes, fontsize=10 * point,
            )
        else:
            selected = 0 if self.inspected_scenario.get() == "A" else 1
            sample_index = min(self.time_index.get(), self.settings.step_count)
            for patch in self.settings.environment.road.patches:
                self.ax_path.plot(
                    [patch.x_min_m, patch.x_max_m, patch.x_max_m, patch.x_min_m, patch.x_min_m],
                    [patch.y_min_m, patch.y_min_m, patch.y_max_m, patch.y_max_m, patch.y_min_m],
                    color=foreground, linestyle=":", linewidth=1.0,
                )
            for name, run, line_style in zip(
                ("A", "B"), self.runs, ("-", "--"), strict=True
            ):
                self.ax_path.plot(
                    [item.x_m for item in run.states],
                    [item.y_m for item in run.states],
                    color=foreground, linestyle=line_style, linewidth=1.3,
                    label=name,
                )
                self.ax_yaw.plot(
                    run.times_s,
                    [degrees(item.yaw_rate_rad_s) for item in run.states],
                    color=foreground, linestyle=line_style, linewidth=1.2,
                    label=name,
                )
            run = self.runs[selected]
            state = run.states[sample_index]
            time_s = run.times_s[sample_index]
            self.ax_path.plot(
                [state.x_m], [state.y_m], marker="o", markersize=6,
                markerfacecolor=background, markeredgecolor=foreground,
            )
            self.ax_yaw.axvline(time_s, color=foreground, linewidth=0.8, linestyle=":")
            evaluation = evaluate_planar_dynamics(
                self.settings.config,
                state,
                self.settings.controls(self.inspected_scenario.get()),
                environment=self.settings.environment,
            )
            for key, value in {
                "time": f"{time_s:.3f}",
                "forward": f"{state.u_mps:.3f}",
                "lateral": f"{state.v_mps:.3f}",
                "heading": f"{degrees(state.heading_rad):.2f}",
                "yaw": f"{degrees(state.yaw_rate_rad_s):.2f}",
                "moment": f"{evaluation.total_yaw_moment_nm:.1f}",
                "utilization": f"{100 * max(wheel.force_utilization for wheel in evaluation.wheels):.1f}",
                "residual": f"{evaluation.energy_balance_residual_w:.2e}",
                "airspeed": f"{evaluation.apparent_air_speed_mps:.3f}",
                "aero_x": f"{evaluation.aero_body_force_x_n:.1f}",
                "aero_y": f"{evaluation.aero_body_force_y_n:.1f}",
                "road": (
                    "ASSUMED" if self.settings.environment.road.valid_domain is None
                    else ("YES" if run.road_valid else "NO")
                ),
            }.items():
                self.metric_values[key].set(value)
            final_evaluation = evaluate_planar_dynamics(
                self.settings.config,
                run.states[-1],
                self.settings.controls(self.inspected_scenario.get()),
                environment=self.settings.environment,
            )
            for wheel, name, line_style in zip(
                range(4), WHEEL_ABBREVIATIONS, ("-", "--", ":", "-."), strict=True
            ):
                self.ax_slip.plot(
                    run.times_s,
                    [100.0 * item.wheels[wheel].slip_ratio for item in run.evaluations]
                    + [100.0 * final_evaluation.wheels[wheel].slip_ratio],
                    color=foreground, linestyle=line_style, linewidth=1.1,
                    label=name,
                )
            self.ax_slip.axvline(time_s, color=foreground, linewidth=0.8, linestyle=(0, (1, 3)))
            self._draw_car(evaluation, time_s, background, foreground, point)
            self.ax_path.legend(frameon=False, labelcolor=foreground, fontsize=8 * point)
            self.ax_yaw.legend(frameon=False, labelcolor=foreground, fontsize=8 * point)
            self.ax_slip.legend(
                frameon=False, labelcolor=foreground, fontsize=8 * point, ncol=4,
                handlelength=1.6, handletextpad=0.4, columnspacing=0.75, borderpad=0.25,
            )
        self.ax_path.set_title("Top-down path", color=foreground, loc="left", fontsize=10 * point)
        self.ax_path.set_xlabel("X (m)", color=foreground, fontsize=9 * point)
        self.ax_path.set_ylabel("Y (m)", color=foreground, fontsize=9 * point)
        self.ax_path.set_aspect("equal", adjustable="datalim")
        self.ax_yaw.set_title("Yaw response", color=foreground, loc="left", fontsize=10 * point)
        self.ax_yaw.set_xlabel("Time (s)", color=foreground, fontsize=9 * point)
        self.ax_yaw.set_ylabel("Yaw rate (deg/s)", color=foreground, fontsize=9 * point)
        self.ax_slip.set_title(
            f"Wheel slip · car {self.inspected_scenario.get()}",
            color=foreground, loc="left", fontsize=10 * point,
        )
        self.ax_slip.set_xlabel("Time (s)", color=foreground, fontsize=9 * point)
        self.ax_slip.set_ylabel("Slip ratio (%)", color=foreground, fontsize=9 * point)
        if immediate:
            self.canvas.draw()
        else:
            self.canvas.draw_idle()

    def _draw_car(
        self, evaluation: Any, time_s: float, background: str, foreground: str, point: float = 1.0,
    ) -> None:
        config = self.settings.config
        self.ax_car.set_title(
            f"Car {self.inspected_scenario.get()} at {time_s:.2f} s · body frame",
            color=foreground, loc="left", fontsize=10 * point,
        )
        rear, front = -config.cg_to_rear_axle_m, config.cg_to_front_axle_m
        self.ax_car.annotate(
            "", xy=(front, 0.0), xytext=(rear, 0.0),
            arrowprops={"arrowstyle": "->", "color": foreground, "mutation_scale": 10 * point},
        )
        self.ax_car.text(
            0.5, 0.54, "front (+x)", transform=self.ax_car.transAxes,
            color=foreground, ha="center", va="bottom", fontsize=7 * point,
        )
        for name, (x_m, y_m), wheel in zip(
            WHEEL_ABBREVIATIONS, config.wheel_positions_m,
            evaluation.wheels, strict=True,
        ):
            self.ax_car.plot(
                [x_m], [y_m], marker="s", markersize=7 * point,
                markerfacecolor=background, markeredgecolor=foreground,
            )
            # Keep physical markers in metres. Use the outer corners for
            # screen-sized text so a short or narrow track cannot merge labels.
            self.ax_car.text(
                0.98 if x_m > 0 else 0.02, 0.98 if y_m > 0 else 0.02,
                f"{name}  κ={wheel.slip_ratio:+.2f}\n"
                f"Fx={wheel.local_force_x_n:+.0f} N\n"
                f"Fy={wheel.local_force_y_n:+.0f} N\n"
                f"Fz={wheel.normal_load_n:.0f} N\n"
                f"grip×{wheel.road_friction_multiplier:.2f}",
                transform=self.ax_car.transAxes, color=foreground,
                ha="right" if x_m > 0 else "left", va="top" if y_m > 0 else "bottom",
                fontsize=7 * point, linespacing=1.0,
            )
        radius = max(front - rear, config.front_track_m, config.rear_track_m)
        center = (front + rear) / 2.0
        self.ax_car.set_xlim(center - 2 * radius, center + 2 * radius)
        self.ax_car.set_ylim(-radius, radius)
        self.ax_car.set_aspect("equal", adjustable="box")
        self.ax_car.set_xlabel("Body x (m)", color=foreground, fontsize=9 * point)
        self.ax_car.set_ylabel("Body y (m)", color=foreground, fontsize=9 * point)


__all__ = ["DynamicsLab", "ManeuverSettings", "run_maneuver_pair"]
