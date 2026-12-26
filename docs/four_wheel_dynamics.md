# Four-wheel dynamics experiment

The desktop **Four-wheel lab** is a small, synthetic torque-allocation model
based on the independent-wheel force balances in the supplied ENME408 EV
simulation and torque-control research report (Report I), sections 5–9.
Wind and flat-road grip inputs follow the separate *Aerodynamics, CFD, Track
Conditions, and Secondary Effects* report (Report II), sections 3, 7, 8, and
12. Both reports are design and audit sources; their example values are not
measured vehicle data. This module is separate from the prescribed-course
endurance solver.

For vertical suspension/contact dynamics, the separate optional
[native suspension study](chrono_suspension_study.md) uses one CPU Chrono
plant. Its explicitly synthetic passenger-size profile, clocks and actuation
are independent of this fast planar plant; the two models do not share state
or add forces to each other.

## States and axes

The ten states are world position `X,Y`, counterclockwise heading `ψ`, body
forward and left velocity `u,v`, counterclockwise yaw rate `r`, and four wheel
angular speeds in front-left, front-right, rear-left, rear-right order. Body
`+x` is forward; body `+y` is left. At wheel position `(xᵢ,yᵢ)`, the body-frame
contact velocity is `(u−r yᵢ, v+r xᵢ)`. It is rotated through the commanded
steering angle to find the longitudinal and lateral velocity in the wheel
frame. Wheel-frame tire forces are rotated back to body axes before summing:

```text
m (du/dt − r v) = Σ Fx,tire,body + Fx,external + Fx,aero
m (dv/dt + r u) = Σ Fy,tire,body + Fy,external + Fy,aero
Iz dr/dt          = Σ (xᵢ Fy,body − yᵢ Fx,body) + Mz,external
Jᵢ dωᵢ/dt        = Tdrive,ᵢ − Tbrake,ᵢ − R Fx,wheel,ᵢ
```

The tire law uses a regularized longitudinal slip ratio and lateral slip
angle. Linear small-slip forces are scaled together when their combined
magnitude exceeds `μ Fz`. The default `Fz` comes from static axle loads;
callers may supply per-wheel loads, including zero for a wheel out of
contact. The current law is for forward driving; reverse behavior is
qualitative and has not been validated. Wheel inertia is integrated in four
separate states, so it is not also added to vehicle mass.

The model integrates with fourth-order Runge–Kutta. Its internal step limit
is derived from the fastest linearized wheel-slip mode, even when the user
chooses a coarser output interval. A time-step comparison and a low-speed
stiffness regression are included in the focused checks. The lab's default
one-second, one-degree-steer maneuver is intentionally short: a long open-loop
steering command can spin the synthetic car and is not a driver controller.

## Wind and road conditions

`PlanarEnvironment` supplies constant world-frame wind components, air
density, a drag area `CdA`, and a `PlanarRoad`. The default `drag_area_m2=0`
disables aerodynamic force exactly; wind defaults to zero. For heading `ψ`,
world ground velocity `vG`, world wind `w`, and body rotation `R(ψ)`, the model
uses

```text
Ubody = R(ψ)^T (vG − w) = (u, v) − R(ψ)^T w
Faero,body = −0.5 ρ CdA |Ubody| Ubody
Paero,vehicle = Faero,body · (u, v)
```

The last line uses **ground velocity**, because it is power delivered to the
vehicle. It need not equal aerodynamic force dotted with air-relative
velocity in wind. This drag force acts at the center of gravity; the current
model has no aerodynamic yaw or pitch moment, downforce, ride-height map, or
measured crosswind coefficient. Density does not scale electric-motor torque.
The main prescribed-course lap solver still uses its separate scalar aero
model and is not changed by these lab inputs.

At each force evaluation, including intermediate Runge–Kutta stages, wheel
`i` queries a fixed road at its **world** contact-center position:

```text
pwheel,i = (X, Y) + R(ψ) (xᵢ, yᵢ)
|Ftire,i| ≤ μbase × road_multiplier(pwheel,i) × Fz,i
```

`PlanarRoad` defaults to uniform reference pavement. Optional
`RectangularGripPatch` entries are axis-aligned in world coordinates and
return a material ID and peak-friction multiplier; the first matching patch
owns a shared boundary. A patch changes the combined tire force cap only,
not the tire stiffness, contact geometry, or normal load. It represents a
synthetic sensitivity case, not a measured wet-tire law. The flat road has
no height, slope, banking, roughness, vertical contact dynamics, or suspension
motion.

`RoadDomain` can bound where the assumed road data apply. An out-of-domain
query is marked invalid and uses base pavement grip solely so the trajectory
can be inspected. `run_planar_dynamics(..., environment=...)` returns
`PlanarRun.road_valid=False` if **any** accepted, final, or intermediate
force query left that domain. `invalid_road_queries` counts wheel-query calls,
not seconds outside the domain. `step_planar_dynamics(...)` raises
`ValueError` instead of returning an unmarked state; `PlanarSimulator.step`
retains cumulative status on its wrapper. Runs with invalid road queries are
diagnostic; they must not enter an unqualified A/B ranking. Force evaluations
and road queries are pure and deterministic, so numerical substeps do not
alter the environment.

## Reading the result

Both scenarios start from the same state and car parameters. The default A
and B examples request 240 Nm in total at the two rear wheels, allocated
120/120 and 110/130 Nm respectively. Equal total torque can be required so
the comparison isolates the left/right allocation. Wheel torque requests are
not clipped by a motor, battery, traction controller, or brake actuator.

The path and yaw plots use the same time axis as the four slip traces. The
time cursor selects an instantaneous car state and displays the matching
wheel slip, local longitudinal force, and normal load. The run also exposes
an instantaneous mechanical-power residual to catch sign or force-balance
mistakes. Its external-power term includes wind-aware aerodynamic work once.
A small equation residual alone does not validate the tire law. Paired A/B
comparisons should use the same environment and initial state.

## Check a saved pair

The four-wheel lab starts with its own synthetic vehicle and road. Switching
the lap profile or course does not apply that car or track to this lab.
**Compare A and B** saves the inputs used at the start of the calculation.
If you change them, **Inputs changed** marks the plots as belonging to the
saved comparison. Revert the inputs or compare again to clear the notice.
A failed edit leaves the old pair available for inspection.

**Cancel** is available during calculation and the independent numerical
check. Progress counts completed control intervals, including all their
integration steps. Cancellation is checked between intervals and again
after writing, closing and checking a temporary file. The final decision
is shared with the Cancel button. If cancellation wins, the previous
record and plots remain available. If saving wins, wait for the actual
save result even if you clicked just as the button changed. Publication
atomically replaces the ordinary record or creates a new, exclusive
filename for an edited copy. A save error is reported separately.

For example, set duration to 0.2 s, mass to 320 kg and wind X to `-5` m/s.
Enable the low-grip rectangle, set X from `-1` to 1 m and Y from `-1` to 0 m,
and keep the 0.6 multiplier. At time zero both cars have 17 m/s air speed.
The right tires start on the patch. Inspect the four grip labels, then move
the cursor to see the tires leave the patch.

## Keep a setup for later

Choose **Save draft** below **Compare A and B** to save a copy and keep
editing. The same choice appears when you close a lab with unsaved edits.
Each save records the 35 inputs in a new file under the per-user
`LapSim/dynamics_drafts` folder. It preserves
the exact text, including incomplete values, and both checkboxes. No
trajectory is computed. Drafts are separate from `dynamics_runs`.
**Discard** drops only the unsaved changes. **Cancel** keeps the lab open.

Open **Drafts…** and select a snapshot to preview its settings. The preview
quotes text exactly as entered, escapes special characters, and shows
checkboxes as On or Off. **Cancel** leaves the current lab alone.
**Resume in new lab** rechecks the selected file and opens the previewed
settings in a separate window. A damaged or changed file cannot silently
replace the previewed settings. The filename and
content checksum help detect damaged files. A copied source ID is a lineage
label, not authentication. Use **Open saved A/B…** to verify a result.
A draft write or readback error keeps the form open. Check the draft folder
before retrying if the error says the file was already written.

## Reopen a saved comparison

Run **Compare A and B** and let the lab finish saving. Reopen **Four-wheel lab**
after a restart, choose **Open saved A/B…** and select **Latest** by file
modification time. For an earlier comparison, choose **Recent…**. Pick a
file from the 50 most recently modified local saves and press **Use ID**.
The list shows filenames and dates. A file can appear even if it is
damaged. Selection fills in the ID and leaves the plots in place.
**Cancel** keeps your existing entry. For older files, use **Browse…** in
the local dynamics folder or enter the full 64-character run ID.
Select **Verify and plot**. The lab checks the content ID and recomputes both
trajectories from their saved controls. During replay the step counter
restarts for each trajectory. Each step covers one saved control interval,
including all of its internal integration steps. **Cancel** stops this
verification at a checkpoint and discards partial results. Wait until the
controls return before starting a fresh verification. A completed replay
must still pass the numerical and file checks. No new save is made. A failure keeps
the last verified plots under their original ID and leaves your edits alone.

The blue solid and orange dashed lines show the two paths and yaw rates.
Read the final B minus A in °/s alongside the setup, wind and road coverage.
The power residual in watts checks mechanical consistency. It does not measure
battery draw. Out-of-domain runs retain diagnostics with the difference withheld.
A missing domain means coverage is unknown. Runtime details describe provenance
and a content hash alone cannot authenticate the author.

### Copy a verified setup

Choose **New comparison** after **Verify and plot**. Check the short
source ID in the new window title against the full ID in the verified
report. The new lab uses the settings that were verified in memory.
It starts with empty plots. An untouched copy closes without a prompt.
An edited copy offers to save a draft. The original file and the first lab's unsaved inputs stay
where they were.

For a controlled comparison, first run **Compare A and B** without
editing. Reopen the new result and compare the trajectories. Then edit
one input such as mass and run again. Each run in the copy saves a
separate file. Both identify the verified source under **Settings copied
from**. Verification checks each record independently, even when the
source is no longer available.

The editor recovers duration from interval count and step, and converts
front steering back to degrees only if the angle round-trips exactly.
Inputs outside the editor, such as a custom road domain or a different
material ID, remain available for inspection only. This also applies to
API records that use integers in decimal input fields, since rewriting
320 as 320.0 would change the input hash. Selecting another file
or changing the ID requires fresh verification before copying.

Copied comparisons add an optional `derived_from` object to the v1 record.
The content hash covers the parent `run_id` and a fresh `comparison_id`
for each calculation. This records the origin claimed by the file. It
cannot authenticate the parent. New copies require exclusive publication
on a filesystem supporting hard links. An occupied output path is refused.

### Inspect the saved wheel forces

Open **Wheel forces** under the plots. Drag the time slider, or use
**Previous** and **Next** for one saved sample at a time. The markers follow
both cars on both plots. Sample 0 is the initial state. At sample i, the
clock shows the recorded time in seconds and the table shows the forces at
the **start** of interval i. The last sample has position and yaw rate only.
Use **Previous** there to see the last recorded forces. No extra simulation
step is taken to fill the final row.

Each allocation has four rows in front-left, front-right, rear-left,
rear-right order. Fx and Fy are signed wheel-frame forces in newtons, positive
forward and left. Drive is the commanded wheel torque in N·m. Slip is the
longitudinal slip ratio. Grip × is the road multiplier on tire friction.
Cap is the limit on combined longitudinal and lateral force in newtons.
A contact outside a declared domain carries a warning. The overall domain
warning also covers queries between samples.

For the 320 kg example above, leave the default 0.01 s output step. Open
its save and compare samples 1 and 2, then 14 and 15. The front-right grip
returns from 0.6 to 1 at 0.02 s and the rear-right at 0.15 s. At 0.20 s
you reach the final state. Check the run ID in the table if a different
selection is refused. The last verified comparison stays interactive.

### Jump to a change in grip

From sample 0 of the 320 kg example, press **Next change** twice to visit
samples 2 and 15. **Previous change** takes you back to 2. A jump lands at
the first recorded interval start with a different grip multiplier from
the preceding interval. An edge crossing can occur between samples.
The display uses the saved clock without estimating a crossing time.

**Grip map** lists all the tires that changed at that sample for A and B.
For example, “B RR · up · 0.6× → 1×” means the right rear tire on B
returned to base grip. The arrow always follows time, even when you step
back. A change in surface name alone is skipped. Readings outside the
declared road do not count on either side of a change.

Each button is disabled when there is no change in that direction.
You can still move through any saved state with the slider, including
the last state, and jump back to the last change from there.

### See where the tires meet the road

Open **Grip map** at sample 14 in that example. FR (front right) has left
the patch. RR (rear right) is still inside, where 0.6× means 60% of the
reference grip. Press **Next** once and RR reaches base grip too. The
front tire reaches the edge first because it sits farther forward on
the car. FL and RL are the front and rear tires on the left.

Each panel follows its car with world X pointing right and Y up. Both
axes use metres. Heading shows where the body points, measured from +X,
positive counterclockwise. The yaw-rate plot shows how fast that angle
changes. Steering turns a tire about its contact center without moving
that point. The two panels use the saved poses and axle geometry, even
if you edit the current setup.

The rectangular patch stays fixed on the road. A contact center exactly
on an edge belongs to the patch. Outside the declared road domain, the
model uses base grip for diagnostics and withholds the comparison result.
With no patch, the road uses uniform base grip. A multiplier scales the
combined tire force limit. Actual force also depends on slip and load.
The last frame locates the wheels from the body pose alone. No new grip
sample is inferred there.

The desktop accepts bounded, constant-command lab runs with at most one
grip patch, 2,000 intervals, 100,000 internal steps per side and a 64 MiB
record. Early v1 comparisons omit both per-wheel radii and axle reactions.
When both omissions are consistent throughout, the report discloses the
common vehicle radius and zero axle reactions. Mixed layouts are refused.

To check a trusted comparison in another Python process, use the same
installation and select its JSON file from the per-user dynamics directory.
The reader repeats the integration and rejects a disagreement.

```python
from lapsim.experiments.dynamics_record import (
    DynamicsComparisonRecord, default_dynamics_run_directory,
)

folder = default_dynamics_run_directory()
print(folder)
record = DynamicsComparisonRecord.load(folder / "REPLACE_WITH_FULL_RUN_ID.json")
print(record.run_id)
```

**Open native record** is for inspecting suspension records. The standard
desktop has no live Chrono provider.

## Scope before use with a team car

Replace the synthetic mass, inertia, geometry, tire stiffness, friction,
wheel inertia, and contact-load assumptions with reviewed 2026–27 values.
Then add tire/load-transfer measurements, motor and battery limits, steering
and braking actuators, controller timing, and telemetry comparisons. The
current lab supports equation-level experiments; it does not predict a
Formula SAE endurance time or a production Prius's torque-vectoring behavior.
