# Formula SAE Event Simulator

## Start here

- [Web simulator](https://lapsim-team-lab.kazagpt.chatgpt.site/) — Calculate a prescribed-path lap in your browser.
- [Interactive physics flowchart](https://lapsim-team-lab.kazagpt.chatgpt.site/map/index.html) — Expand the hosted simulator's architecture, equations, and declared source variables.
- [Torque-control tournament results](https://lucaskazaki.github.io/lapsim/tournament/) — Review recorded R11 simulation results by course and control strategy. The six-course campaign is not included.
- [Recorded tournament replay](https://lucaskazaki.github.io/lapsim/tournament/video.html) — Watch the 42-second R11 simulation replay, with the fastest accepted result highlighted and chapters for each course.
- [Simulator source](src/) — Browse the Python simulator modules and vehicle-model implementation.
- [Browser simulator guide](docs/web_simulator.md) — Read supported inputs, limitations, build steps, and browser verification notes.
- [Controller source guide](docs/controller_source.md) — Reproduce the imported Python and host-C controller evidence and inspect its validation limits.

LapSim simulates Formula SAE endurance, acceleration, and skidpad using a
course and a distance-indexed control profile. Each event returns estimated
points, time, energy, completion status, and synchronized component telemetry.

The browser simulator and tournament viewer are separate publications. The
simulator estimates performance along a prescribed path; the tournament viewer
displays recorded simulation results. Neither provides measured vehicle
performance or official competition results.

The vehicle is composed from independently replaceable motor, inverter,
chain-drive, battery, aero, chassis, suspension, tire, and brake models. The
included implementations are baseline models with defined interfaces for
substituting higher-fidelity models.

`vehicle_model/vehicle.py` is the top-level coordinator. Component files are
organized by the `electrical`, `aero`, `powertrain`, and `mech` subteam
packages, while the root `vehicle_model` package continues to re-export the
main classes for concise imports.

<a id="browser-simulator-and-shareable-physics-map"></a>

## Browser simulator and physics map

The team browser release combines a prescribed-path lap simulator, the full
expandable source/physics map, and [driving-control research](docs/simulator_research.md).
Hosted site: [LapSim Team Lab](https://lapsim-team-lab.kazagpt.chatgpt.site).
The hosted simulator's manifest was verified on 16 October 2026 at revision
`651d843ad6696989a612886e867c7a4b7140dfb6`. Features described below require a
source checkout or internal build unless the deployed manifest records them.
The separate GitHub Pages tournament viewer displays saved R11 results.

As of 2 December 2026, [draft PR #175](https://github.com/LucasKazaki/lapsim/pull/175)
proposes an opt-in standing-start finish configuration for the synthetic stadium
fixture. It is not merged and does not establish a completed, matched skidpad
torque-control tournament. The R11 archive is historical; a new replay requires
an eligible closed-loop simulation comparison with the same course, vehicle,
driver and test conditions, varying only the torque-control strategy.

The browser runs the existing Python physics in a module worker. It loads the
pinned scientific runtime on first use, needs an internet connection, and keeps
run inputs/results on the visitor's device. Completed runs can be compared and
downloaded as replayable JSON. See the [browser guide](docs/web_simulator.md) for
supported inputs, limitations, build steps, and verification evidence.

**Torque review** opens a separate ENME408 bench-replay viewer: load a local
receipt, inspect proposed wheel-slot commands and fault/recovery transitions,
and trace the recorded source hashes. A standalone HTML export embeds the
synthetic demo for sharing. See [the review instructions](docs/web_simulator.md#enme408-torque-review).
This view displays host-reference evidence; it has no live command transport.

## Basic dynamics: synthetic bicycle

Choose **Basic dynamics · bicycle** in the desktop header, or **Basic dynamics**
in the browser navigation. New basic sessions select `dynamic_bicycle_v1` with
the separate `synthetic_bicycle_v1` parameter profile. Longitudinal/lateral
velocity and yaw evolve with tire forces; the lap solver and existing saved
runs keep their original physics. This first mode uses a prescribed rear-axle
contact-force input (`none_prescribed_force`), with no torque controller,
wheel angular dynamics or battery model. Independent wheel allocation belongs
to the separate four-wheel plant.

From an installed source checkout:

```powershell
python -m lapsim.ui.basic_dynamics
python -m lapsim.experiments.basic_dynamics --output bicycle-run.json
python -m lapsim.experiments.basic_dynamics --replay bicycle-run.json
```

Desktop JSON save/load verifies numerical replay before displaying an imported
result. Browser JSON and CSV exports contain calculated samples; the
JSON replays through the command above. Model parameters, SI units, solver,
source revision, clock periods and validity assumptions are inspectable in
each record. See the [equations and acceptance contract](docs/dynamic_bicycle_contract.md).

## Constrained rear-drive control study

Open **Four-wheel lab → Controlled A/B study** on desktop, or **Torque control**
in a locally built browser edition. Both strategies use the same simulation
inputs and run the controller, constrained actuator, and four-wheel plant.
Compare speed, slip, energy, proposed, guarded, limited, and achieved torque,
contact forces, and faults. Save and reopen the JSON record to verify replay. The
independent rear-actuator topology and all parameters are synthetic assumptions.
Both strategies can produce identical results under nominal launch conditions.

```text
python -m lapsim.experiments.control_study --case split_grip --output comparison.json
python -m lapsim.experiments.control_study --replay comparison.json
```

Python is the default UI backend. Optional host C and generic QEMU
STM32F405 firmware use explicit command-line backends against the same PC plant.
They never silently fall back to Python. See the [control lab guide](docs/closed_loop_lab.md)
for commands, source identities, physics/transport contracts and the separate
limits of host execution, emulation and physical testing.

## Optional native suspension study

A separate headless CPU Chrono::Vehicle study provides synthetic double-wishbone
suspension, dynamic contact loads and a bounded rear-driveshaft baseline.
Its passenger-size upstream fixture is explicitly separate from the Formula SAE
team profile. It uses an isolated native environment and saves checked replay
records; ordinary desktop, browser and fast-model startup remain available.
Read a supplied result without the native engine using
`python -m lapsim.experiments.suspension_study --inspect saved-study.json`.
Follow the [installation, commands and validity limits](docs/chrono_suspension_study.md).

## Component materials study

Open **Four-wheel lab → Component materials** on desktop. Compare two versioned
synthetic isotropic material cards under identical bending/torsion loads. Edit
tube geometry, inspect deflection/twist, component stiffness, stress, uncertainty
bounds and recalculated mass/inertia; save and reopen a checked JSON comparison.
An edited B geometry is a manual change, not an optimized design. This standalone
component study has no chassis, joint or vehicle coupling and no browser UI.

```text
python -m lapsim.experiments.component_study --output component.json
python -m lapsim.experiments.component_study --replay component.json
```

See the [component study guide](docs/component_study.md) for equations, assumptions,
optional CalculiX refinement results and tool selection.

## Build the Windows app for internal review

The build produces **`LapSim-Windows-x64.zip`**. Building this archive does not
publish a GitHub Release. When supplied as a reviewed internal package, extract
it and double-click **`LapSim.exe`** on Windows x64; recipients do not need Python.
The single-file executable includes the runtime and mandatory course data.
The ZIP also includes offline documentation, the expandable simulator map,
source snapshot, and test evidence. Click **Simulator map** in the desktop
header to open a durable offline map with source references.

Start with the [team guide](docs/team_guide.md) for a repeatable synthetic demo,
units, saved evidence, and troubleshooting. See [release instructions](docs/release.md)
for rebuilding, frozen self-test options, and the unsigned-binary distribution
details. Source setup remains available below for developers.

## Interactive simulator map

The repository includes two synchronized views of the simulator:

- [Open the full interactive simulator map](docs/simulator_flowchart/index.html)
  from a local checkout. It supports pan, wheel/pinch zoom, draggable nodes,
  search, source links, and progressive expansion from the single `LapSim
  simulator` node to equation-level details.
- [Read the map controls and maintenance guide](docs/simulator_flowchart/README.md).

GitHub renders this compact overview directly. The interactive map expands every
branch further and labels implemented, optional, experimental, assumption,
limitation, and future nodes.

```mermaid
flowchart LR
    ROOT["LapSim simulator"]
    ROOT --> ENTRY["Entry points & orchestration"]
    ROOT --> INPUTS["Inputs, config & provenance"]
    ROOT --> LAP["Distance-domain lap pipeline"]
    ROOT --> CELL["Vehicle.update_state · one cell"]
    ROOT --> COMPONENTS["Vehicle component physics"]
    ROOT --> RACING["Optional racing-line & local grip"]
    ROOT --> PLANAR["Separate four-wheel time-domain model"]
    ROOT --> OUTPUTS["Results, scoring & replay"]
    ROOT --> VALIDATION["Verification, evidence & limits"]

    ENTRY --> LAP
    INPUTS --> LAP
    LAP --> CELL
    CELL --> COMPONENTS
    RACING --> LAP
    PLANAR --> OUTPUTS
    LAP --> OUTPUTS
    OUTPUTS --> VALIDATION
```

## Documentation

- [Team guide](docs/team_guide.md): portable/source startup, a repeatable demo,
  configuration units, model boundaries, saved records, and troubleshooting.
- [Windows release](docs/release.md): single-file executable, distribution
  contents, build files, resource paths, and reproducible release acceptance.
- [Verification](docs/verification.md): test coverage, skipped-test interpretation,
  replay evidence, and packaged-app smoke checks.
- [Interactive simulator map](docs/simulator_flowchart/README.md): controls,
  equation-level coverage, model-status labels, and maintenance instructions.
- [Public documentation style](docs/public_copy_style.md): wording, evidence,
  navigation, and accessibility standards for public material.
- [Engineering handoff](docs/engineering_handoff.md): the complete software,
  math, GUI, data, verification, and model-limit walkthrough for a new lead.
- [Engineering handoff PDF](output/pdf/LapSim_Engineering_Handoff.pdf): a
  previously formatted handoff report; consult the linked source document for
  current wording and status.
- [Architecture](docs/architecture.md): package boundaries, data flow, state,
  and parameter ownership.
- [Event simulation](docs/event_simulation.md): the shared profile/track API,
  points models, telemetry contract, and runnable analysis entry points.
- [Extending models](docs/extending_models.md): replace a component, add state,
  and run parameter sweeps.
- [Baseline parameters](docs/model_parameters.md): defaults and the power-flow
  convention.
- [Battery model](docs/battery_model.md): OCV lookup, SOC update, one-RC
  polarization, and voltage limits.
- [Battery voltage validation](docs/battery_voltage_validation.md):
  battery-only endurance fit and residuals.
- [One-RC battery validation](docs/battery_rc_validation.md): dynamic fit,
  chronological holdout, and transient plots.
- [First endurance-lap validation](docs/first_endurance_lap_validation.md):
  current-default recorded-control replay, graphs, and limitations.
- [Open-loop first-lap SOC validation](docs/first_lap_soc_validation.md):
  distance-indexed controls-plus-curvature replay and comparison with HVC SOC.
- [Endurance analysis](analysis/endurance/README.md): full-lap distance replay,
  drivetrain signals, acceleration, braking, and wheel slip.
- [Straight acceleration comparison](analysis/accel/README.md):
  corrected-IMU versus recorded-control replay on map-defined straights.
- [Endurance torque-profile optimizer](docs/endurance_optimizer.md): reusable
  track/vehicle architecture, Michigan 2026 scoring, sweeps, and limitations.
- [LapSim desktop app](docs/simulator_desktop.md): editable vehicle setup,
  top-down course navigation, optional path planning, driver playback, saved
  lap records, and comparison traces.
- [Versioned course bundles](docs/course_bundle_format.md): prepare coherent
  course CSVs, create portable revisions, import them in the desktop, and
  trace their source and solver geometry in saved runs. Schema v2 can also
  retain source-relative per-cell widths and their provenance.
- [Optional AI racer design and checks](docs/ai_racer_design.md): bounded path
  search, geometry assumptions, model comparison, and known limits.
- [Team demo brief](docs/team_demo_brief.md): a five-minute walkthrough,
  evidence to show, and measurements needed before car or course decisions.
- [Four-wheel dynamics](docs/four_wheel_dynamics.md): synthetic independent-wheel
  torque-allocation experiment, wind and local road grip, equations, and limits.
- [Source-backed vehicle profiles](docs/source_vehicle_profiles.md): local
  engineering registry, profile adapter, provenance, and headless commands.

## LapSim desktop app

Install **64-bit Python 3.11 or newer** with Tkinter. From this checkout, one
command creates/checks a project-local environment, verifies offline bicycle
and controller replay, checks the desktop and launches it:

```powershell
python scripts/bootstrap.py --launch
```

Use the script's absolute path from another working directory. Initial setup
may need internet; after setup, this read-only check works offline:

```powershell
python scripts/bootstrap.py --check --desktop
```

See [setup and package diagnostics](docs/setup.md) for environment recovery,
development dependencies and verified wheel/source-distribution execution.

Run the complete repository checks with
`.venv\Scripts\python.exe scripts\check_all.py`. It runs each test module in
a fresh process and writes the aggregate report to `work/test-results.xml`.
Install test tools with `python scripts/bootstrap.py --dev` first. See [verification](docs/verification.md) to save the
full log and interpret skips. The older PowerShell checker also remains available.

The launcher checks Python, Tk, app imports, and the bundled course before
opening a console-free window. A later startup error is shown in a message box
and saved under `%LOCALAPPDATA%\LapSim\logs\desktop_startup.log`. This launcher
uses the source checkout. The separate portable `LapSim.exe` bundles its runtime
and read-only resources; see the [release guide](docs/release.md). The app defaults
to the fused team endurance course and has an explicit **Course** menu for
synthetic rounded-rectangle and FSAE-style practice courses. **Import course…**
adds a validated, versioned course prepared from a coherent CSV and preserves
it in the local course catalog across launches; see the
[course-bundle guide](docs/course_bundle_format.md). A schema-v2 bundle can
retain one left and right width per original source cell, a geometry hash,
and separate width provenance. Those values are source-relative normal offsets;
the optional AI planner still uses the editable uniform assumed width because
it smooths and resamples the reference path and has no verified transformation
of the source widths into that new frame. The desktop offers editable 2026
Prius LE benchmark inputs, saved local car profiles, source-backed TREV5
working scenarios when the external
data package is present, and a two-car lap comparison with one feasible
rolling-start speed for both cars. The **Four-wheel lab**
opens a separate top-down torque-allocation comparison with individual wheel
slip and force displays. It exposes world-frame wind, air density, drag area,
base grip, and an optional fixed low-grip rectangle for paired sensitivity
studies. After restarting, choose **Four-wheel lab → Open saved A/B… → Latest**
and **Verify and plot** to replay both paths and compare their final yaw
rates. To reopen a different local comparison, pick it in **Recent…**,
press **Use ID**, then **Verify and plot**. Open **Wheel forces** and move the slider to inspect signed tire
forces and grip at each recorded interval start. Switch to **Grip map**
to see which tires are inside the patch at that same instant. Use
**Next change** or **Previous change** to jump to the samples where
grip changed and see which tires gained or lost grip.
See [saved comparisons](docs/four_wheel_dynamics.md#reopen-a-saved-comparison)
for file selection, units and assumptions.

Completed and interrupted lap runs save local JSON records of inputs
and telemetry. The lap desktop also has an **Assumed road grip** input, default
100%, that uniformly scales the selected tire model's lateral and longitudinal
force capacities for a sensitivity run. It applies to centerline, AI, and
two-car comparisons and is saved with each run for replay. It is an assumed
uniform multiplier, not a measured wet/dry or local-surface model. Changing
run inputs clears the previous displayed result and playback. The editable
**Cell size (max)** sits beside Run, defaults to 1 m, and limits generated
simulation cells in centerline, car-comparison, and optional AI runs. A smaller value uses more
cells and can take longer. The field previews the centerline solver-cell count
or an invalid-size hint before a run; AI mode labels its separate grid as
variable until planning. The recorded solver grid shows actual
lengths.
The fused course is resampled to that step; synthetic and imported coherent
courses retain their exact source arc cells when the request is at least as
large as their longest cell. For a finer request, the desktop strictly validates the source's
station, x/y, and constant-curvature geometry, then subdivides each source
cell into analytic straight or circular subarcs. Every original station and
endpoint remains on the solver grid. A 5,000-cell guard counts the resulting
subdivisions. This is a check of the numerical solver representation, not a
survey or evidence of measured course boundaries.
AI mode independently rebuilds its processed baseline and offset paths until
their generated cells meet the same requested maximum, or reports its 5,000
point compute limit. Coherent source arcs can remain finer than the request.
The separate WIP pose preview reads the same maximum when it starts and
freezes its own coherent synthetic grid. A request finer than the 0.5 m
source analytically subdivides it; a coarser request retains the finer
source. The preview labels the requested maximum and effective cell count,
and rejects requests beyond its 5,000-cell UI cap.
To inspect a lap as the solver calculates it, choose **Centerline (default)**
and **Step lap**. Driver view holds the first completed cell. Use **Next cell**
to inspect the next speed, force and power readings, **Resume lap** to finish
and save, or **Stop lap** to end the run without a partial save. The ordinary
Run button still calculates the whole lap in one go. While paused, the fixed
course overview shows your current cell, map coordinates, heading arrow,
speed and signed battery power alongside the rotating local view.

The fixed **Calculate** strip labels its **Calculation progress** bar and
animates it during planning. During speed preparation it shows the measured
fraction of local corner-limit cells, then names the current cyclic braking
pass and processed cells while convergence remains uncertain. AI speed-seam
probes and the transition to the final lap are labeled without inventing a
percentage. During a recorded lap it shows the accepted-cell fraction of
that model pass. No
phase fraction implies an overall completion percentage or ETA for multi-pass
AI work.
See the [desktop guide](docs/simulator_desktop.md) for data and model limits.

For Python studies, `PathConstraintSolver.solve`, `prepare_one_lap_constraints`,
`run_one_lap`, and `run_speed_periodic_lap` accept an optional
`cell_road_grip_multiplier` tuple with one **absolute**, finite, positive tire
grip multiplier per solver cell. The same cell value is used for its corner
limit, braking-envelope calculation, and distance-cell force update; the
vehicle's configured grip is restored afterward. An omitted schedule keeps
the original uniform calculation. This API input is a numerical road-grip
sensitivity, distinct from the desktop's uniform percentage control and the
four-wheel preview's separate pose model. A completed scheduled API lap can
now be captured in a v2 lap record and checked by `replay_lap_record`, which
reapplies its exact saved per-cell values and compares grip telemetry. The
desktop's ordinary centerline and two-car comparison still use only uniform
grip. Experimental AI mode can instead use one editable, assumed world-fixed
low-grip rectangle on a coherent closed course. Each trial maps nominal wheel
contacts along its own curvature-integrated path to a scalar grip schedule;
one touched wheel lowers the whole solver cell's tire capacity. The top-down
map outlines the rectangle, and each saved AI trial retains and replays its
own schedule. In this optional patch mode, a bounded second proposal can try
one smooth grip-aware detour around contacts on the processed centerline. It
screens up to 12 constructed geometries, times at most one extra detour with
the full lap model, and still selects a path only after the modeled-path audit
and the same gain threshold. This is a conservative sensitivity model, not
measured grip, independent-wheel road forces, or a closed-loop driver.
The programmatic multi-patch mapper rejects rectangles that overlap or share
an edge: inclusive first-match road queries and minimum-per-cell mapping
would otherwise disagree. The desktop still offers just one rectangle.

The **Driving path** control defaults to the ordinary centerline solver and
does no path optimization. Its optional **AI racing line (experimental)** mode
uses an assumed track half-width, vehicle width, and margin to propose one
smooth line and compare it with a geometric centerline using the same car and
physics solver. The baseline (strength 0), full offset (1), and
half offset (0.5) are checked first. A failed candidate clearance audit
skips its physics pass when the geometric baseline is valid. If all three
paths have eligible audits and times,
and half beats both endpoints by more than 0.05 s, a convex quadratic through
those times chooses the nearest safeguarded fourth strength from 0.25, 0.375,
0.625, 0.75, or 0.875. If full offset fails its path audit but eligible half
offset clearly beats the baseline, a short geometry-only search tries a stronger
fourth offset with at least 0.02 m of certified scalar clearance. In other
cases the fourth strength is 0.75. Each path admitted to physics receives one
dry speed-seam pass and one recorded pass, for at most eight lap-model passes
across four paths in uniform-grip mode. With one assumed low-grip rectangle,
the planner may also test one grip-aware detour, raising the cap to ten passes
across five paths. A
completed lap is eligible for a path comparison only when its start
and finish speeds agree within 0.005 m/s and its integrated prescribed-curvature
path passes the declared clearance and position-closure checks. The audit
evaluates four positions per modeled cell plus every source corridor-cell
boundary and midpoint, then bounds lateral clearance between evaluations and
subdivides close intervals. An unresolved interval is ineligible. A shared
boundary uses the narrower adjacent width, including at the closed seam.
Allowable scalar corridor excess is 1e-8 m and the worst integrated-path, saved-path, and reference seam gap must be
at most 0.01 m. The certificate covers this continuous *normal-coordinate*
inequality under the supplied width model. It does not certify the swept
vehicle body, world-frame containment, or surveyed cone clearance.
For eligible paths, the app selects a candidate only when its gain over the
geometric baseline is strictly greater than 0.05 s. A smaller positive gain
is an unresolved numerical tie; the 0.05 s margin is a provisional selection
heuristic, not a proven error bound.

For two eligible completed paths, **Check finer grid (optional)** reruns those
same paths with the same frozen car and driver request on a finer grid. In an
assumed rectangular-patch trial, it remaps that same world-fixed rectangle
independently onto each refined path, retaining each original path's modeled
entry heading. It reports the original and refined candidate-minus-centerline
differences, sign, and whether that fixed pair crosses the 0.05 s selection
threshold. Other AI trials are not rerun, so an unchanged threshold does not
confirm the best-trial ordering. If either the sign or the
provisional 0.05 s selection-margin crossing changes in a completed check,
the main AI headline and status say **grid-sensitive; ranking unresolved**.
The path-comparison and saved-evidence windows, including already-open ones,
and ordinary AI replay context show the same caveat. The original-grid path
and numbers remain displayed, and saved records stay available; the check does
not reselect or rewrite them. A later completed stable check clears the caveat;
a failed retry does not resolve it. Older popups retain their caveat beside
frozen numbers after input changes. This on-demand fixed-path numerical
sensitivity check is limited to 5,000 cells per path; it does not re-audit
clearance, establish convergence, or validate the assumed road. The API's separate explicit
per-cell grip-tuple mode still repeats each original cell's value over its
subdivisions; that mode does not remap a world-fixed patch. The two road-input
modes cannot be combined in one check.
While the grid-sensitive warning is active, the WIP selected-path pose preview
cannot start another run. An already displayed selected-path synthetic trace
remains inspectable with an original-grid uncertainty label.

The detour uses a periodic, C2-smooth lateral shift with finite lead-in and
lead-out shoulders. A cheap reduction in wheel-contact low-grip exposure
chooses which candidate receives the extra model trial; reduced exposure alone
is not an improved lap time. The original minimum-curvature proposal remains
independent of grip. Detours remain subject to the same declared scalar
corridor, path geometry, speed-seam, and full-model timing gates. There is no
learned policy or swept-body/cone-clearance certificate.

An end-to-end desktop regression exercises a partial source-backed TREV
working profile when its local source bundle is available and a locally
saved Prius setup through the optional AI
worker, exact-path run record, Driver view, and recorded-control replay. It
checks software wiring and reproducibility on an analytic course, not measured
car performance.

The optional **Synthetic loop · AI demo** course is a 195.398224 m rounded rectangle:
two 40 m and two 20 m straights joined by four 12 m radius quarter-circle
arcs, stored in 0.5 m source cells. Its default AI inputs are an *assumed*
±3 m corridor, 1.8 m vehicle width, and 0.2 m safety margin. With the Prius
benchmark at model torque fraction 0.8 (enter 80 in the desktop's percent box),
assumed road grip 100%, and **Cell size (max)** initially at **1 m**, a current
speed-periodic model run gave
**17.009011 s** on the eligible geometric baseline, **15.731759 s** on an
eligible half-offset path, and **14.637831 s** on the selected 0.975-offset
path. The full-offset path failed clearance at an evaluated point by **0.002672 m**
and was skipped before the lap calculation; it has no modeled time or replay.
The fourth path passed its continuous scalar audit with a conservative
0.044544 m lower bound on modeled clearance and had a **2.371180 s** lead under
the 0.05 s rule. This is a synthetic software
demonstration, not a surveyed Formula SAE course or a validated team-car gain.

**Synthetic FSAE-style · practice** is a separate 817.079633 m analytic lap
inspired by the [2027 Formula SAE endurance layout guidance](https://www.fsaeonline.com/cdsweb/gen/DownloadDocument.aspx?DocumentID=da79bcb4-0935-4f7b-83d7-0dbb8ce68d38).
It repeats 60 m and 45 m straights with alternating 15 m radius bends, and
its exact straight/circular-arc source geometry closes without map correction.
The starting ±3 m AI half-width is an editable assumption. It has no surveyed
cones, measured boundaries, passing zones, or official event layout, and its
computed times are not competition predictions. The fused team recording
remains the startup course and **Centerline** remains the default driving path.
With the built-in Prius, 80% torque request, and **Cell size (max)** initially at 1 m
on this analytic course, the optional AI comparison selected the full-offset
path at **60.038711 s** against its eligible processed baseline at
**60.362615 s**. The **0.323904 s** modeled
lead is a software scenario result under the assumed corridor.

The default recorded course has no surveyed widths, and its x/y map does not agree
with its stored solver curvature. The Analysis tab reports 3.657937 rad of
prescribed turn versus 6.283185 rad of map winding, up to 0.235787 m
disagreement between individual solver arc-chord lengths and plotted map-chord lengths,
and a 542.633 m closure gap when the stored curvature is integrated from the
first map-chord heading.
The AI processed geometric baseline also has a 0.750897 m integrated closure
gap because its polygon chords and constant-curvature arcs disagree. On the
shipped course with an assumed ±2 m corridor, 1.78308 m car width, and 0.3 m
margin, completed Prius baseline and
offset laps currently fail the path audit; displayed starred times
are diagnostic only, the time difference is blank, and there is no selected
AI winner. Ordinary centerline remains the default driving mode; the new exit-force check also applies to its physics. AI-mode eligible times,
when available on a coherent course, should be compared only with the AI-mode
geometric baseline, not the ordinary centerline lap. The **Driver view** shows accepted solver-step progress on a reference
path, then plays back numeric telemetry against the exact solver-grid x/y saved with that run. Cell model boxes show each accepted cell's torque and brake requests, achieved forces, acceleration, signed battery power, and next-entry speed ceiling. This applies to ordinary centerline and car-comparison runs as well as AI paths; the separate top-down course plot continues to show the source map. The displayed position and map heading are not an integrated vehicle pose, and the fused course's x/y still disagrees with its physics curvature. Its **Replay
lap** menu switches between A and B after a two-car comparison, or among
the completed AI trials after an AI run, without running physics again.
A geometry-rejected trial has no replay. Each completed AI trial has a
content-identified local run record with its own telemetry and exact solver
geometry. The primary record links to the other trial IDs; its own selected
trial is identified as `selected_result`. Diagnostic runs remain available
for inspection but must not be ranked. Records identify the selected source
course by ID; AI metadata also marks a synthetic course explicitly and records
the fourth-strength policy and every tested `candidate_trials[].strategy` and
nullable `offset_strength`. A `grip_detour` trial has no line-strength scalar;
read its strategy, path audit, and modeled time. The fourth offset does not
always use 0.75.
Candidate-only displays with a failed baseline are marked diagnostic. The
**Saved run details** button opens the record IDs and local JSON paths for the
currently displayed lap or car comparison and follows available AI trial links.
It labels source course, boundary status, solver path, and diagnostic ranking;
this is an evidence viewer for saved model outputs.

To check a completed **Centerline** lap after restarting, open **Saved run details**
and choose **Save receipt…** before changing the inputs. Choose an unused filename
on a local drive that supports hard links. Keep both files private. The receipt
contains the original lap’s local path, ID, size and SHA-256.

If you close during a single Centerline lap and choose to finish and save,
LapSim offers to save the original receipt once the lap is complete.
Choose **Yes** and select a new local filename. This private receipt stays
saved even if you later cancel a Garage, setup or Four-wheel review.
**No** continues closing without a receipt. You cannot export that original
receipt after exit. **Cancel**, cancelling the file picker or an export
error keeps the completed result open. Use **Saved run details → Save receipt…**
to try again without rerunning the lap.

- If the lap is still in your run directory, choose **Verify saved lap…**
  and select the receipt.
- If you moved or renamed the lap, choose **Verify moved lap…**. Browse for the
  original receipt and the saved lap JSON separately, or paste both full paths.
  Choose **Verify**. The receipt must describe an absolute Windows drive or
  POSIX path ending in the original run ID and `.json`. LapSim checks that name
  without opening the recorded path. The directory’s origin cannot be verified.

Keep the original receipt from a trusted source. Verification checks the exact
lap bytes against its size, SHA-256 and run ID, then replays the recorded
controls. It leaves your current results and inputs in place. **Replay passed**
means the recorded commands reproduced the checked metrics within tolerance.
The status shows sample and metric counts, then compares the saved and current
source commit, worktree state, Python, platform and dependencies.

- **Different** lists fields with known, unequal values.
- **Uncommitted** identifies which worktree had local edits.
- **Unknown** marks missing or unusable information. For example, if the
  recorded operating system differs and its release is missing, the status
  reads **Different — platform · Unknown — other platform details**.

These comparisons describe the recorded environments. They cannot confirm who
created the files.

If **Replay failed** appears, keep both originals. A missing or changed file
calls for the original receipt and its matching lap. If the lap data cannot
be validated, get a fresh pair from the source. A newer format declaration
alone does not validate the record. If the lap is v1, choose a completed v2
lap. If LapSim does not recognize a model, try the version that saved it.

A saved lap that did not finish needs a completed run. If the replay itself
could not finish, check the model and settings before retrying. If the results
differ, at least one checked output exceeded its tolerance. Investigate that
difference before using the lap.

If you delete a saved car selected for comparison, each affected slot shows
**Choose car again**. Select a replacement in that slot before running the
comparison. The other car stays selected. Saving an edited copy in the Garage
does not select it for comparison.

If a selected car changes or disappears outside this window, **Run comparison**
stops before calculating. Choose **Review saved cars**, review the changes,
then select a car again in each affected slot. A new car with the same name
has a different ID. You can still compare two built-in cars if the Garage
file is unreadable.

For two laps from **Run comparison**, choose **Open comparison…**.
A newly opened window fills in the current pair. Use **Copy IDs** to keep
the two IDs in order. After restarting, browse for both local saved JSON
files or paste their full IDs, then choose **Verify both**. The report
shows each numerical replay, B minus A and any source or runtime differences.
It checks compatibility of the two selected records. Keep their original
order if you want to reproduce the sign of the difference. Use two current
saves or two early v2 saves from before road grip was recorded.
See [Reopen a comparison](docs/simulator_desktop.md#reopen-a-comparison).

Completed v2 lap records
can be checked on demand with the programmatic `replay_lap_record()` API: it
reruns their recorded cell controls on the saved solver grid and reports
numerical agreement. The lap model also checks both requested and achieved
curvature against the prescribed cell curvature within a default 1e-9 1/m
tolerance before accepting a cell. This does not verify the plotted x/y path
or cone clearance. **Timed sessions · WIP** includes a bounded synthetic
pose-preview experiment, while an interactive full session, ghost, complete
capture, and comparison report remain unavailable.

The optional pose preview uses `optimization/pose_driver.py` and the separate
time-domain four-wheel model. A rear-axle pure-pursuit controller steers toward
a lookahead point on the coherent synthetic loop. Its speed controller samples
future path curvature and declared road grip, then reduces the speed target
early enough to request braking before an assumed low-grip bend. Preview
distance and sample count, control steps, and integration work are bounded;
the ±3 m corridor is assumed. In **Timed sessions · WIP**, choose **Uniform
base grip (1.0×)** or **Assumed bend patch (0.3×)** before running. The optional
patch occupies synthetic world x 36–55 m and y −3–16 m, and is not measured
road data. **Initial lateral offset (m)** starts the synthetic car to the
left (positive) or right (negative) of the path; zero is the default. Its
nominal accepted range is ±1.9 m under the assumed width, but a start near
that limit can fail the actual sampled footprint check on a curved road.
Near the assumed corridor edge, a separate speed rule lowers the bend/grip
target using sampled body-corner slack and outward motion. This is a
conservative synthetic response, not a clearance guarantee. The preview's
default target is **80 m of progress**, not a complete lap.
After an eligible faster AI path is selected on the synthetic demo course,
**Preview selected AI path (80 m)** becomes available in the WIP tab. It
uses the same separate synthetic car and bounded pose controller with an
explicit sampled-polyline reference mode; its time cannot be compared as a
Prius or TREV engineering lap. Diagnostic or unranked AI paths cannot unlock
that button. The ordinary synthetic centerline pose preview stays available.
Driver view shows its actual simulated planar x/y and heading during
calculation and can replay it, labeled
**synthetic four-wheel pose experiment**. Its elapsed time is a pose-model
duration, not the engineering
lap time shown by the default solver. The run retains issued controls and
states in memory for `replay_pose_driver()` to check numerical agreement at
declared state tolerances, as well as recorded pose samples and stop status.
During replay, Driver view holds each recorded control over its interval and
shows grip from the latest recorded **sample**, including the terminal pose
sample. This display adds no physics evaluation.

If the run stops with `road_domain_invalid`, its local-grip number can be the
base-road diagnostic fallback outside the declared road domain. The display
warns that this number is not valid road data.

The WIP tab can **Save last synthetic trace…** to a separate versioned JSON
file and **Load synthetic trace…** for checked Driver-view playback. The file
captures the exact synthetic course grid, reference-geometry mode, car, road, controller settings,
held controls, states, force evaluations, and sampled diagnostics. Capture and
load check model evaluations and recorded-control numerical replay. Saved
schema-v2 traces also check that the declared controller and settings issued
each saved command; older v1 traces retain dynamics replay without that
controller check. A zero-control stop has no controller decision to check.
Saved evaluation floats allow `1e-9` absolute or `1e-10` relative drift; discrete
fields and array shapes must match, while states use their separate replay
tolerances. Capture computes a content hash and load verifies it. Source and
runtime identity are included for reproducibility review.
An initial stop with no driven step can still be saved and loaded. This is a
short synthetic trace archive, not a full timed session or ghost comparison.
New pose traces use schema v2; older coherent-arc v1 traces remain loadable.
This preview uses the fixed 300 kg synthetic four-wheel car and does not use
the selected Prius/TREV profile or change the default centerline lap. The
speed planner is a bounded heuristic, not a tire-force feasibility proof.
It is not a validated team-car controller, surveyed-boundary check, saved
full session, or ghost comparison.

## Basic use

```python
from lapsim import (
    ConstantControlsProfile,
    Controls,
    SpatialTrack,
    simulate_acceleration,
)
from vehicle_model import Vehicle

track = SpatialTrack.from_cells(
    cell_length_m=(0.5,) * 150,
    curvature_per_m=(0.0,) * 150,
    closed=False,
)
profile = ConstantControlsProfile(
    Controls(motor_torque_request_nm=230.0)
)
result = simulate_acceleration(Vehicle(), track, profile)

print(result.estimated_points)
print(result.scoring_time_s)
print(result.telemetry["motor.speed_rpm"])
```

Swap in `simulate_skidpad` or `simulate_endurance` without changing the
profile, track, result, or telemetry concepts. The older speed-limit,
minimum-lap-time, and recorded-replay APIs remain available as lower-level
physics and validation tools.

Parameters live on the component that owns them:

```python
vehicle.drivetrain.motor.peak_power_w = 60_000.0
vehicle.drivetrain.inverter.efficiency = 0.96
vehicle.drivetrain.chain_drive.ratio = 4.1
vehicle.aero.frontal_area_m2 = 0.983996414
vehicle.aero.drag_coefficient = 1.6048838348
vehicle.aero.lift_coefficient = -2.4206997842
vehicle.validate()
```

The active-aero model has automatic straight-line deployment plus forced
positions for switching and fail-safe studies. The vehicle factory includes
the installed-system mass penalty:

```python
from vehicle_model import ActiveAero, Vehicle

vehicle = Vehicle.with_active_aero(
    active_aero_mass_penalty_lb=3.0,
    aero=ActiveAero(
        drag_reduction_fraction=0.30,
        downforce_reduction_fraction=0.30,
        straight_curvature_threshold_per_m=0.005,
    ),
)
vehicle.aero.set_deployment_mode("automatic")
# Alternatives: "low_drag" or "high_downforce".
```

To add a detailed model, supply an object implementing the corresponding
protocol in `vehicle_model.interfaces`. No solver changes are required while
the interface still describes the needed physics.

## Inferring delivered torque from an MF4 log

`scripts/infer_delivered_torque.py` decodes GNSS ground speed, fits a local
quadratic to calculate acceleration, and applies the inverse longitudinal
vehicle model:

```text
wheel force = effective mass * acceleration + drag + rolling resistance
motor torque = wheel force * tire radius / (ratio * differential efficiency)
```

Install the MF4 extra with Python 3.11-3.13, then supply the CAN database:

```powershell
python -m pip install -e ".[mf4]"
python scripts/infer_delivered_torque.py logs/6.24_accel.MF4 `
  --dbc path/to/can9-database.dbc `
  --feedback-dbc path/to/inverter.dbc `
  --hvc-dbc path/to/hvc.dbc `
  --start-s 1759.04515 --end-s 1763.04675 `
  --motor-power-limit-kw 70 `
  --output outputs/real_accel_validation/run13_inferred_torque.csv `
  --plot outputs/real_accel_validation/run13_inferred_torque.png `
  --motor-speed-derivative-plot `
    outputs/real_accel_validation/run13_motor_speed_derivative.png `
  --slip-comparison-plot `
    outputs/real_accel_validation/run13_slip_aware_torque_comparison.png
```

The CSV retains signed inverse-model torque and a propulsion-only version. A
negative signed value describes the wheel force required by the measured
deceleration; it is not proof that regenerative braking was active. It also
reports both wheel-equivalent torque reflected through the gear ratio and the
higher motor-shaft torque after correcting for post-motor differential loss.
The inference uses GNSS ground-speed acceleration and the simulator's no-slip
equivalent rotating mass. During wheelspin it does not include torque that goes
into accelerating the driven wheels relative to the vehicle, so it can
underestimate delivered motor torque.

When an HVC DBC is supplied, the slip-aware comparison also back-calculates
battery-terminal power from measured motor speed and inferred motor-shaft
torque. It divides motor mechanical power by the configured motor and inverter
efficiencies; differential loss is not applied again because it is already in
the motor-shaft torque inference. Measured battery power is calculated as
`HVC_Current_High_A * HVC_Batt_Voltage_V` so high-power operation does not
saturate the current measurement.

`SpeedLimitSolver` calculates unconstrained local speed ceilings, using the
vehicle's maximum speed wherever cornering does not impose a lower limit.
`LapTimeSolver` then performs the acceleration and braking passes from the
specified starting speed, integrates the resulting profile, and creates
telemetry.

## Distance-domain simulation

`Vehicle.update_state(controls, distance_step_m)` advances exactly one positive
spatial cell. It solves `v_next^2 = v^2 + 2*a*distance_step`, derives elapsed
time internally from cell-average speed, and passes that time to the battery,
drivetrain, brake, suspension, tire, and aero states. The tire model resolves
normal load, lateral force, drive/brake force, combined capacity, and slip at
each contact patch. Motor speed follows the average driven-tire surface speed,
and rotational inertia is retained as equivalent longitudinal mass.

Explicit control sequences can be run with the public `replay_controls()` API.
`RecordedLap` loads synchronized track and control data for validation.

Replay telemetry is a namespaced mapping populated by the vehicle and each
component:

```python
telemetry = replay_controls(vehicle, controls, distance_step_m=0.25)
speed_mps = telemetry["vehicle.speed_mps"]
traction_limited = telemetry["limits.traction_active"]
all_channels = telemetry.as_dict()
```

Higher-fidelity component models add signals through `update_telemetry()`;
the replay and recorder do not require a central schema change.

## First endurance-lap validation

The active distance-domain recorded-control workflow lives under
`analysis/endurance/`. Inspect its input options with:

```powershell
python analysis/endurance/analyze_endurance.py --help
```

With authorized lap, high-rate controls, corrected IMU and track inputs,
run `python analysis/endurance/analyze_endurance.py`. See
[the workflow guide](analysis/endurance/README.md) for the explicit scenario
assumptions and outputs under `analysis/endurance/output/`. This is a replay
and comparison workflow; it is not held-out vehicle validation. The older
[brake-free SOC report](docs/first_lap_soc_validation.md) is historical and its
producer is absent from this revision.

## Endurance torque optimization

The endurance solver optimizes a periodic normalized motor-torque request on
an injected spatial track, fresh vehicle factory, and scoring model. Run the
Michigan 2026 benchmark and its spatial-resolution verification with:

```powershell
$env:PYTHONPATH=(Resolve-Path src)
.\.venv\Scripts\python.exe scripts\optimize_mi6_endurance.py
.\.venv\Scripts\python.exe scripts\verify_endurance_profile.py
```

The implementation is grouped under `lapsim.courses`, `lapsim.solvers`,
`lapsim.events`, and `lapsim.optimization`. The root `lapsim` package is the
public import interface; Michigan data remains confined to scoring presets and
analysis inputs.

## 75 m acceleration simulation

Run the standing-start, full-torque acceleration model in 0.5 m spatial
segments and export its complete telemetry, metrics, and dashboard with:

```powershell
.\.venv\Scripts\python.exe scripts\simulate_75m_acceleration.py
```

Use `--distance-m`, `--segment-length-m`, and `--output-dir` to change the
experiment without editing the script.

## Portable controller source

The ENME408 Python/C controller is under `controller/`, with
original Git-blob hashes and immutable historical receipts. Follow
[the one-repository controller commands](docs/controller_source.md) to verify
the source import, run reference tests and execute the five-owner native C
replay. This host replay is separate from a closed-loop plant or STM32 target.
