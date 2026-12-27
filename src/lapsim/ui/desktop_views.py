"""Tk layout, plots and readouts for the LapSim desktop.

The desktop owns actions and worker lifetimes. Widgets call its bound methods.
Look up UI dependencies in the application at draw time so importing this
module does not also construct or import the desktop.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    import tkinter as tk

    from lapsim.events.endurance import LapProgressSnapshot

    from .app import LapSimDesktop
    from .driver_view import DriverFrame, DriverPlayback


def build_window(app: LapSimDesktop) -> None:
    from . import app as ui

    root = app.root
    # Window managers size the client, excluding frame, title bar and taskbar.
    width = max(ui.DESKTOP_MINIMUM[0], min(1380, root.winfo_screenwidth() - 40))
    height = max(ui.DESKTOP_MINIMUM[1], min(900, root.winfo_screenheight() - 102))
    root.minsize(*ui.DESKTOP_MINIMUM)
    position = "+12+8" if width < 1380 or height < 900 else ""
    root.geometry(f"{width}x{height}{position}")
    header = app.header = ui.tk.Frame(app.root, padx=10, pady=8)
    app._compact_options[header] = {"pady": 3}
    header.pack(fill="x")
    ui.tk.Label(header, text="LapSim", font=ui.FONT_TITLE).pack(side="left")
    ui.tk.Label(
        header,
        text="FORMULA SAE · ENDURANCE LAP",
        font=("Segoe UI", 9),
        padx=14,
    ).pack(side="left", anchor="s", pady=3)
    ui.tk.Checkbutton(
        header,
        text="Dark mode",
        variable=app.is_dark,
        command=app._apply_theme,
        font=ui.FONT,
        padx=8,
    ).pack(side="right")
    ui.tk.Button(
        header, text="Basic dynamics · bicycle", command=app._open_basic_dynamics,
        font=ui.FONT, padx=8, pady=4,
    ).pack(side="right", padx=(0, 9))
    ui.tk.Button(
        header, text="Four-wheel lab", command=app._open_dynamics_lab,
        relief="raised", bd=1, font=ui.FONT,
    ).pack(side="right", padx=(0, 9))
    ui.tk.Button(
        header, text="Simulator map", command=app._open_simulator_map,
        relief="raised", bd=1, font=ui.FONT,
    ).pack(side="right", padx=(0, 9))

    main = ui.tk.Frame(app.root, padx=10, pady=4)
    app._compact_options[main] = {"padx": 6, "pady": 2}
    main.pack(fill="both", expand=True)
    main.grid_columnconfigure(1, weight=1)
    main.grid_rowconfigure(0, weight=1)

    left = ui.tk.Frame(main, width=390)
    left.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
    left.grid_propagate(False)
    left.grid_rowconfigure(0, weight=1)
    left.grid_columnconfigure(0, weight=1)
    left_canvas = app.settings_canvas = ui.tk.Canvas(left, highlightthickness=0, bd=0)
    left_canvas.grid(row=0, column=0, sticky="nsew")
    left_scroll = ui.tk.Scrollbar(left, orient="vertical", command=left_canvas.yview)
    app.settings_scrollbar = left_scroll
    left_scroll.grid(row=0, column=1, sticky="ns")
    left_canvas.configure(yscrollcommand=left_scroll.set)
    calculation_panel = ui.tk.LabelFrame(
        left, text="Calculate", font=ui.FONT_BOLD, padx=8, pady=6,
        bd=1, relief="solid",
    )
    calculation_panel.grid(row=1, column=0, columnspan=2, sticky="ew")
    app.calculation_panel = calculation_panel
    input_panel = ui.tk.Frame(left_canvas)
    panel_window = left_canvas.create_window((0, 0), window=input_panel, anchor="nw")
    input_panel.bind(
        "<Configure>",
        lambda _event: left_canvas.configure(scrollregion=left_canvas.bbox("all")),
    )
    left_canvas.bind(
        "<Configure>",
        lambda event: left_canvas.itemconfigure(panel_window, width=event.width),
    )
    right = ui.tk.Frame(main)
    right.grid(row=0, column=1, sticky="nsew")
    right.grid_rowconfigure(1, weight=1)
    right.grid_columnconfigure(0, weight=1)

    app._build_profiles(input_panel)
    app._build_inputs(input_panel)
    app._build_run_controls(calculation_panel)
    app._build_outputs(input_panel)
    # Follow the actual label width, including Windows text/display scaling
    # and the narrower grid spans beside course-import controls.
    for panel in (input_panel, calculation_panel):
        for widget in app._walk_widgets(panel):
            if isinstance(widget, ui.tk.Label) and widget.winfo_pixels(widget.cget("wraplength")) > 0:
                widget.bind("<Configure>", app._wrap_label_to_width, add="+")
    for widget in (left_canvas, input_panel, *app._walk_widgets(input_panel)):
        widget.bind(
            "<MouseWheel>",
            lambda event: left_canvas.yview_scroll(
                -int(event.delta / 120), "units"
            ),
        )
        widget.bind("<Button-4>", lambda _event: left_canvas.yview_scroll(-1, "units"))
        widget.bind("<Button-5>", lambda _event: left_canvas.yview_scroll(1, "units"))
    app._build_workspace_tabs(right)

    app.footer_label = ui.tk.Label(
        app.root,
        text=app._course_footer_text(),
        anchor="w",
        padx=10,
        pady=5,
        font=("Segoe UI", 9),
    )
    # Allocate the header and footer first. Only the workspace can shrink
    # when the charts request more height than a compact screen provides.
    app.footer_label.pack(side="bottom", fill="x", before=main)
    app._compact_options[app.footer_label] = {"pady": 2}
    app._prepare_layout(width, height)


def build_profiles(app: LapSimDesktop, parent: tk.Widget) -> None:
    from . import app as ui

    box = ui.tk.LabelFrame(
        parent, text="Car profile", font=ui.FONT_BOLD, padx=8, pady=7,
        bd=1, relief="solid",
    )
    box.pack(fill="x", pady=(0, 8))
    app.profile_menu = ui.tk.OptionMenu(box, app.profile_var, "Loading profiles")
    app.profile_menu.configure(relief="raised", bd=1, anchor="w", font=ui.FONT)
    app.profile_menu.pack(fill="x")
    app.profile_menu.bind("<Configure>", app._fit_menu_text, add="+")
    buttons = ui.tk.Frame(box)
    buttons.pack(fill="x", pady=(5, 0))
    app.save_profile_button = ui.tk.Button(buttons, text="Save current", command=app._save_profile)
    app.delete_profile_button = ui.tk.Button(buttons, text="Delete saved", command=app._delete_profile)
    for index, action in enumerate((
        app.save_profile_button, app.delete_profile_button,
        ui.tk.Button(buttons, text="Model notes", command=app._open_model_notes),
        ui.tk.Button(buttons, text="Source data", command=app._open_source_browser),
    )):
        row, column = divmod(index, 2)
        buttons.grid_columnconfigure(column, weight=1, uniform="profile")
        action.grid(row=row, column=column, sticky="ew", padx=2, pady=1)
    app.reload_profile_button = ui.tk.Button(
        buttons, text="Review saved cars…", command=app._reload_profiles
    )
    app.reload_profile_button.grid(row=2, column=0, columnspan=2, sticky="ew", padx=2, pady=1)
    app.save_setup_button = ui.tk.Button(buttons, text="Save setup…", command=app._save_setup)
    app.restore_setup_button = ui.tk.Button(buttons, text="Restore setup…", command=app._restore_setup)
    app.save_setup_button.grid(row=3, column=0, sticky="ew", padx=2, pady=1)
    app.restore_setup_button.grid(row=3, column=1, sticky="ew", padx=2, pady=1)
    app.profile_description = ui.tk.Label(
        box, textvariable=app.input_help_var, anchor="w", justify="left",
        wraplength=355, font=("Segoe UI", 9),
    )
    app.profile_description.pack(fill="x", pady=(5, 0))
    app.profile_warning_label = ui.tk.Label(
        box, text="", anchor="w", justify="left", wraplength=355, font=ui.FONT_BOLD,
    )


def build_inputs(app: LapSimDesktop, parent: tk.Widget) -> None:
    from . import app as ui

    box = ui.tk.LabelFrame(
        parent,
        text="Vehicle inputs",
        font=ui.FONT_BOLD,
        padx=8,
        pady=8,
        bd=1,
        relief="solid",
    )
    box.pack(fill="x", pady=(0, 8))
    ui.tk.Label(box, textvariable=app.vehicle_label_var, anchor="w", font=ui.FONT_BOLD).grid(
        row=0, column=0, columnspan=3, sticky="ew", pady=(0, 3)
    )
    ui.tk.Label(
        box,
        text="Car values are editable for Prius profiles. Run settings apply to all cars.",
        anchor="w",
        justify="left",
        wraplength=350,
    ).grid(row=1, column=0, columnspan=3, sticky="ew", pady=(0, 7))

    rows = (*ui.CAR_FIELDS, ("Driver request", "torque_request_percent", "%"))
    app.input_entries.clear()
    for row, (label, key, unit) in enumerate(rows, start=2):
        ui.tk.Label(box, text=label, anchor="w").grid(
            row=row, column=0, sticky="w", padx=(0, 6), pady=2
        )
        entry = ui.tk.Entry(
            box,
            textvariable=app.inputs[key],
            width=13,
            justify="right",
            relief="solid",
            bd=1,
            font=ui.FONT,
        )
        entry.grid(row=row, column=1, sticky="ew", pady=2)
        app.input_entries.append(entry)
        app.entry_by_key[key] = entry
        if key in ui.CAR_INPUT_KEYS:
            app.car_entries[key] = entry
        ui.tk.Label(box, text=unit, width=5, anchor="w").grid(
            row=row, column=2, sticky="w", padx=(5, 0), pady=2
        )
    box.grid_columnconfigure(1, weight=1)

    path_box = ui.tk.LabelFrame(
        parent, text="Driving path", font=ui.FONT_BOLD,
        padx=8, pady=8, bd=1, relief="solid",
    )
    path_box.pack(fill="x", pady=(0, 8), before=box)
    course = ui.tk.Frame(path_box)
    course.grid(row=0, column=0, columnspan=3, sticky="ew", pady=(0, 5))
    course.grid_columnconfigure(1, weight=1)
    ui.tk.Label(course, text="Course", anchor="w").grid(row=0, column=0, sticky="w", padx=(0, 5))
    app.course_menu = ui.tk.OptionMenu(
        course, app.course_var, *(option.label for option in app.course_options),
        command=lambda label: app._select_course(str(label)),
    )
    app.course_menu.configure(relief="raised", bd=1, anchor="w", font=ui.FONT)
    app.course_menu.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(3, 0))
    app.import_course_button = ui.tk.Button(
        course, text="Import course…", command=app._choose_course_bundle,
        relief="raised", bd=1, font=ui.FONT,
    )
    app.import_course_button.grid(row=0, column=1, sticky="e", padx=(5, 0))
    ui.tk.Label(path_box, text="Mode", anchor="w").grid(row=1, column=0, sticky="w")
    app.driving_mode_menu = ui.tk.OptionMenu(
        path_box, app.driving_mode_var,
        "Centerline (default)", "AI racing line (experimental)",
        command=lambda _value: app._on_driving_mode_change(),
    )
    app.driving_mode_menu.configure(relief="raised", bd=1, anchor="w", font=ui.FONT)
    app.driving_mode_menu.grid(row=1, column=1, columnspan=2, sticky="ew", pady=(0, 5))
    ui.tk.Label(path_box, text="Assumed road grip", anchor="w").grid(
        row=2, column=0, sticky="w", pady=2,
    )
    road_grip_entry = ui.tk.Entry(
        path_box, textvariable=app.inputs["road_grip_percent"],
        width=11, justify="right", relief="solid", bd=1, font=ui.FONT,
    )
    road_grip_entry.grid(row=2, column=1, sticky="ew", pady=2)
    app.entry_by_key["road_grip_percent"] = road_grip_entry
    ui.tk.Label(path_box, text="%").grid(row=2, column=2, sticky="w", padx=(5, 0))
    for row, (label, variable) in enumerate((
        ("Assumed half-width", app.ai_half_width_var),
        ("Vehicle width", app.ai_vehicle_width_var),
        ("Safety margin", app.ai_margin_var),
    ), start=3):
        ui.tk.Label(path_box, text=label, anchor="w").grid(row=row, column=0, sticky="w", pady=2)
        entry = ui.tk.Entry(
            path_box, textvariable=variable, width=11, justify="right",
            relief="solid", bd=1, font=ui.FONT,
        )
        entry.grid(row=row, column=1, sticky="ew", pady=2)
        app.ai_entries.append(entry)
        ui.tk.Label(path_box, text="m").grid(row=row, column=2, sticky="w", padx=(5, 0))
    ui.tk.Label(path_box, text="AI trial surface", anchor="w").grid(
        row=6, column=0, sticky="w", pady=2,
    )
    app.ai_road_menu = ui.tk.OptionMenu(
        path_box, app.ai_road_condition_var,
        ui.AI_ROAD_UNIFORM, ui.AI_ROAD_PATCH,
        command=lambda _value: app._on_driving_mode_change(),
    )
    app.ai_road_menu.configure(relief="raised", bd=1, anchor="w", font=ui.FONT)
    app.ai_road_menu.grid(row=6, column=1, columnspan=2, sticky="ew", pady=2)
    for selector in (app.course_menu, app.driving_mode_menu, app.ai_road_menu):
        selector.bind("<Configure>", app._fit_menu_text, add="+")
    for row, (label, key, unit) in enumerate((
        ("Patch X minimum", "x_min_m", "m"),
        ("Patch X maximum", "x_max_m", "m"),
        ("Patch Y minimum", "y_min_m", "m"),
        ("Patch Y maximum", "y_max_m", "m"),
        ("Patch grip of base", "grip_percent_of_base", "%"),
    ), start=7):
        ui.tk.Label(path_box, text=label, anchor="w").grid(
            row=row, column=0, sticky="w", pady=2,
        )
        entry = ui.tk.Entry(
            path_box, textvariable=app.ai_patch_vars[key], width=11,
            justify="right", relief="solid", bd=1, font=ui.FONT,
        )
        entry.grid(row=row, column=1, sticky="ew", pady=2)
        app.ai_patch_entries.append(entry)
        ui.tk.Label(path_box, text=unit).grid(
            row=row, column=2, sticky="w", padx=(5, 0),
        )
    path_box.grid_columnconfigure(1, weight=1)
    ui.tk.Label(
        path_box,
        text=("AI mode uses a deterministic path optimizer and an assumed "
              "uniform corridor. No measured course widths are available. "
              "It uses Cell size (max) in Calculate for its path grid and "
              "up to four geometry paths, with two "
              "speed-seam passes per path. Its fourth path can follow "
              "the selected car's eligible lap times. A lower-grip "
              "rectangle can add one smooth detour and two more passes. "
              "The optional rectangular surface reduces whole-cell grip "
              "when a nominal wheel touches it; it is an assumed "
              "sensitivity, not measured tire or road data. "
              "Its rebuilt x/y course has different lap times from the "
              "default source-curvature course. Smaller cells can take "
              "longer. Synthetic straights/arcs retain their "
              "exact geometry at 0.5 m or finer cells."),
        justify="left", anchor="w", wraplength=350, font=("Segoe UI", 9),
    ).grid(row=12, column=0, columnspan=3, sticky="ew", pady=(6, 0))
    app._on_driving_mode_change()


def build_run_controls(app: LapSimDesktop, parent: tk.Widget) -> None:
    """Keep the run action and its progress visible while inputs scroll."""
    from . import app as ui

    settings = ui.tk.LabelFrame(
        parent, text="Calculation settings", font=ui.FONT_BOLD,
        padx=6, pady=4, bd=1, relief="solid",
    )
    settings.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 5))
    ui.tk.Label(settings, text="Cell size (max)").grid(
        row=0, column=0, sticky="w", padx=(0, 5),
    )
    cell_entry = ui.tk.Entry(
        settings, textvariable=app.inputs["solver_step_m"], width=10,
        justify="right", relief="solid", bd=1, font=ui.FONT,
    )
    cell_entry.grid(row=0, column=1, sticky="ew")
    app.entry_by_key["solver_step_m"] = cell_entry
    ui.tk.Label(settings, text="m").grid(row=0, column=2, sticky="w", padx=(5, 0))
    ui.tk.Label(settings, textvariable=app.cell_count_text, anchor="w").grid(
        row=1, column=0, columnspan=3, sticky="ew", pady=(3, 0),
    )
    settings.grid_columnconfigure(1, weight=1)
    app.inputs["solver_step_m"].trace_add(
        "write", lambda *_change: app._update_cell_count_hint(),
    )
    app._update_cell_count_hint()

    app.run_button = ui.tk.Button(
        parent,
        text="Run one lap",
        command=app._start_run,
        relief="raised",
        bd=1,
        padx=8,
        pady=5,
        font=ui.FONT_BOLD,
    )
    app.run_button.grid(row=1, column=0, sticky="ew", padx=(0, 4), pady=(0, 3))
    app.saved_runs_button = ui.tk.Button(
        parent,
        text="Saved run details",
        command=app._open_saved_run_details,
        state="disabled",
        relief="raised",
        bd=1,
        padx=8,
        pady=5,
        font=ui.FONT,
    )
    app.saved_runs_button.grid(row=1, column=1, sticky="ew", pady=(0, 3))
    app.step_lap_button = ui.tk.Button(
        parent, text="Step lap", command=app._step_lap, bd=1, font=ui.FONT,
    )
    app.step_lap_button.grid(row=2, column=0, sticky="ew", padx=(0, 4), pady=(0, 3))
    app.resume_lap_button = ui.tk.Button(
        parent, text="Resume lap", command=app._resume_lap, state="disabled", bd=1, font=ui.FONT,
    )
    app.resume_lap_button.grid(row=2, column=1, sticky="ew", pady=(0, 3))
    ui.tk.Label(parent, text="Calculation progress", anchor="w", font=ui.FONT_BOLD).grid(
        row=3, column=0, sticky="ew", pady=(2, 0),
    )
    app.stop_lap_button = ui.tk.Button(
        parent, text="Stop lap", command=app._stop_lap, state="disabled",
        relief="raised", bd=1, font=ui.FONT,
    )
    app.stop_lap_button.grid(row=3, column=1, sticky="ew", pady=(2, 0))
    ui.tk.Label(
        parent, textvariable=app.calculation_progress_text,
        anchor="w", justify="left", wraplength=350,
    ).grid(row=4, column=0, columnspan=2, sticky="ew", pady=(3, 2))
    app.calculation_progress_bar = ui.tk.Canvas(
        parent, height=15, bd=1, relief="solid", highlightthickness=0,
    )
    app.calculation_progress_bar.grid(
        row=5, column=0, columnspan=2, sticky="ew",
    )
    app.calculation_progress_bar.bind(
        "<Configure>", lambda _event: app._draw_calculation_progress(),
    )
    app.status_text = ui.tk.StringVar(value="Ready")
    app.status_label = ui.tk.Label(
        parent,
        textvariable=app.status_text,
        anchor="w",
        justify="left",
        wraplength=350,
    )
    app.status_label.grid(row=6, column=0, columnspan=2, sticky="ew", pady=(4, 0))
    app.verify_lap_button = ui.tk.Button(
        parent, text="Verify saved lap…", font=ui.FONT, command=app._verify_saved_lap,
    )
    app.verify_lap_button.grid(row=7, column=0, sticky="ew", padx=(0, 4), pady=(5, 0))
    app.verify_moved_lap_button = ui.tk.Button(
        parent, text="Verify moved lap…", font=ui.FONT, command=app._verify_moved_lap,
    )
    app.verify_moved_lap_button.grid(row=7, column=1, sticky="ew", pady=(5, 0))
    app.open_comparison_button = ui.tk.Button(
        parent, text="Open comparison…", font=ui.FONT, command=app._open_comparison,
    )
    app.open_comparison_button.grid(row=8, column=0, columnspan=2, sticky="ew", pady=(3, 0))
    parent.grid_columnconfigure(0, weight=1)
    parent.grid_columnconfigure(1, weight=1)


def choose_moved_lap(app: LapSimDesktop) -> tuple[Path, Path] | None:
    """Collect two explicit choices without reading either file on the Tk thread."""
    from . import app as ui

    dialog = app.moved_lap_dialog = ui.tk.Toplevel(app.root)
    selected = None
    browsing = False

    def browse(entry: tk.Entry, label: str) -> None:
        nonlocal browsing
        if browsing:
            return
        browsing = True
        try:
            name = ui.filedialog.askopenfilename(
                parent=dialog, title=f"Choose {label.lower()}",
                filetypes=(("JSON files", "*.json"), ("All files", "*")),
            )
            if name and dialog.winfo_exists():
                entry.delete(0, "end")
                entry.insert(0, name)
                entry.xview_moveto(1.0)
        finally:
            browsing = False

    def cancel() -> None:
        if not browsing:
            dialog.destroy()

    def verify() -> None:
        nonlocal selected
        if browsing:
            return
        receipt = Path(app.moved_receipt_entry.get())
        lap = Path(app.moved_lap_entry.get())
        if not receipt.is_absolute() or not lap.is_absolute() or receipt == lap:
            feedback.configure(text="Choose two different files or paste their full paths.")
            return
        selected = receipt, lap
        dialog.destroy()

    try:
        dialog.withdraw()
        dialog.title("Verify moved lap")
        dialog.transient(app.root)
        panel = ui.tk.Frame(dialog, padx=16, pady=14)
        panel.pack(fill="both", expand=True)
        panel.grid_columnconfigure(0, weight=1)
        ui.tk.Label(
            panel, text="Choose both files or paste their full paths. LapSim checks the "
            "selected lap against the original receipt without opening the path in it.",
            wraplength=440, justify="left", anchor="w",
        ).grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 6))

        def field(row: int, label: str) -> tk.Entry:
            ui.tk.Label(panel, text=label, font=ui.FONT_BOLD).grid(
                row=row, column=0, columnspan=2, sticky="w", pady=(6, 2),
            )
            entry = ui.tk.Entry(panel, width=38, font=ui.FONT)
            entry.grid(row=row + 1, column=0, sticky="ew")
            ui.tk.Button(panel, text="Browse…", command=lambda: browse(entry, label)).grid(
                row=row + 1, column=1, padx=(8, 0),
            )
            return entry

        app.moved_receipt_entry = field(1, "Original receipt")
        app.moved_lap_entry = field(3, "Saved lap")
        feedback = ui.tk.Label(panel, anchor="w", justify="left", wraplength=440)
        feedback.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(6, 2))
        actions = ui.tk.Frame(panel)
        actions.grid(row=6, column=0, columnspan=2, sticky="e")
        app.moved_verify_button = ui.tk.Button(actions, text="Verify", width=10, command=verify)
        app.moved_verify_button.pack(side="left", padx=(0, 8))
        app.moved_cancel_button = ui.tk.Button(actions, text="Cancel", width=10, command=cancel)
        app.moved_cancel_button.pack(side="left")
        dialog.bind("<Escape>", lambda _event: cancel())
        dialog.protocol("WM_DELETE_WINDOW", cancel)
        dialog.deiconify()
        dialog.wait_visibility()
        dialog.grab_set()
        app.moved_receipt_entry.focus_set()
        dialog.wait_window()
        return selected
    finally:
        app.moved_lap_dialog = None
        if dialog.winfo_exists():
            dialog.destroy()


def build_outputs(app: LapSimDesktop, parent: tk.Widget) -> None:
    from . import app as ui

    box = ui.tk.LabelFrame(
        parent,
        text="Lap outputs",
        font=ui.FONT_BOLD,
        padx=7,
        pady=7,
        bd=1,
        relief="solid",
    )
    box.pack(fill="x", pady=(0, 8))
    outputs = (
        ("Lap time", "lap_time", "s"),
        ("Peak speed", "peak_speed", "km/h"),
        ("Average speed", "average_speed", "km/h"),
        ("Distance", "distance", "m"),
        ("Net energy*", "energy", "kWh"),
        ("Peak lateral", "lateral_g", "g"),
        ("Lap entry speed", "entry_speed", "km/h"),
        ("Lap exit speed", "exit_speed", "km/h"),
    )
    for index, (label, key, unit) in enumerate(outputs):
        row, column = divmod(index, 2)
        card = ui.tk.Frame(box, bd=1, relief="solid", padx=5, pady=4)
        card.grid(row=row, column=column, sticky="ew", padx=2, pady=2)
        ui.tk.Label(card, text=f"{label} ({unit})", anchor="w", font=("Segoe UI", 9)).pack(
            fill="x"
        )
        value = ui.tk.Label(
            card,
            text="—",
            anchor="e",
            padx=5,
            pady=3,
            relief="solid",
            bd=1,
            font=("Consolas", 13, "bold"),
        )
        value.pack(fill="x", pady=(2, 0))
        app.output_values[key] = value
    box.grid_columnconfigure(0, weight=1, uniform="output")
    box.grid_columnconfigure(1, weight=1, uniform="output")
    ui.tk.Label(
        box,
        text=(
            "*Equivalent battery model; not measured Prius fuel or battery use. "
            "Default centerline is one initial-condition pass. AI comparison "
            "closes seam speed only; neither is full-state periodic."
        ),
        anchor="w",
        justify="left",
        wraplength=315,
        font=("Segoe UI", 9),
    ).grid(row=4, column=0, columnspan=2, sticky="ew", padx=2, pady=(5, 0))

    app.ai_output_box = ui.tk.LabelFrame(
        parent, text="Experimental path comparison", font=ui.FONT_BOLD,
        padx=7, pady=7, bd=1, relief="solid",
    )
    for index, (label, key, unit) in enumerate((
        ("Geometric centerline", "baseline", "s"),
        ("Best tested AI path", "candidate", "s"),
        ("Candidate − centerline", "difference", "s"),
        ("Displayed path length", "length", "m"),
    )):
        row, column = divmod(index, 2)
        card = ui.tk.Frame(app.ai_output_box, bd=1, relief="solid", padx=5, pady=4)
        card.grid(row=row, column=column, sticky="ew", padx=2, pady=2)
        ui.tk.Label(card, text=f"{label} ({unit})", anchor="w", font=("Segoe UI", 9)).pack(fill="x")
        value = ui.tk.Label(
            card, text="—", anchor="e", padx=5, pady=3,
            relief="solid", bd=1, font=("Consolas", 13, "bold"),
        )
        value.pack(fill="x", pady=(2, 0))
        app.ai_output_values[key] = value
    app.ai_output_box.grid_columnconfigure(0, weight=1, uniform="ai_output")
    app.ai_output_box.grid_columnconfigure(1, weight=1, uniform="ai_output")
    ui.tk.Label(
        app.ai_output_box, textvariable=app.ai_result_text,
        anchor="w", justify="left", wraplength=345,
        font=("Segoe UI", 9),
    ).grid(row=2, column=0, columnspan=2, sticky="ew", padx=2, pady=(5, 0))
    app.ai_compare_button = ui.tk.Button(
        app.ai_output_box, text="Compare path numbers",
        command=app._show_path_comparison, state="disabled",
        relief="raised", bd=1,
    )
    app.ai_compare_button.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(6, 0))
    app.ai_grid_check_button = ui.tk.Button(
        app.ai_output_box, text="Check finer grid (optional)",
        command=app._start_ai_grid_check, state="disabled",
        relief="raised", bd=1,
    )
    app.ai_grid_check_button.grid(
        row=4, column=0, columnspan=2, sticky="ew", pady=(5, 0),
    )
    ui.tk.Label(
        app.ai_output_box, textvariable=app.ai_grid_check_text,
        anchor="w", justify="left", wraplength=345,
        font=("Segoe UI", 9),
    ).grid(row=5, column=0, columnspan=2, sticky="ew", padx=2, pady=(4, 0))


def build_workspace_tabs(app: LapSimDesktop, parent: tk.Widget) -> None:
    from . import app as ui

    tab_bar = ui.tk.Frame(parent)
    tab_bar.grid(row=0, column=0, sticky="ew", pady=(0, 6))
    for index, name in enumerate(("Analysis", "Driver view", "Timed sessions · WIP")):
        button = ui.tk.Button(
            tab_bar,
            text=name,
            command=lambda selected=name: app._switch_tab(selected),
            relief="raised",
            bd=1,
            font=ui.FONT,
            padx=12,
            pady=5,
        )
        button.grid(row=0, column=index, sticky="ew", padx=(0, 5))
        tab_bar.grid_columnconfigure(index, weight=1)
        app.tab_buttons[name] = button

    body = ui.tk.Frame(parent)
    body.grid(row=1, column=0, sticky="nsew")
    body.grid_rowconfigure(0, weight=1)
    body.grid_columnconfigure(0, weight=1)
    app.tab_panels = {}
    for name in app.tab_buttons:
        panel = ui.tk.Frame(body)
        panel.grid(row=0, column=0, sticky="nsew")
        app.tab_panels[name] = panel

    analysis = app.tab_panels["Analysis"]
    analysis.grid_rowconfigure(1, weight=1)
    analysis.grid_columnconfigure(0, weight=1)
    app._build_comparison(analysis)
    app._build_plot(analysis)
    app._build_driver_view(app.tab_panels["Driver view"])
    app._build_timed_sessions_tab(app.tab_panels["Timed sessions · WIP"])
    app._switch_tab("Analysis")


def build_comparison(app: LapSimDesktop, parent: tk.Widget) -> None:
    from . import app as ui

    box = ui.tk.LabelFrame(
        parent, text="Compare car profiles", font=ui.FONT_BOLD, padx=8, pady=7,
        bd=1, relief="solid",
    )
    box.grid(row=0, column=0, sticky="ew", pady=(0, 8))
    box.grid_columnconfigure(0, weight=1, uniform="cars")
    box.grid_columnconfigure(1, weight=1, uniform="cars")
    app.compare_a_menu = ui.tk.OptionMenu(box, app.compare_a_var, "Profile A")
    app.compare_b_menu = ui.tk.OptionMenu(box, app.compare_b_var, "Profile B")
    for column, menu in enumerate((app.compare_a_menu, app.compare_b_menu)):
        menu.configure(relief="raised", bd=1, anchor="w", font=ui.FONT)
        menu.grid(row=0, column=column, sticky="ew", padx=(0, 5), pady=(0, 4))
        menu.bind("<Configure>", app._fit_menu_text, add="+")
    app.compare_button = ui.tk.Button(
        box, text="Run comparison", command=app._start_comparison,
        relief="raised", bd=1, font=ui.FONT_BOLD,
    )
    app.compare_button.grid(row=0, column=2, sticky="ew", pady=(0, 4))
    guidance = ui.tk.Label(
        box, text=("Comparisons use saved profile values and the standard "
                   "centerline. Save any edits first."),
        anchor="w", justify="left", font=("Segoe UI", 9), wraplength=720,
    )
    guidance.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(2, 0))
    guidance.bind("<Configure>", app._wrap_label_to_width, add="+")


def build_plot(app: LapSimDesktop, parent: tk.Widget) -> None:
    from . import app as ui

    plot_box = ui.tk.LabelFrame(
        parent,
        text="Course and speed",
        font=ui.FONT_BOLD,
        padx=6,
        pady=5,
        bd=1,
        relief="solid",
    )
    plot_box.grid(row=1, column=0, sticky="nsew")
    plot_box.grid_columnconfigure(0, weight=1)
    plot_box.grid_rowconfigure(2, weight=1)

    controls = app.plot_controls = ui.tk.Frame(plot_box)
    controls.grid(row=0, column=0, sticky="ew", pady=(0, 4))
    controls.grid_columnconfigure(4, weight=1)
    ui.tk.Button(controls, text="Fit course", command=app._fit_course, padx=7).grid(
        row=0, column=0, padx=(0, 4)
    )
    ui.tk.Button(controls, text="Zoom +", command=lambda: app._zoom_axes(0.8)).grid(
        row=0, column=1, padx=2
    )
    ui.tk.Button(controls, text="Zoom −", command=lambda: app._zoom_axes(1.25)).grid(
        row=0, column=2, padx=2
    )
    ui.tk.Label(controls, text="Trace").grid(row=0, column=3, padx=(10, 3))
    app.trace_menu = ui.tk.OptionMenu(
        controls, app.trace_var, *ui.TRACE_OPTIONS,
        command=lambda _choice: app._draw_plots(preserve_course_view=True),
    )
    app.trace_menu.configure(relief="raised", bd=1, anchor="w")
    app.trace_menu.grid(row=0, column=4, sticky="ew")
    app.trace_menu.bind("<Configure>", app._fit_menu_text, add="+")
    app.trace_axis_menu = ui.tk.OptionMenu(
        controls, app.trace_axis_var, "Distance", "Time",
        command=lambda _choice: app._draw_plots(preserve_course_view=True),
    )
    app.trace_axis_menu.configure(relief="raised", bd=1, width=8, anchor="w")
    app.trace_axis_menu.grid(row=0, column=5, padx=(4, 0))
    app.plot_hint = ui.tk.Label(
        controls,
        text="Drag map to pan · wheel to zoom",
        anchor="e",
    )
    app.plot_hint.grid(row=1, column=0, columnspan=6, sticky="e")

    app.course_warning_label = ui.tk.Label(
        plot_box,
        text=app._course_notice_text(),
        anchor="w", justify="left", wraplength=780, font=("Segoe UI", 9),
    )
    app.course_warning_label.grid(row=1, column=0, sticky="ew", pady=(0, 5))
    app.course_warning_label.bind("<Configure>", app._wrap_label_to_width, add="+")
    app._compact_options[app.course_warning_label] = {"font": ("Segoe UI", -11)}

    app.figure = ui.Figure(figsize=(9.0, 6.5), dpi=100, constrained_layout=True)
    app.course_ax = app.figure.add_subplot(2, 1, 1)
    app.speed_ax = app.figure.add_subplot(2, 1, 2)
    app.canvas = ui.FigureCanvasTkAgg(app.figure, master=plot_box)
    app.canvas_widget = app.canvas.get_tk_widget()
    app.canvas_widget.grid(row=2, column=0, sticky="nsew")
    app.canvas.mpl_connect("button_press_event", app._pan_start)
    app.canvas.mpl_connect("motion_notify_event", app._pan_move)
    app.canvas.mpl_connect("button_release_event", app._pan_end)
    app.canvas.mpl_connect("scroll_event", app._wheel_zoom)
    app._draw_plots()


def build_driver_view(app: LapSimDesktop, parent: tk.Frame) -> None:
    from . import app as ui

    parent.grid_columnconfigure(0, weight=1)
    parent.grid_rowconfigure(1, weight=1)
    heading = ui.tk.Frame(parent)
    heading.grid(row=0, column=0, sticky="ew", pady=(2, 5))
    ui.tk.Label(
        heading,
        text="Driver-centered course view",
        font=ui.FONT_BOLD,
        anchor="w",
    ).pack(side="left")
    app.driver_heading = ui.tk.Label(
        heading,
        textvariable=app.driver_run_label,
        anchor="e", justify="right", wraplength=380,
    )
    app.driver_heading.pack(side="right", fill="x", expand=True, padx=(5, 0))
    app.driver_heading.bind("<Configure>", app._wrap_label_to_width, add="+")

    app.driver_canvas = ui.tk.Canvas(
        parent, highlightthickness=1, bd=0, relief="solid",
    )
    app.driver_canvas.grid(row=1, column=0, sticky="nsew")
    app.driver_canvas.bind("<Configure>", lambda _event: app._draw_driver_view())
    app.driver_canvas.bind("<MouseWheel>", app._zoom_driver_view)

    controls = app.driver_controls = ui.tk.Frame(parent)
    controls.grid(row=2, column=0, sticky="ew", pady=(7, 2))
    controls.grid_columnconfigure(3, weight=1)
    app.driver_play_button = ui.tk.Button(
        controls, text="Play", command=app._toggle_driver_playback,
        state="disabled", width=8,
    )
    app.driver_play_button.grid(row=0, column=0, padx=(0, 4))
    ui.tk.Button(controls, text="Start", command=app._reset_driver_playback).grid(
        row=0, column=1, padx=(0, 8)
    )
    ui.tk.Label(
        controls, textvariable=app.driver_replay_heading, wraplength=120, justify="left",
    ).grid(row=0, column=2, padx=(0, 3))
    app.driver_replay_menu = ui.tk.OptionMenu(
        controls, app.driver_replay_var, "—",
    )
    app.driver_replay_menu.configure(state="disabled")
    app.driver_replay_menu.grid(row=0, column=3, sticky="ew", padx=(0, 8))
    app.driver_replay_menu.bind("<Configure>", app._fit_menu_text, add="+")
    ui.tk.Label(controls, text="Playback").grid(row=0, column=4, padx=(0, 3))
    app.driver_speed_menu = ui.tk.OptionMenu(
        controls, app.driver_speed_var, "0.25×", "0.5×", "1×", "2×", "4×",
    )
    app.driver_speed_menu.grid(row=0, column=5)
    app.driver_progress = ui.tk.Scale(
        parent,
        orient="horizontal",
        from_=0,
        to=1000,
        resolution=1,
        showvalue=False,
        variable=app.driver_progress_var,
        command=app._on_driver_scrub,
        highlightthickness=0,
    )
    app.driver_progress.grid(row=3, column=0, sticky="ew")

    measures = ui.tk.Frame(parent)
    measures.grid(row=4, column=0, sticky="ew", pady=(3, 5))
    for column, (key, title, weight) in enumerate((
        ("time", "TIME (s)", 23),
        ("distance", "STATION (m)", 24),
        ("speed", "SPEED (km/h)", 17),
        ("lateral", "LATERAL (g)", 16),
        ("heading", "MAP HEADING (°)", 20),
    )):
        box = ui.tk.Frame(measures, relief="solid", bd=1, padx=7, pady=5)
        box.grid(row=0, column=column, sticky="nsew", padx=(0, 4))
        measures.grid_columnconfigure(column, weight=weight, uniform="hud")
        title_label = app._driver_readout(box, title, app.driver_values[key])
        if key == "heading":
            app.driver_heading_title_label = title_label
    ui.tk.Label(
        parent, textvariable=app.driver_decision_title,
        font=ui.FONT_BOLD, anchor="w",
    ).grid(row=5, column=0, sticky="ew", pady=(3, 3))
    decision_boxes = ui.tk.Frame(parent)
    decision_boxes.grid(row=6, column=0, sticky="ew")
    for column in range(5):
        decision_boxes.grid_columnconfigure(column, weight=1, uniform="decision")
    for index, (key, title, _scale, _format) in enumerate(ui.DRIVER_CELL_BOXES):
        row, column = divmod(index, 5)
        box = ui.tk.Frame(decision_boxes, relief="solid", bd=1, padx=7, pady=4)
        box.grid(row=row, column=column, sticky="nsew", padx=(0, 4), pady=(0, 4))
        title_label = app._driver_readout(box, title, app.driver_decision_values[key])
        app.driver_decision_title_labels.append(title_label)
    app.driver_notice = ui.tk.Label(
        parent,
        textvariable=app.driver_note_var,
        justify="left",
        anchor="w",
        wraplength=820,
        font=("Segoe UI", 9),
    )
    app.driver_notice.grid(row=7, column=0, sticky="ew", pady=(2, 3))
    app.driver_notice.bind("<Configure>", app._wrap_label_to_width, add="+")
    app._compact_options[app.driver_notice] = {"font": ("Segoe UI", -11)}


def driver_readout(app: LapSimDesktop, box: tk.Frame, title: str, value: tk.StringVar) -> tk.Label:
    """Let long units wrap within the card instead of pushing another card off-screen."""
    from . import app as ui

    app._compact_options[box] = {"padx": 2, "pady": 2}
    caption = ui.tk.Label(box, text=title, font=("Segoe UI", 8), anchor="w", justify="left")
    caption.pack(fill="x")
    readout = ui.tk.Label(box, textvariable=value, font=("Consolas", 12), anchor="w", justify="left")
    app._compact_options[readout] = {"font": ("Consolas", -13)}
    readout.pack(side="bottom", fill="x")
    for label in (caption, readout):
        label.bind("<Configure>", app._wrap_label_to_width, add="+")
    return caption


def build_timed_sessions_tab(app: LapSimDesktop, parent: tk.Frame) -> None:
    from . import app as ui

    parent.grid_rowconfigure(0, weight=1)
    parent.grid_columnconfigure(0, weight=1)
    canvas = ui.tk.Canvas(parent, highlightthickness=0, bd=0)
    canvas.grid(row=0, column=0, sticky="nsew")
    scrollbar = ui.tk.Scrollbar(parent, orient="vertical", command=canvas.yview)
    scrollbar.grid(row=0, column=1, sticky="ns")
    canvas.configure(yscrollcommand=scrollbar.set)
    content = ui.tk.Frame(canvas)
    content.grid_columnconfigure(0, weight=1)
    content_window = canvas.create_window((0, 0), window=content, anchor="nw")
    content.bind(
        "<Configure>",
        lambda _event: canvas.configure(scrollregion=canvas.bbox("all")),
    )
    canvas.bind(
        "<Configure>",
        lambda event: canvas.itemconfigure(content_window, width=event.width),
    )
    parent = content
    ui.tk.Label(
        parent,
        text="Timed sessions and ghost · Work in Progress",
        font=ui.FONT_TITLE,
        anchor="w",
    ).grid(row=0, column=0, sticky="ew", pady=(10, 12))
    ui.tk.Label(
        parent,
        text=(
            "Planned teammate workflow: choose a versioned Terps vehicle and "
            "controller, drive a timed session against a ghost, save the "
            "complete run, and generate a comparison report. Recorded control "
            "inputs would then replay through the engineering model with "
            "defined numerical agreement tolerances."
        ),
        justify="left",
        anchor="w",
        wraplength=760,
        font=ui.FONT,
    ).grid(row=1, column=0, sticky="ew", pady=(0, 16))
    ui.tk.Label(
        parent,
        text="Current state",
        font=ui.FONT_BOLD,
        anchor="w",
    ).grid(row=2, column=0, sticky="ew", pady=(0, 5))
    ui.tk.Label(
        parent,
        text=(
            "The desktop app can compare car profiles and save modeled lap "
            "records. Interactive driving, a live ghost, a versioned Terps "
            "controller, and full-session comparison remain unavailable. "
            "The bounded synthetic preview can save its own trace and check "
            "recorded-control replay."
        ),
        justify="left",
        anchor="w",
        wraplength=760,
        font=ui.FONT,
    ).grid(row=3, column=0, sticky="ew", pady=(0, 16))
    ui.tk.Button(
        parent, text="Start timed session (not available)", state="disabled",
        relief="raised", bd=1,
    ).grid(row=4, column=0, sticky="w")
    ui.tk.Label(
        parent,
        text="Bounded driving preview",
        font=ui.FONT_BOLD,
        anchor="w",
    ).grid(row=5, column=0, sticky="ew", pady=(22, 5))
    ui.tk.Label(
        parent,
        text=(
            "Drive 80 m on a synthetic rounded rectangle with a synthetic "
            "four-wheel car. Steering and speed react to modeled pose and "
            "local grip. This separate model has no battery, motor, thermal "
            "system, ghost, or Formula SAE timed-lap result. The 3 m half-width "
            "is an assumption, not measured cone clearance. It uses "
            "Cell size (max) from Calculate; requests above 0.5 m keep the "
            "finer synthetic source grid. An eligible selected AI path can "
            "also be tracked for 80 m by this separate synthetic car; the "
            "pose road condition below is selected independently."
        ),
        justify="left", anchor="w", wraplength=760, font=ui.FONT,
    ).grid(row=6, column=0, sticky="ew", pady=(0, 9))
    scenario_controls = ui.tk.Frame(parent)
    scenario_controls.grid(row=7, column=0, sticky="w", pady=(0, 4))
    ui.tk.Label(scenario_controls, text="Road condition").pack(
        side="left", padx=(0, 6),
    )
    app.pose_scenario_menu = ui.tk.OptionMenu(
        scenario_controls, app.pose_scenario_var,
        ui.POSE_SCENARIO_UNIFORM, ui.POSE_SCENARIO_PATCH,
    )
    app.pose_scenario_menu.configure(relief="raised", bd=1, font=ui.FONT)
    app.pose_scenario_menu.pack(side="left")
    ui.tk.Label(scenario_controls, text="Initial lateral offset (m)").pack(
        side="left", padx=(16, 6),
    )
    app.pose_offset_entry = ui.tk.Entry(
        scenario_controls, textvariable=app.pose_offset_var,
        width=8, relief="sunken", bd=1, font=ui.FONT,
    )
    app.pose_offset_entry.pack(side="left")
    ui.tk.Label(
        parent,
        text=("Optional assumed patch on the first synthetic bend: world "
              "x 36–55 m, y −3–16 m; road grip 0.3× the base. "
              "No measured dry or wet-road calibration. Initial offset "
              f"range: ±{ui.PoseDriverSettings().usable_half_width_m:.1f} m "
              "from center; positive is left of travel."),
        justify="left", anchor="w", wraplength=760,
    ).grid(row=8, column=0, sticky="ew", pady=(0, 8))
    pose_actions = ui.tk.Frame(parent)
    pose_actions.grid(row=9, column=0, sticky="w")
    app.pose_preview_button = ui.tk.Button(
        pose_actions, text="Run 80 m synthetic pose preview",
        command=app._start_pose_preview,
        relief="raised", bd=1,
    )
    app.pose_preview_button.pack(side="left")
    app.pose_save_button = ui.tk.Button(
        pose_actions, text="Save last synthetic trace…",
        command=app._save_pose_record, state="disabled",
        relief="raised", bd=1,
    )
    app.pose_save_button.pack(side="left", padx=(8, 0))
    app.pose_load_button = ui.tk.Button(
        pose_actions, text="Load synthetic trace…",
        command=app._load_pose_record, relief="raised", bd=1,
    )
    app.pose_load_button.pack(side="left", padx=(8, 0))
    app.pose_ai_preview_button = ui.tk.Button(
        parent, text="Preview selected AI path (80 m)",
        command=lambda: app._start_pose_preview(use_selected_ai_path=True),
        state="disabled", relief="raised", bd=1,
    )
    app.pose_ai_preview_button.grid(row=10, column=0, sticky="w", pady=(7, 0))
    ui.tk.Label(
        parent, textvariable=app.pose_ai_availability,
        justify="left", anchor="w", wraplength=760, font=ui.FONT,
    ).grid(row=11, column=0, sticky="ew", pady=(4, 0))
    ui.tk.Label(
        parent, textvariable=app.pose_preview_status,
        justify="left", anchor="w", wraplength=760, font=ui.FONT,
    ).grid(row=12, column=0, sticky="ew", pady=(8, 0))
    ui.tk.Label(
        parent, textvariable=app.pose_record_status,
        justify="left", anchor="w", wraplength=760, font=ui.FONT,
    ).grid(row=13, column=0, sticky="ew", pady=(4, 0))
    for widget in (canvas, content, *app._walk_widgets(content)):
        widget.bind(
            "<MouseWheel>",
            lambda event: canvas.yview_scroll(-int(event.delta / 120), "units"),
        )
    app._update_pose_ai_preview_availability()


def render_driver_frame(app: LapSimDesktop) -> None:
    from . import app as ui

    playback = app.driver_playback
    if playback is None:
        return
    frame = playback.frame_at(app._driver_playback_time_s)
    app.driver_values["time"].set(
        f"{frame.time_s:.2f} elapsed" if app._driver_live_mode
        else f"{frame.time_s:.2f} / {playback.duration_s:.2f}"
    )
    station_available = (
        playback.projection_valid_at(app._driver_playback_time_s)
        if isinstance(playback, (ui.PoseDriverPlayback, ui.PoseDriverLivePlayback))
        else True
    )
    app.driver_values["distance"].set(
        f"{frame.distance_m:.1f} / {playback.track.length_m:.1f}"
        if station_available else "—"
    )
    app.driver_values["speed"].set(f"{frame.speed_mps * 3.6:.1f}")
    app.driver_values["lateral"].set(
        f"{frame.lateral_acceleration_mps2 / 9.80665:+.2f}"
        if ui.np.isfinite(frame.lateral_acceleration_mps2) else "—"
    )
    app.driver_values["heading"].set(
        f"{float(ui.np.degrees(frame.course_heading_rad)):+.1f}"
    )
    if isinstance(playback, (ui.PoseDriverPlayback, ui.PoseDriverLivePlayback)):
        pose_values = playback.control_values_at(app._driver_playback_time_s)
        for index, (key, _title, _scale, _format) in enumerate(ui.DRIVER_CELL_BOXES):
            raw = pose_values[index] if pose_values is not None else None
            app.driver_decision_values[key].set(
                f"{raw:{ui.POSE_DRIVER_BOX_FORMATS[index]}}"
                if raw is not None and ui.np.isfinite(raw) else "—"
            )
    else:
        decision = app._live_decision if app._driver_live_mode else frame.decision
        for key, _title, scale, format_spec in ui.DRIVER_CELL_BOXES:
            raw = getattr(decision, key) if decision is not None else None
            app.driver_decision_values[key].set(
                f"{raw * scale:{format_spec}}"
                if isinstance(raw, (int, float)) and ui.np.isfinite(raw)
                else "—"
            )
    app._driver_updating_scale = True
    app.driver_progress_var.set(
        1000.0 * frame.distance_m / playback.track.length_m
        if app._driver_live_mode else
        1000.0 * frame.time_s / playback.duration_s
        if playback.duration_s > 0 else 0.0
    )
    app._driver_updating_scale = False
    app._draw_driver_view()


def draw_driver_path(
    app: LapSimDesktop, canvas: tk.Canvas, playback: DriverPlayback, frame: DriverFrame,
    width: int, height: int, background: str, foreground: str, *, locate: bool,
) -> None:
    from . import app as ui

    ahead_m = app._driver_look_ahead_m
    behind_m = ahead_m * 0.25
    scale = height * 0.80 / (ahead_m + behind_m)
    origin_x = width / 2.0
    origin_y = height * 0.78
    samples = playback.local_path_m(
        frame, behind_m=behind_m, ahead_m=ahead_m,
        spacing_m=max(0.75, ahead_m / 100.0),
    )
    coords: list[float] = []
    for right_m, forward_m in samples:
        coords.extend((origin_x + right_m * scale, origin_y - forward_m * scale))
    if len(coords) >= 4:
        canvas.create_line(
            *coords, fill=foreground, width=2, smooth=False,
            tags=("driver_live_path",),
        )
    # The triangular marker stays fixed; the displayed course rotates.
    canvas.create_polygon(
        origin_x, origin_y - 13,
        origin_x - 9, origin_y + 11,
        origin_x + 9, origin_y + 11,
        outline=foreground, fill=background, width=2,
    )
    canvas.create_text(
        12, 12, text="FORWARD ↑", anchor="nw", fill=foreground,
        font=ui.FONT_BOLD,
    )
    compact = locate and height < 180
    canvas.create_text(
        12 if compact else width - 12, 36 if compact else 12,
        text=("LIVE SYNTHETIC POSE · ASSUMED PATH"
              if isinstance(playback, ui.PoseDriverLivePlayback) else
              ("LIVE MODEL STEP" if app._driver_stream_active
               else "LAST ACCEPTED STEP") + " · REFERENCE PATH"
              if app._driver_live_mode else
              "SYNTHETIC POSE MODEL · EXPERIMENT"
              if isinstance(playback, ui.PoseDriverPlayback) else
              "MODEL REFERENCE · NOT POSE"),
        anchor="nw" if compact else "ne", fill=foreground,
        font=("Consolas", 9),
    )
    canvas.create_text(
        12, height - 12,
        text=f"Look-ahead {ahead_m:.0f} m · wheel to zoom",
        anchor="sw", fill=foreground, font=("Consolas", 9),
    )


def draw_step_map(
    canvas: tk.Canvas, playback: DriverPlayback, frame: DriverFrame,
    step: LapProgressSnapshot, width: int, height: int, background: str, foreground: str,
) -> None:
    """Fit the entire solver grid in fixed map axes, including the closing point."""
    from . import app as ui

    left, right = width - 252, width - 12
    compact = height < 180
    top, bottom = (6, height - 6) if compact else (38, min(height - 10, 272))
    upper, lower = (top + 40, bottom - 50) if compact else (top + 48, bottom - 62)
    xs, ys = playback.track_x, playback.track_y
    xmin, xmax = float(xs.min()), float(xs.max())
    ymin, ymax = float(ys.min()), float(ys.max())
    scale = min(
        (right - left - 44) / (xmax - xmin) if xmax > xmin else float("inf"),
        (lower - upper) / (ymax - ymin) if ymax > ymin else float("inf"),
    )
    if not ui.isfinite(scale) or scale <= 0:
        return
    mid = (left + right) / 2
    # The local path rotates, but this projection always has +Y pointing up.
    map_x = mid + (xs - (xmin + xmax) / 2) * scale
    map_y = (upper + lower) / 2 - (ys - (ymin + ymax) / 2) * scale
    x = mid + (frame.x_m - (xmin + xmax) / 2) * scale
    y = (upper + lower) / 2 - (frame.y_m - (ymin + ymax) / 2) * scale

    def tags(part: str) -> tuple[str, str]:
        return "step_map", "step_map_" + part

    def label(
        part: str, px: float, py: float, text: str,
        anchor: Literal["center", "w", "e"] = "center",
    ) -> None:
        header = part == "title"
        canvas.create_text(
            px, py, text=text, anchor=anchor, tags=tags(part),
            fill=background if header else foreground,
            font=("Segoe UI", -11 if compact else -12, "bold" if header else "normal"),
        )

    canvas.create_rectangle(
        left, top, right, bottom, fill=background, outline=foreground, tags=tags("panel"),
    )
    bar = 16 if compact else 20
    canvas.create_rectangle(
        left, top, right, top + bar, fill=foreground, outline="", tags=tags("bar"),
    )
    label("title", mid, top + bar / 2, f"Fixed course · Cell {step.cell_index + 1}/{step.cell_count}")
    key_y = top + bar + 8
    canvas.create_rectangle(
        left + 8, key_y - 4, left + 16, key_y + 4,
        outline=foreground, fill=background, tags=tags("symbol"),
    )
    label("key", left + 21, key_y, "Start", "w")
    label("axes", right - 8, key_y, "+X →    +Y ↑", "e")
    canvas.create_line(
        *ui.np.column_stack((map_x, map_y)).ravel().tolist(),
        fill=foreground, width=1.5, smooth=False, tags=tags("path"),
    )
    sx, sy = map_x[0], map_y[0]
    canvas.create_rectangle(
        sx - 6, sy - 6, sx + 6, sy + 6,
        outline=foreground, fill=background, tags=tags("start"),
    )
    angle = frame.course_heading_rad
    tip = (x + 15 * ui.cos(angle), y - 15 * ui.sin(angle))
    # An arrow parallel to the road needs contrast against the line itself.
    canvas.create_line(
        x, y, *tip, fill=background, width=4, arrow="last", arrowshape=(8, 9, 4),
        tags=tags("halo"),
    )
    canvas.create_line(
        x, y, *tip, fill=foreground, width=2, arrow="last", arrowshape=(6, 7, 3),
        tags=tags("heading"),
    )
    canvas.create_oval(
        x - 3.5, y - 3.5, x + 3.5, y + 3.5,
        fill=foreground, outline=background, tags=tags("marker"),
    )
    power = step.battery_power_w
    net = f"{power / 1000:+.1f}" if power is not None and ui.isfinite(power) else "—"
    label("position", mid, bottom - (24 if compact else 30),
          f"X {frame.x_m:+.1f} m    Y {frame.y_m:+.1f} m")
    label("values", mid, bottom - (9 if compact else 12),
          f"{step.speed_mps * 3.6:.1f} km/h · {net} kW net")


def draw_driver_static_preview(
    canvas: tk.Canvas, track: Any, width: int, height: int,
    foreground: str,
) -> None:
    """Fit the source map while no accepted solver cell is being shown."""
    from . import app as ui

    x_m = ui.np.asarray(track.x_m, dtype=float)
    y_m = ui.np.asarray(track.y_m, dtype=float)
    if x_m.size > 1500:
        indices = ui.np.linspace(0, x_m.size - 1, 1500, dtype=int)
        x_m = x_m[indices]
        y_m = y_m[indices]
    x_center = 0.5 * (float(ui.np.min(x_m)) + float(ui.np.max(x_m)))
    y_center = 0.5 * (float(ui.np.min(y_m)) + float(ui.np.max(y_m)))
    x_span = float(ui.np.max(x_m) - ui.np.min(x_m))
    y_span = float(ui.np.max(y_m) - ui.np.min(y_m))
    scale = min(
        (width - 60.0) / max(x_span, 1.0),
        (height - 90.0) / max(y_span, 1.0),
    )
    coords: list[float] = []
    for x, y in zip(x_m, y_m, strict=True):
        coords.extend((
            width / 2.0 + (float(x) - x_center) * scale,
            height / 2.0 - (float(y) - y_center) * scale,
        ))
    if len(coords) >= 4:
        canvas.create_line(
            *coords, fill=foreground, width=2, smooth=False,
            tags=("driver_preview_path",),
        )
    start_x, start_y = coords[:2]
    canvas.create_oval(
        start_x - 4, start_y - 4, start_x + 4, start_y + 4,
        outline=foreground, width=2, tags=("driver_preview_start",),
    )
    canvas.create_text(
        12, 12, text="STATIC SOURCE COURSE · NO VEHICLE POSE",
        anchor="nw", fill=foreground, font=ui.FONT_BOLD,
    )
    canvas.create_text(
        12, height - 12,
        text="Start marked · waiting for accepted model cells",
        anchor="sw", fill=foreground, font=("Consolas", 9),
    )


def draw_calculation_progress(app: LapSimDesktop) -> None:
    """Draw one plain bar; percentages describe only accepted cells in a pass."""
    canvas = app.calculation_progress_bar
    background, foreground = app._theme_colors()
    canvas.configure(background=background)
    canvas.delete("all")
    # Before layout, options can be Tk screen distances such as "10c".
    # Use Tk's requested pixel size until the actual geometry is available.
    width, height = canvas.winfo_width(), canvas.winfo_height()
    if width <= 1:
        width = max(canvas.winfo_reqwidth(), 2)
    if height <= 1:
        height = max(canvas.winfo_reqheight(), 2)
    interior_width = max(width - 2, 0)
    if app._calculation_progress_mode in {"determinate", "complete"}:
        fill_width = round(interior_width * app._calculation_progress_fraction)
        if fill_width:
            canvas.create_rectangle(
                1, 1, 1 + fill_width, height - 1,
                fill=foreground, outline="",
            )
    elif app._calculation_progress_mode == "indeterminate":
        segment_width = min(interior_width, max(12, round(interior_width * 0.18)))
        span = max(interior_width - segment_width, 0)
        phase = (app._calculation_progress_tick * 8) % max(2 * span, 1)
        left = 1 + (phase if phase <= span else 2 * span - phase)
        canvas.create_rectangle(
            left, 1, left + segment_width, height - 1,
            fill=foreground, outline="",
        )


def draw_plots(app: LapSimDesktop, *, preserve_course_view: bool = False) -> None:
    from . import app as ui

    if app.figure is None or app.canvas is None:
        return
    background, foreground = app._theme_colors()
    previous_xlim = app.course_ax.get_xlim() if preserve_course_view else None
    previous_ylim = app.course_ax.get_ylim() if preserve_course_view else None

    app.figure.set_facecolor(background)
    app.course_ax.clear()
    app.speed_ax.clear()
    for axis in (app.course_ax, app.speed_ax):
        axis.set_facecolor(background)
        axis.tick_params(axis="both", colors=foreground, labelsize=9)
        for spine in axis.spines.values():
            spine.set_color(foreground)

    x = ui.np.asarray(app.track.x_m, dtype=float)
    y = ui.np.asarray(app.track.y_m, dtype=float)
    if app._selected_path_track is None:
        app.course_ax.plot(x, y, color=foreground, linewidth=1.4)
    else:
        selected_x = ui.np.asarray(app._selected_path_track.x_m, dtype=float)
        selected_y = ui.np.asarray(app._selected_path_track.y_m, dtype=float)
        app.course_ax.plot(
            x, y, color=foreground, linewidth=1.0, linestyle="--",
            label="Reference course",
        )
        app.course_ax.plot(
            selected_x, selected_y, color=foreground, linewidth=1.7,
            label="Selected model path",
        )
        app.course_ax.legend(
            frameon=False, labelcolor=foreground, facecolor=background,
            fontsize=8,
        )
    if app._displayed_ai_road is not None:
        patch = app._displayed_ai_road.patches[0]
        app.course_ax.add_patch(ui.Rectangle(
            (patch.x_min_m, patch.y_min_m),
            patch.x_max_m - patch.x_min_m,
            patch.y_max_m - patch.y_min_m,
            fill=False, edgecolor=foreground, linewidth=1.1,
            linestyle=":", label="Assumed low-grip rectangle",
        ))
        app.course_ax.legend(
            frameon=False, labelcolor=foreground, facecolor=background,
            fontsize=8,
        )
    app.course_ax.plot(
        [x[0]],
        [y[0]],
        marker="s",
        markersize=6,
        markerfacecolor=background,
        markeredgecolor=foreground,
        linestyle="none",
    )
    course_title = app.course_ax.set_title(
        (f"Top-down {app.course_spec.label} · {app.track.length_m:.0f} m"
         if app._selected_path_track is None else
         f"Top-down model path ({app.course_spec.label}) · "
         f"{app._selected_path_track.length_m:.0f} m"),
        color=foreground,
        loc="left",
        fontsize=11,
    )
    # Equal aspect can put the left spine near the middle of a narrow plot.
    # Keep the existing title artist but center its text over the map.
    course_title.set_x(0.5)
    course_title.set_horizontalalignment("center")
    app.course_ax.set_xlabel("Map X (m)", color=foreground, fontsize=9)
    app.course_ax.set_ylabel("Map Y (m)", color=foreground, fontsize=9)
    app.course_ax.set_aspect("equal", adjustable="box")
    app.course_ax.grid(False)
    if previous_xlim and previous_ylim:
        app.course_ax.set_xlim(previous_xlim)
        app.course_ax.set_ylim(previous_ylim)
    else:
        app._fit_course()

    trace_label = app.trace_var.get()
    trace_channel, scale, unit = ui.TRACE_OPTIONS[trace_label]
    horizontal_label = app.trace_axis_var.get()
    horizontal_channel = (
        "vehicle.time_s" if horizontal_label == "Time" else "vehicle.distance_m"
    )
    runs = (
        app._comparison_results
        if app._comparison_results is not None
        else (("Current run", app._last_result),)
        if app._last_result is not None
        else ()
    )
    plotted = 0
    for (name, result), line_style in zip(runs, ("-", "--"), strict=False):
        if result.telemetry is None:
            continue
        try:
            horizontal = ui.np.asarray(
                result.telemetry[horizontal_channel], dtype=float
            )
            values = ui.np.asarray(result.telemetry[trace_channel], dtype=float) * scale
        except KeyError:
            continue
        if horizontal.shape != values.shape or horizontal.size == 0:
            continue
        app.speed_ax.plot(
            horizontal, values, color=foreground, linestyle=line_style,
            linewidth=1.2, label=name,
        )
        plotted += 1
    if app._comparison_results is not None and plotted:
        app.speed_ax.legend(
            frameon=False, labelcolor=foreground, facecolor=background,
            fontsize=8,
        )
    if not plotted:
        app.speed_ax.text(
            0.5,
            0.5,
            "Run a lap to display this trace" if not runs else "Trace unavailable",
            color=foreground,
            ha="center",
            va="center",
            transform=app.speed_ax.transAxes,
        )
    app.speed_ax.set_title(
        f"{trace_label} by {horizontal_label.lower()}", color=foreground,
        loc="left", fontsize=11,
    )
    app.speed_ax.set_xlabel(
        "Time (s)" if horizontal_label == "Time" else "Distance (m)",
        color=foreground, fontsize=9,
    )
    axis_text = f"{trace_label} ({unit})"
    if len(axis_text) > 20:
        axis_text = axis_text.replace(" ", "\n", 1)
    app.speed_ax.set_ylabel(axis_text, color=foreground, fontsize=9)
    app.speed_ax.grid(False)
    app.canvas.draw_idle()


def fit_course(app: LapSimDesktop) -> None:
    from . import app as ui

    if app.course_ax is None:
        return
    x = ui.np.asarray(app.track.x_m, dtype=float)
    y = ui.np.asarray(app.track.y_m, dtype=float)
    span = max(float(ui.np.ptp(x)), float(ui.np.ptp(y)), 1.0)
    margin = max(span * 0.04, 2.0)
    # Tall, narrow courses still need room for map ticks and a pan target.
    # Padding only X retains the height-limited scale and the full course.
    x_margin = margin + max(0.0, (span - float(ui.np.ptp(x))) / 2)
    app.course_ax.set_xlim(float(ui.np.min(x)) - x_margin, float(ui.np.max(x)) + x_margin)
    app.course_ax.set_ylim(float(ui.np.min(y)) - margin, float(ui.np.max(y)) + margin)
    app.course_ax.set_aspect("equal", adjustable="box")
    if app.canvas is not None:
        app.canvas.draw_idle()


def show_result(app: LapSimDesktop, result: Any, *, track_length_m: float | None = None) -> None:
    from . import app as ui

    summary = ui.summarize_lap(
        result, app.track.length_m if track_length_m is None else track_length_m
    )
    values = {
        "lap_time": f"{summary.lap_time_s:.2f}",
        "peak_speed": f"{summary.peak_speed_kph:.1f}",
        "average_speed": f"{summary.average_speed_kph:.1f}",
        "distance": f"{summary.distance_m:.0f}",
        "energy": f"{summary.pack_energy_kwh:.5f}",
        "lateral_g": f"{summary.peak_lateral_g:.2f}",
        "entry_speed": (
            f"{result.starting_speed_mps * 3.6:.1f}"
            if result.starting_speed_mps is not None else "—"
        ),
        "exit_speed": (
            f"{result.ending_speed_mps * 3.6:.1f}"
            if result.ending_speed_mps is not None else "—"
        ),
    }
    for key, value in values.items():
        app.output_values[key].configure(text=value)
    app._draw_plots(preserve_course_view=True)


def show_path_comparison(app: LapSimDesktop) -> None:
    from . import app as ui

    if app._path_comparison is None:
        return
    plan, comparison, assumptions = app._path_comparison
    if (
        comparison.baseline_time_s is None
        or comparison.candidate_time_s is None
        or comparison.baseline_run is None
        or not comparison.baseline_run.completed
        or comparison.candidate_run is None or not comparison.candidate_run.completed
    ):
        return
    baseline = ui.summarize_lap(
        comparison.baseline_run, plan.baseline_track.length_m
    )
    candidate = ui.summarize_lap(
        comparison.candidate_run, comparison.candidate_track.length_m
    )
    course_label = app.course_spec.label
    synthetic_course = app.course_spec.synthetic
    window = ui.tk.Toplevel(app.root)
    window.title("LapSim path comparison")
    window.geometry("800x575")
    body = ui.tk.Frame(window, padx=12, pady=12)
    body.pack(fill="both", expand=True)
    ui.tk.Label(body, text="Experimental path comparison", font=ui.FONT_TITLE).grid(
        row=0, column=0, columnspan=4, sticky="w", pady=(0, 5)
    )
    ui.tk.Label(
        body, textvariable=app._window_ai_grid_context(window), font=ui.FONT_BOLD,
        anchor="w", justify="left", wraplength=755,
    ).grid(row=1, column=0, columnspan=4, sticky="ew", pady=(0, 5))
    ui.tk.Label(
        body,
        text=(f"Course: {course_label}. One car, one geometric source, "
              f"assumed ±{assumptions[0]:g} m "
              f"corridor. {ui._ai_road_label(app._displayed_ai_road, app._displayed_road_grip_multiplier or 1.0)} "
              + (
                  "Best tested AI path is a grip-aware detour. "
                  if getattr(comparison, "candidate_strategy", None) == "grip_detour"
                  else f"Best tested AI path uses {comparison.candidate_strength:g}× proposed offset. "
              )
              + "Candidate − centerline; negative lap-time Δ is faster."),
        anchor="w", justify="left", wraplength=755,
    ).grid(row=2, column=0, columnspan=4, sticky="ew", pady=(0, 10))
    for column, heading in enumerate((
        "Measure", "Geometric centerline", "Best tested AI path", "Δ candidate − centerline",
    )):
        ui.tk.Label(
            body, text=heading, font=ui.FONT_BOLD, anchor="w", wraplength=180,
        ).grid(row=3, column=column, sticky="ew", padx=3, pady=3)
    rows = (
        ("Lap time (s)", "lap_time_s", 3),
        ("Path length (m)", "distance_m", 1),
        ("Peak speed (km/h)", "peak_speed_kph", 1),
        ("Average speed (km/h)", "average_speed_kph", 1),
        ("Equivalent energy (kWh)", "pack_energy_kwh", 3),
        ("Peak lateral (g)", "peak_lateral_g", 2),
    )
    for row, (label, field, places) in enumerate(rows, start=4):
        base_value = getattr(baseline, field)
        candidate_value = getattr(candidate, field)
        cells = (
            label, f"{base_value:.{places}f}",
            f"{candidate_value:.{places}f}",
            f"{candidate_value - base_value:+.{places}f}",
        )
        for column, value in enumerate(cells):
            ui.tk.Label(
                body, text=value, anchor="w" if column == 0 else "e",
                relief="solid", bd=1, padx=6, pady=5,
                font=ui.FONT if column == 0 else ("Consolas", 10),
            ).grid(row=row, column=column, sticky="ew", padx=3, pady=2)
    for row, label, baseline_speed, candidate_speed in (
        (10, "Rolling start speed (km/h)",
         comparison.baseline_run.starting_speed_mps,
         comparison.candidate_run.starting_speed_mps),
        (11, "Finish speed (km/h)",
         comparison.baseline_run.ending_speed_mps,
         comparison.candidate_run.ending_speed_mps),
        (12, "Seam speed Δ (km/h)",
         comparison.baseline_run.seam_speed_delta_mps,
         comparison.candidate_run.seam_speed_delta_mps),
    ):
        speed_format = "+.1f" if row == 12 else ".1f"
        speed_cells = (
            label,
            f"{baseline_speed * 3.6:{speed_format}}"
            if baseline_speed is not None else "—",
            f"{candidate_speed * 3.6:{speed_format}}"
            if candidate_speed is not None else "—",
            f"{(candidate_speed - baseline_speed) * 3.6:+.1f}"
            if baseline_speed is not None and candidate_speed is not None else "—",
        )
        for column, value in enumerate(speed_cells):
            ui.tk.Label(
                body, text=value, anchor="w" if column == 0 else "e",
                relief="solid", bd=1, padx=6, pady=5,
                font=ui.FONT if column == 0 else ("Consolas", 10),
            ).grid(row=row, column=column, sticky="ew", padx=3, pady=2)
    for column in range(4):
        body.grid_columnconfigure(column, weight=1)
    ui.tk.Label(
        body,
        text=(
            "Widths and vehicle envelope are assumptions. This synthetic "
            "course demonstrates the model and optimizer; it is not a "
            "surveyed Formula SAE course or a validated Terps prediction. "
            if synthetic_course else
            "Widths and vehicle envelope are assumptions. The source x/y "
            "map and recorded curvature disagree; these are model "
            "scenarios, not validated Terps lap predictions. "
        ) + (
            "Rolling start speed is solved separately for each path by "
            "speed-seam shooting; starts may differ. The effective "
            "vehicle configuration, initial pack state, and torque "
            "request are the same for both paths. Seam speed Δ is finish "
            "minus start; the timed AI trials close it within 0.005 m/s."
        ),
        anchor="w", justify="left", wraplength=755,
    ).grid(row=13, column=0, columnspan=4, sticky="ew", pady=(10, 0))
    app._apply_theme()


def show_comparison(
    app: LapSimDesktop, outcomes: tuple[tuple[str, Any], ...], step_m: float,
    torque_fraction: float, run_ids: tuple[str, ...],
    road_grip_multiplier: float = 1.0,
) -> None:
    from . import app as ui

    first_name, first_result = outcomes[0]
    second_name, second_result = outcomes[1]
    first = ui.summarize_lap(first_result, app.track.length_m)
    second = ui.summarize_lap(second_result, app.track.length_m)
    window = ui.tk.Toplevel(app.root)
    window.title("LapSim car comparison")
    window.geometry("760x585")
    box = ui.tk.Frame(window, padx=12, pady=12)
    box.pack(fill="both", expand=True)
    ui.tk.Label(box, text="Same course, run settings and rolling start", font=ui.FONT_TITLE).grid(
        row=0, column=0, columnspan=4, sticky="w", pady=(0, 5)
    )
    ui.tk.Label(
        box,
        text=f"Course: {app.course_spec.label} · Cell size (max): {step_m:g} m · driver request: "
             f"{torque_fraction * 100:g}% · assumed uniform road grip: "
             f"{road_grip_multiplier * 100:g}% · "
             "Δ = B − A; positive lap-time Δ is slower",
        anchor="w", justify="left", wraplength=720,
    ).grid(row=1, column=0, columnspan=4, sticky="ew", pady=(0, 12))
    headings = (
        "Measure",
        f"A · {first_name.removeprefix('Built-in: ').removeprefix('Saved: ')}",
        f"B · {second_name.removeprefix('Built-in: ').removeprefix('Saved: ')}",
        "Δ B − A",
    )
    for column, heading in enumerate(headings):
        ui.tk.Label(
            box, text=heading, font=ui.FONT_BOLD, anchor="w",
            justify="left", wraplength=180,
        ).grid(
            row=2, column=column, sticky="ew", padx=4, pady=4
        )
    rows = (
        ("Lap time (s)", "lap_time_s", 2),
        ("Peak speed (km/h)", "peak_speed_kph", 1),
        ("Average speed (km/h)", "average_speed_kph", 1),
        ("Distance (m)", "distance_m", 0),
        ("Net energy* (kWh)", "pack_energy_kwh", 5),
        ("Peak lateral (g)", "peak_lateral_g", 2),
    )
    for row_number, (label, field, places) in enumerate(rows, start=3):
        a_value = getattr(first, field)
        b_value = getattr(second, field)
        for column, value in enumerate((label, f"{a_value:.{places}f}", f"{b_value:.{places}f}", f"{b_value - a_value:+.{places}f}")):
            ui.tk.Label(
                box, text=value, anchor="w" if column == 0 else "e",
                relief="solid", bd=1, padx=6, pady=5,
                font=("Consolas", 10) if column else ui.FONT,
            ).grid(row=row_number, column=column, sticky="ew", padx=2, pady=2)
    for row_number, label, a_speed, b_speed in (
        (9, "Shared start speed (km/h)", first_result.starting_speed_mps,
         second_result.starting_speed_mps),
        (10, "Finish speed (km/h)", first_result.ending_speed_mps,
         second_result.ending_speed_mps),
    ):
        speed_cells = (
            label,
            f"{a_speed * 3.6:.1f}" if a_speed is not None else "—",
            f"{b_speed * 3.6:.1f}" if b_speed is not None else "—",
            f"{(b_speed - a_speed) * 3.6:+.1f}"
            if a_speed is not None and b_speed is not None else "—",
        )
        for column, value in enumerate(speed_cells):
            ui.tk.Label(
                box, text=value, anchor="w" if column == 0 else "e",
                relief="solid", bd=1, padx=6, pady=5,
                font=("Consolas", 10) if column else ui.FONT,
            ).grid(row=row_number, column=column, sticky="ew", padx=2, pady=2)
    first_seam = first_result.seam_speed_delta_mps
    second_seam = second_result.seam_speed_delta_mps
    seam_cells = (
        "Seam speed Δ (km/h)",
        f"{first_seam * 3.6:+.1f}" if first_seam is not None else "—",
        f"{second_seam * 3.6:+.1f}" if second_seam is not None else "—",
        f"{(second_seam - first_seam) * 3.6:+.1f}"
        if first_seam is not None and second_seam is not None else "—",
    )
    for column, value in enumerate(seam_cells):
        ui.tk.Label(
            box, text=value, anchor="w" if column == 0 else "e",
            relief="solid", bd=1, padx=6, pady=5,
            font=("Consolas", 10) if column else ui.FONT,
        ).grid(row=11, column=column, sticky="ew", padx=2, pady=2)
    for column in range(4):
        box.grid_columnconfigure(column, weight=1)
    ui.tk.Label(
        box,
        text="*Equivalent pack-model energy. Seam speed Δ = finish minus start; "
             "a nonzero value means a single initial-condition lap, not "
             "a periodic steady-state lap. These are "
             + ("synthetic course model comparisons." if app.course_spec.synthetic
                else "model comparisons on the selected source course."),
        anchor="w", justify="left", wraplength=720,
    ).grid(row=12, column=0, columnspan=4, sticky="ew", pady=(10, 0))
    ui.tk.Label(
        box,
        text=f"Saved records: A {run_ids[0][:16]} · B {run_ids[1][:16]}",
        anchor="w", font=("Consolas", 9),
    ).grid(row=13, column=0, columnspan=4, sticky="ew", pady=(5, 0))
    app._apply_theme()
