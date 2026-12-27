# LapSim desktop app

LapSim is a native Windows desktop application built with Tkinter and
Matplotlib. It calls the repository's existing vehicle, tire, path-constraint,
and endurance simulation code directly. The interface uses only black and
white, with a dark-mode switch that reverses those colors.

## Launch

For the shared Windows x64 release, extract `LapSim-Windows-x64.zip` and
double-click `LapSim.exe`. Python installation is unnecessary for recipients.
The executable includes the runtime and mandatory course; the ZIP also carries
offline docs/map, source snapshot, and test evidence. **Simulator map** in the
header opens a durable local map and source references. See the
[team guide](team_guide.md) and [release guide](release.md) for a first demo,
unsigned-binary details, rebuild steps, and `--self-test`.

From a fresh Windows checkout, install **64-bit Python 3.11 or newer** with
Tkinter, then double-click `setup_lapsim.cmd`. It creates `.venv`, installs
LapSim in editable mode, and checks Python, Tk, desktop imports, and the default
course. Then double-click `launch_lapsim.cmd`. From PowerShell, the same steps
are:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\setup_lapsim.ps1
.venv\Scripts\python.exe -m lapsim.ui
```

The launcher checks the setup before opening a console-free window. If a later
startup error occurs, it shows a message and writes details to
`%LOCALAPPDATA%\LapSim\logs\desktop_startup.log`. In VS Code, run setup first,
then select **LapSim desktop app** from Run and Debug; the checked-in launch
configuration uses this checkout's `.venv`. The source checkout must remain
present for source launches because the default course is stored in its
`analysis/data` folder. The portable executable resolves the same read-only
data from its bundled resource tree.
The calculation runs in a worker thread so the window remains responsive.
To repeat the full software checks on Windows, run
`.venv\Scripts\python.exe scripts\check_all.py` from this checkout after setup.
It runs each test module in a separate process and writes `work/test-results.xml`.
See [verification](verification.md) to save `work/test-suite.log`. The older
PowerShell checker remains available as well.

## Inputs and outputs

The **Course** menu starts at **Fused GNSS/IMU · default**, the shipped team
endurance recording. **Synthetic loop · AI demo** selects a separate
195.398224 m rounded rectangle made from two 40 m and two 20 m straights and
four 12 m radius quarter-circle arcs, stored in at most 0.5 m source cells.
**Synthetic FSAE-style · practice** selects a separate analytic 817.079633 m
loop with 60 m and 45 m straights and alternating 15 m radius bends. Its
general scale and turn variety are inspired by [2027 Formula SAE Rules v1.0,
D.12.2.2](https://www.fsaeonline.com/cdsweb/gen/DownloadDocument.aspx?DocumentID=da79bcb4-0935-4f7b-83d7-0dbb8ce68d38).
Changing courses clears previous output boxes and Driver view replays so
results from different tracks are not mistaken for a matched comparison.
Course selection does not change the driving mode: **Centerline (default)**
continues to run without the AI planner. Both synthetic courses are calculation
examples. The practice loop is not an official layout or a rule-compliance
claim; it has no surveyed centerline, cones, widths, or passing zones. All
three built-in course choices lack surveyed left/right boundaries.

**Import course…** accepts a versioned, internally coherent closed course
bundle. Its source arcs are validated before selection, and its local copy
reappears in the menu after restarting the desktop. Schema v1 has no boundary
widths. Schema v2 can carry one left and right width per original source cell,
with declared status, source file hash, processing note, and a hash tied to the
validated source geometry. These are distances along that source path's normals,
not world-frame edge coordinates or a swept-car clearance certificate. The AI
planner changes the reference path by smoothing and resampling, so the desktop
does not feed v2 source widths into it until a frame transformation is checked.
The starting AI width remains an editable uniform assumption, even when an
import declares measured source-relative widths. See
[Versioned course bundles](course_bundle_format.md) for source preparation,
metadata, and numerical gates.

Keep a trusted backup of your original import. **Restore setup** uses the
validated local copy in the LapSim `courses` folder even if the original file
has moved. If copies disagree on the same course ID and revision, none is
selected. Compare the files with your backup. Move suspect copies out of
`courses` and import the original again. Give changed content a new revision.
Reimporting never replaces an occupied course file.

The profile menu includes the Prius benchmark and unchanged repository model.
When the local ENME408 evidence package is present in Downloads, it also
offers two separate TREV5 working scenarios: geometry and geometry with the
source aero set. These are partial engineering scenarios, not released or
calibrated cars. The **Source data** button browses source values, units,
evidence, locators, model use, and caveats without changing the active car.

Prius profile inputs are editable: vehicle mass, power-equivalent limit,
wheelbase, tire radius, constant tire friction coefficient, drag area (`CdA`),
and speed limit. Enter finite, positive numbers in the units shown. Run and
Save check that the model can use these values. If a conversion fails, check
the units and magnitude of your entries. Your other edits stay in place.
**Save current** creates another named local profile in
`%LOCALAPPDATA%\LapSim\car_profiles.json`; the file is outside the repository.
The repository and source-backed profiles are read-only so source values and
inherited model defaults remain distinguishable from edited assumptions.

If you change an editable car input and choose another **Car profile**,
**Save copy** saves the seven values under a new name and switches to the
car you requested. The original profile and saved runs stay intact. Torque
request, road grip and grid spacing are separate run settings. **Discard**
switches without saving, while **Cancel** or Escape keeps even unfinished
input text. Choosing the same car leaves the edits alone. For a failed save
or changed destination, check the message in the dialog before continuing.
Switching clears stale plots. The separate A/B menus still use stored profiles.
To keep editing after saving, choose **Save current**. Enter a unique name
to save just the seven vehicle inputs and select the new car. You can finish
grid spacing, road grip and torque request later. Those fields stay in the
window and are checked before a run.

Use **one Garage editor at a time**. Windows opened in the same user account
can share the same saved cars. If a save reports that the Garage is busy,
wait for the other save to finish. The empty `.lock` file beside the saved
profiles is normal. Leave it in place. Older versions and external file
editors do not use this lock.

If **Save current** or **Save copy** reports **Copy unconfirmed**, keep
the window open and choose **Review saved cars…** before trying another
name. **Select saved copy** appears only when the saved ID, name, seven
values, other cars and your draft still match the attempted save. It selects the
copy without writing again and keeps unfinished Centerline entries.
**Cancel** lets you review again. If the list or draft changed, **Reload
list** keeps the edits unsaved. Check the stored cars before making another
copy. If the copy is missing, review the list and retry **Save current**.
This recovery is available only in the window that attempted the save.

An interrupted copy stops the requested car switch or close. After recovery,
switch or close again if you still want to. Until you review the copy,
**Save copy** is disabled on switch and close. **Cancel** keeps your edits
and **Discard** gives them up. Discard does not remove an already written
file. A verified setup saved before the interruption retains its original
source car. LapSim checks it again on close and asks again if it has
changed. Existing Four-wheel drafts stay saved.

If another window changed the Garage, choose **Review saved cars…**.
Inspect the names added or removed and the old and new values for changed
cars. **Cancel** keeps the current list. **Reload list** checks for further
changes, updates the menus and keeps your typed inputs, even incomplete
numbers. Neither action writes the file. Review again if the list changed
while the dialog was open.

If your selected car changed or disappeared, its inputs become an unsaved
Prius draft. Use **Save current** with a new name to keep them. To load the
stored version instead, select it and review the unsaved edits prompt.
Choose any affected A/B car again, even if another car has the same name.
Changes to selected cars clear the current plots. An unrelated addition
leaves the plots in place. Saved laps stay on disk.

When you close LapSim with unsaved Garage inputs, **Save copy** keeps all seven under a
new name. **Discard** lets you exit without saving them. **Cancel** keeps
the desktop open, including unfinished text. After stopping a lap, wait for
the worker to exit and close again to see these choices.

If you also have unsaved Centerline settings or Four-wheel inputs, LapSim
reviews Garage edits first, then the Centerline setup, then each edited lab.
Cancelling any prompt leaves all edits in place and saves none of these
choices. A completed lap you asked LapSim to finish saving stays on disk.

### Check which setups use a car before deleting it

Choose **Delete saved** for the selected Garage car. If **Keep saved
profile** opens, the list shows the name and short ID of each Centerline
setup that uses this car. **Cancel** returns to your edits. The car must
stay available for those setups to reopen. Even a new car with exactly the
same name and values gets a different ID.

If the list shows **Unavailable**, LapSim could not reliably identify the
source car for a setup file. Deletion stays blocked. Check the listed file
in `centerline_setups` beside `car_profiles.json` against your backup.
Keep the original files and use one Garage editor at a time.

For an unreferenced car, review any edits, then confirm the named car.
**Save copy** keeps the edits under a new name and selects that copy.
**Discard** or deleting an unedited car selects the built-in Prius. Only
the final **Delete** button writes the change. If the saved setups change
during confirmation, cancel and start the review again. Saved laps,
other cars and setup files stay on disk.

If the desktop reports **Saved profiles unavailable**, the built-in profiles
still work. Save and Delete are disabled to protect the file. Back up the
file at the displayed location, then restore a known good copy. Choose
**Review saved cars…** and confirm **Reload list** to use it. Moving the
original aside without restoring a copy leaves an empty Garage.

Driver request applies to every run. **Cell size (max)** is an editable
upper bound for the generated physics cells in centerline, two-car comparison,
and optional AI runs. It sits in the fixed **Calculation settings** panel beside
Run, with a live centerline solver-cell count or invalid-size hint. AI mode
notes that its separate path grid count is determined during planning. The
desktop starts at 1 m. AI builds a separate x/y-derived path grid and adds samples until its processed baseline and full
offset meet that bound; fractional offsets then fit it too. A smaller request
can increase planning and lap time, and a request needing more than 5,000
points is refused. The saved grid's individual lengths are authoritative.
**Assumed road grip** defaults to 100% and scales the selected tire model's
longitudinal and lateral force capacities. It is the uniform base condition
for ordinary laps, AI trials, and both cars in a profile comparison. AI mode
also offers **One rectangular low-grip patch (assumed)** with editable world
X/Y minimum and maximum coordinates and a grip percentage of that base.
The source course must be a coherent closed path, so the shipped fused course
rejects this option; the analytic courses and coherent imported courses can use it.
Each AI trial receives its own path-specific per-cell schedule: nominal wheel
centers follow the path's prescribed curvature, and any wheel touching the
rectangle reduces the entire cell's tire capacity. The top-down map outlines
the assumed rectangle. This is a conservative scalar sensitivity, not a
measured wet-road map, four independent tire contacts, or a tracked vehicle
pose. The original minimum-curvature proposal does not use the patch; its
bounded car-dependent trial timing and line-strength selection do. With one
rectangle, a second bounded proposal may try a C2-smooth local detour to lower
nominal wheel-contact grip exposure. It tests at most 12 cheap constructed
geometries and sends at most one extra path through the ordinary modeled-path
audit and full lap calculation. Exposure alone cannot select the detour.
Each saved trial
records its exact schedule and the assumed rectangle/mapping version.
The engineering replay checker restores the schedule; older v2 records without
conditions use the original 100% grip. Editing a run input or changing the
selected profile clears displayed outputs and playback so prior numbers
cannot be read as the new setup.
For Python-only studies, the path-constraint and one-lap APIs also accept an
immutable tuple of **absolute** tire-grip multipliers with exactly one
positive finite value per solver cell. The local corner-speed calculation,
cyclic braking-envelope pass, and that cell's force update all use its value,
and the car's configured tire multiplier is restored afterward. Omitting the
tuple preserves the uniform baseline. `LapRunSettings.from_track` can freeze
that tuple on its exact solver grid, and a completed scheduled lap record can
be replayed with the same values and checked grip telemetry. The desktop
generates such a tuple automatically only for optional AI rectangle trials;
there is no free-form per-cell editor.
Invalid or non-finite values are rejected before a run begins, and requests
producing more than 5,000 actual cells are refused. For either synthetic course,
the guard counts subdivisions of each original straight or arc cell. The fused
course is resampled at the requested
maximum, which may average
curvature across original cell boundaries and change lap time. The synthetic
courses keep their exact generated straight/circular-arc cells (at most 0.5 m)
for any request at least as large as its longest source cell. An imported
coherent course follows the same retain-or-subdivide policy. A finer request
first strictly validates the source station, x/y, and constant-curvature
geometry, then subdivides each original cell into analytic straight or
circular subarcs. It keeps every source station and endpoint, without
averaging curvature or interpolating interior x/y along the old chord. A
coarser request therefore does not reduce a coherent source's solver-cell
count. Imported courses have the same 5,000-cell guard. This gate checks a
numerical solver representation; it does not establish
a surveyed track or measured left/right boundaries.
The separate WIP pose preview reads **Cell size (max)** when it starts,
then freezes its own coherent synthetic grid. Requests finer than its 0.5 m
source analytically subdivide the source arcs; coarser requests retain the
finer source. Its run labels show the requested maximum and effective cell
count. A request exceeding 5,000 pose cells is rejected before launch.

The numeric outputs are lap time, peak speed, average speed, distance, net
equivalent-pack energy, peak lateral acceleration in g, and lap entry/exit
speeds. The default centerline is a one-pass initial-condition lap: entry and
exit speeds may differ at the closed-course seam. Optional AI path timing
checks speed closure separately; neither mode establishes a full-state
steady endurance lap. The car and AI path comparison windows show the signed
seam-speed difference alongside their other numbers. The trace selector
shows speed, longitudinal or lateral acceleration, drive or braking force,
driven tire slip, or battery power against distance or time. The top-down
course map stays fixed rather than moving with the car. In the map,
left-drag pans, the mouse wheel zooms around the cursor, and **Fit course**
restores the full view.

### Save and restore a Centerline setup

Use **Save current** for a Garage car, or **Save setup…** for a complete
single-lap scenario. A setup includes the selected car and course, cell size,
driver request and uniform road grip. It keeps all seven editable Prius values
at their entered precision. A read-only car uses its source model directly.

1. Choose **Synthetic loop · AI demo** and **Centerline (default)**. For
   example, start with the Prius LE and set its mass to **1550.25 kg**.
   Use **Save current** to make a named copy if you want this as a Garage car.
2. Set **Cell size (max)** to **0.25 m**, **Driver request** to **75%** and
   road grip to **85%**. Choose **Save setup…** in the Garage, review the
   785-cell preview, give it a name and choose **Save**. No lap runs yet.
3. After reopening the desktop, choose **Restore setup…**, select the named
   entry and review it. **Cancel** or Escape keeps your current form and
   plots. **Restore** replaces the car, course and valid run settings.
   Changed inputs retire the current plots. Saved laps stay available.
   Choose **Run one lap** to calculate the restored scenario.

Finish incomplete run entries first. Save or discard any pending Garage
edits before restoring. A setup saved with edited car values brings them
back as edits. It never adds or overwrites a Garage car. Driver request
accepts 0 through 100%. Grip must be positive and may exceed 100%.
Cell size must be positive, within the course length and produce at most
5,000 cells. All values must be finite and representable in the model.

Use one line of 1–512 printable characters for each numeric entry, including
the seven editable car values. Ordinary spaces around a number are fine.
If you paste from a table, remove tabs, line breaks and nonbreaking spaces.
An invalid **Cell size (max)** or **Driver request** returns focus to that
entry with an explanation in the status line. Correct it and try again.

The grid uses the cell size rounded to the model’s floating-point precision.
LapSim checks the driver request before rounding, so a value just above
100% is rejected even if it would round to 100%. A nonzero percentage
must remain nonzero when converted to a fraction.

Each snapshot has a separate SHA-256 filename under `centerline_setups`
beside `car_profiles.json`. Changing a value or name creates a new file.
The list shows the first 12 hash characters to distinguish similar names.

For **Synthetic loop · AI demo** and **Synthetic FSAE-style · practice**,
Windows and Linux can calculate slightly different X/Y coordinates for
the same bends. Restore accepts the two verified versions of each grid
when every other setting matches. It uses the local grid and leaves the
original setup file untouched. A new save can have a different filename.
Imported courses still require the original course and grid identities.
Saved laps and numerical replay keep their existing checks.

If a file is marked **Unavailable**, select it to see the filename and reason.
**Restore** stays disabled for that file. You can still select another setup
or choose **Cancel**. Compare the file with a trusted backup. Recovery needs
the original contents and matching filename, including all 64 lowercase
hash characters and the lowercase `.json` extension. Keep unknown files
unchanged.

Snapshots depend on the selected source car, course and solver settings.
Keep the originals available. If a source changes, use **Review saved cars…**
or reopen the course and save a new setup. A damaged file, an incompatible
source or a change during review stops restore before it changes your form.
A hash checks content consistency. It cannot authenticate the author.
A/B choices, display preferences and experimental AI controls are separate.

### Close with unfinished settings

Changing the course, cell size, driver request or grip since startup or
the last setup save or restore prompts a review when you close LapSim.
The check includes unfinished text and differences such as 1 and 1.0.
Running a lap, pressing Stop or saving a Garage car leaves this review
pending. Changing just the car selection does not trigger it.

1. Review any Garage edits first. **Save copy** stores a separate car.
2. Review **Unsaved Centerline setup**. Enter a name and choose **Save setup**
   to store the previewed car and all its editable values with this course
   and run. It uses the originally selected profile as its source even if
   you chose to save a separate Garage copy. **Discard** here skips this
   setup only. If Save is unavailable, cancel and correct the inputs, check
   the source car and course, or switch back to Centerline.
3. Review any Four-wheel drafts. **Cancel**, Escape or closing a prompt
   stops the entire close request before any of these choices are written.
   LapSim checks the inputs again after the last prompt.

Each file is saved separately. If storage fails, LapSim stays open. An
earlier successful save can remain on disk. An identical setup with the
same name can be verified and reused on the next close. Previously saved
laps and setups stay on disk.

### Inspect a Centerline lap one cell at a time

1. Choose **Synthetic loop · AI demo** under Course, keep **Centerline (default)**
   and set **Cell size (max)** to **5 m**. This course keeps its 392 finer cells.
2. Click **Step lap** in **Calculate**. Once speed limits are ready, Driver view
   holds at **1/392**. Read the elapsed simulation time, distance and speed at
   the cell exit. The force and battery readings describe the cell just solved.
3. Click **Next cell** to calculate one more cell. The car marker and readings
   stay on the accepted cell while you inspect it. Cells can take different
   amounts of simulated time. Waiting at a cell adds no time to the lap.
4. Choose **Resume lap** to finish without further pauses. Reaching the last
   cell also finishes the lap and starts the ordinary save automatically.
   To abandon a paused run, choose **Stop lap** and wait for **Nothing saved**
   before starting again. No partial lap is written.

**Find your place on the course.** While a step is paused, the overview keeps
the entire solver grid in a fixed orientation with +X right and +Y up. The
square marks the start. The dot shows the cell exit in metres on the reference
map. The arrow uses the same map heading as the rotating view. It follows the
line between points up to 2 m before and after the exit, wrapping across the
seam on a closed course. The arrow can begin to turn just before a bend.

Compare the speed in km/h and signed battery power in kW with the cell
readings below. Positive power means discharge and negative means charging.
The overview uses the solver's reference path. It cannot tell you where a
real car would steer. Widen the window if the overview does not fit.

Closing the window while paused offers to finish and save before closing.
Decline to stay on the current cell. During a stepped lap the solver follows
the selected centerline with the settings it started with. This is a single-car
calculation. Completed-lap Play/Pause only moves through saved samples.

### Work on a small screen

The main window needs at least 984 × 666 pixels inside the window frame.
It opens below its usual 1380 × 900 size when space is tight. Scroll through
the car, course, and result cards on the left. The **Calculate** controls
stay visible. In **Analysis**, use **Trace** to change the plotted quantity
and choose **Time** or **Distance** for the horizontal axis.

You can resize the window while **Step lap** is paused. Check the cell number
and map marker before choosing **Next cell**. Resizing leaves the accepted
cell and its readings unchanged. If display scaling or desktop panels leave
less space than the minimum, use a larger available workspace. Separate lab
windows have their own size requirements.

### Read calculation progress

The fixed **Calculate** strip remains visible when the input panel scrolls.
Its labeled monochrome **Calculation progress** bar animates during path
planning, explicitly labeled AI speed-seam probes and final-lap transitions,
and waits without accepted cells. During path-speed
preparation it fills by **local corner-limit cells processed**. The following
cyclic braking sweeps show a pass number and processed-cell count, while the
bar stays indeterminate because the number of passes needed for convergence
is unknown. During a recorded physics pass it fills from that pass's
accepted-cell index and labels the active car/path and cell count. A
percentage describes **its named phase or current recorded pass only**; it
is never an overall percentage or ETA. AI can run several passes and return
to preparation. Completion, failure, or changed inputs update the bar's
label and state.

The right side has **Analysis**, **Driver view**, and **Timed sessions · WIP**
tabs. Analysis remains the startup view. When a lap starts, Driver view first
fits a static, labeled source-course map with its start marked while path and
speed-limit preparation runs. AI dry seam-speed passes also return to this
static preview after the preceding trial finishes; a pause of more than half
a second between accepted cells does the same during continuous calculation.
An explicit Step lap pause keeps the accepted frame in view. The last accepted numeric
values remain visible. No vehicle pose or motion
is implied during those periods. As the physics solver accepts cells, Driver
view switches to the active trial's exact solver-grid path and shows its latest
elapsed time, station, speed, and lateral acceleration on a driver-centered
top-down view of that run's **solver-grid reference x/y**. The desktop keeps only the newest update and draws
at roughly 10 updates per second, so it does not slow the solver to real time.
AI mode labels geometric baseline, full, half, and its fourth line separately;
that fourth line is labeled three-quarter on fallback or car-adaptive when a
different strength is selected. An optional fifth patch-mode trial is labeled
**Grip-aware detour**. Its
dry seam-speed probe sends no live updates; Driver view shows accepted cells
from the final recorded pass for each path.
Rejected cells are not shown as completed movement. After a completed lap,
the app starts a 1× replay with Play/Pause, Start, time scrub, playback rate,
and wheel zoom. **Replay lap** lets you switch between A and B after a
completed two-car comparison, or among completed AI trials. A candidate
rejected by the modeled-path audit when the processed baseline is valid has no
model run or replay. Completed runs that failed the modeled-path audit because
the baseline is invalid are labeled **diagnostic**. Each choice uses that run's
recorded telemetry and exact saved solver-grid x/y. This includes ordinary
centerline laps and both cars in a profile comparison, so completed playback
uses the same reference geometry as live progress. Switching
resets the playback cursor without rerunning physics; the menu is disabled
when only one completed run is available. The course rotates around a
fixed car marker. The replay uses
the solver's constant-acceleration cell relation between recorded exits.
For a solver-cell-aligned run, the lateral acceleration number holds that
cell's solved value until the next cell. Legacy traces without this alignment
keep the prior linear display interpolation.
The simple **cell model values** boxes show the accepted cell's motor torque
request, front/rear hydraulic pressure requests, achieved drive/friction/regen
forces, longitudinal acceleration, and signed terminal battery power. The
**next-entry ceiling** is the braking speed limit at the next cell entrance,
not the full controller target or a guarantee of the shown exit speed. During
live solving the boxes show the last accepted cell; completed playback holds
the active cell's saved values and switches at cell boundaries. Missing or
unaligned legacy channels show a dash rather than an invented number. Positive
battery kW denotes discharge; negative denotes charge.
The Analysis tab's course plot continues to show the selected source map;
resampling can make its x/y differ from the saved solver grid. The lap physics
uses a separate curvature channel, so the displayed map heading is not
necessarily the model's integrated heading, especially on the inconsistent
fused course. This is a live
**accepted-step reference-path preview** followed by completed telemetry
playback, not vehicle line tracking, a first-person camera, or interactive
driving.

## Optional AI racing line

The **Driving path** menu defaults to **Centerline (default)**. This uses the
selected course's original curvature and runs no path search. Choose **AI racing line
(experimental)** to supply an *assumed* uniform half-width, vehicle width,
and safety margin. On either synthetic course, the boxes initially show an
*assumed* ±3 m half-width, 1.8 m vehicle width, and 0.2 m safety margin;
switching back restores the default recorded course's scenario inputs. The
AI mode has no verified boundary transform from any imported source widths
and does not infer vehicle body width from the car profile. A deterministic,
bounded planner
proposes one smooth lateral-offset line on a separate grid, using nominal 2 m samples only when the requested maximum allows it; it increases samples until generated cells meet the bound. It runs the same car and
torque request through a newly derived geometric centerline, then checks
full- and half-offset candidates. When the centerline audit is valid, a
candidate failing its path audit is skipped before physics. If all three paths have eligible audits and times,
and half beats both endpoints by more than **0.05 s**, a convex quadratic
through their times estimates an interior best strength. The fourth path uses
the nearest safeguarded choice from **0.25, 0.375, 0.625, 0.75, 0.875**;
if full offset fails its path audit while eligible half offset clearly
beats the baseline, a short geometry-only screen instead tries stronger
offsets and requires at least **0.02 m** of certified scalar clearance beyond the
entered vehicle width and margin. Other cases fall back to **0.75**. This is a bounded probe for the selected
car, not a learned or closed-loop controller. For each path admitted to physics it makes one dry seam-speed probe and one
final recorded lap, starting each from the same fresh
initial car and pack state. The final pass starts at the probe's exit speed;
its finish-minus-start speed must be within **0.005 m/s**. This is at most eight
full physics passes across four paths without a patch. An assumed rectangle
may add one detour trial after the strength trials, reaching at most **ten**
full passes across **five** paths. Pack charge and other states need not
match at the seam. The fourth path has the same modeled-path and speed-seam
eligibility requirements as every other path.

Patch-mode detour search is available only when the processed geometric
baseline passes its path audit. It groups that path's cyclic low-grip wheel
contacts, examines at most two groups and three amplitudes on each side,
and uses a periodic quintic shoulder with continuous value, slope, and
curvature. Its offset is bounded by the entered usable corridor and **3 m**.
The search remaps the same world rectangle to every candidate geometry and
chooses one only if its weighted low-grip exposure decreases by at least
**0.01 m**. That cheap score does not predict lap time. The selected proposal
must still pass path clearance/closure, speed seam, and full-model timing;
it wins only with more than **0.05 s** eligible lead over the processed
baseline. No detour is added when the patch has no baseline wheel contact or
the screens find no candidate. The saved planning details state the search
status, side, maximum offset, exposure, constructed/mapped candidate counts,
and elapsed search time. These are assumed-road calculations, not a learned
policy or a swept-vehicle/cone-clearance proof.

Before a time can be compared, the app integrates each solver path's saved
constant-curvature cells and evaluates **four positions per modeled cell**, plus
every source-corridor cell boundary and midpoint, against the declared usable
corridor around the processed geometric baseline. It then bounds the change
in lateral normal-coordinate offset between evaluations using each modeled
arc's curvature, the linearly interpolated reference and normal, and an
adaptive interval subdivision. Intervals that cannot be certified within
the bounded work budget make the time ineligible. Shared width boundaries use
the narrower adjacent width, including where the first and last cells meet.
The scalar corridor excess allowance is **1e-8 m**. The integrated path and
both saved polygon endpoints must close within **0.01 m**. A certified minimum slack is a
conservative lower bound for this continuous scalar inequality under the
supplied piecewise-width model. It is not a swept-body, world-frame
containment, or surveyed cone-clearance certificate. If the processed baseline
fails, all completed times in that run
are **diagnostic only**. The left panel adds `*` to those times, leaves their
difference blank, disables **Compare path numbers**, and states the excess and
seam gap. Driver view still offers diagnostic replay, and linked JSON records
retain the completed runs. There is no selected AI winner for that case.

When the geometric baseline and a candidate pass the modeled-path audit and speed-seam check, the app
selects the best tested candidate only if its gain is strictly greater than
**0.05 s**. A smaller positive gain is an unresolved numerical tie and leaves
the eligible geometric baseline selected. The margin is a provisional
selection heuristic, not a proven numerical error bound. Eligible comparisons
show their signed difference and allow **Compare path numbers** for time,
distance, speed, equivalent energy, and lateral acceleration. That window
names the selected course, as does the two-car comparison window, so an open
comparison retains its source label after the main course selection changes.

For two eligible completed paths on uniform road or the assumed rectangular
patch, **Check finer grid (optional)** runs a separate paired sensitivity
check on the same fixed paths and frozen effective car. For a patch trial, it
remaps the same world-fixed rectangle independently on each refined path and
retains each original path's modeled entry heading; it does not repeat the
coarse path's grip cells. It reports both candidate-minus-centerline time
differences, refined cell counts, sign stability, and whether the provisional
0.05 s selection decision crosses its threshold. If a completed check changes
either the sign or that margin crossing, the main AI headline and status mark
the modeled ranking **grid-sensitive; unresolved**. The original-grid path,
numbers, and saved records stay visible; no path is reselected. A stable check
leaves the headline unchanged, and stale or non-completed checks add no warning.
Each refined path is capped at 5,000 cells; the two paths can add up to four
lap-model passes under the speed-seam policy. One extra grid is not a
convergence proof, a renewed path-clearance audit, or validation of the
assumed road.

A failed run returned by the solver is saved for diagnosis. Its record labels
the last checked cell's time, distance, speed, and SOC separately from the
vehicle state after an attempted rejected cell; partial times cannot be ranked.

The optional AI worker uses the car selected in **Vehicle profile**. A
desktop-level regression selects the partial source-backed TREV working
profile when its local source bundle is available, and a separately saved
Prius with explicit user overrides on the analytic demo course. It checks
that each selected setup and the exact
computed path appear in the saved result and that the recorded cell controls
replay with numerical agreement. This checks the app's profile-to-result
flow; it does not validate either car's real lap time.

This AI mode rebuilds arc length and curvature from the selected course's x/y
geometry. On the default fused course, ordinary centerline mode uses its
separate recorded curvature channel. On that default course those channels
disagree materially: 1,441 map chords exceed their
station intervals, individual prescribed arc-chord lengths differ from plotted
map-chord lengths by up to **0.235787 m**, stored curvature sums to **3.657937 rad** of
turn versus **6.283185 rad** of map winding, and constant-curvature integration
from the first map-chord heading leaves a **542.633 m** closure gap. The processed AI
baseline polygon closes in x/y but has a **0.750897 m** integrated arc closure
gap. The Analysis tab shows the source warning. Even two x/y-derived AI-mode
times may be ranked only if their modeled-path audits pass; they must not be
compared directly with the ordinary source-curvature lap. The map is not a surveyed corridor, the planner does
not steer a closed-loop car, and the vehicle model has simplified tire and
controller physics. See [AI racer design and checks](ai_racer_design.md) for
the objective, validation checks, and local benchmark results.

An earlier unconstrained nominal-2 m API run on the fused course used assumed
±2 m width, Prius torque request 100% (model fraction 1.0), 1.78308 m car
width, and 0.3 m margin. Its baseline/full/half/three-quarter laps completed
in **88.2468936756/88.0083862976/88.0305817762/87.9983373607 s** under
the current exit-force check, but all four were starred diagnostics:
observed usable-corridor excess is **0.095506/0.908195/0.501981/0.705117 m** and the
position seam misses by roughly **0.75–0.77 m**. No AI path is selected from
those runs. These are historical grid-specific numbers, not timing predictions
for the desktop's new 1 m AI default. Ordinary centerline remains the default
driving mode; the exit-force check applies to it too.
The failed baseline audit makes the fourth strength fall back to 0.75 in this
example; its completed time remains diagnostic.

For a controlled AI demonstration, choose **Synthetic loop · AI demo**, the
Prius benchmark, desktop torque request **80% (enter 80; model fraction 0.8)**, and its initial assumed ±3 m
half-width, 1.8 m vehicle width, and 0.2 m margin. Leave assumed uniform road
grip at **100%** and **Cell size (max)** at its initial **1 m** for the stated
numbers. The current speed-periodic model comparison produced an eligible
**17.0090108038 s** geometric baseline,
**15.7317585066 s** half-offset, and **14.6378307024 s** 0.975-offset
candidate. Those three continuous scalar audits passed; the full-offset
path failed at an evaluated point by **0.0026717805 m** and was skipped before
physics. It therefore has no time, saved run, or replay. The 0.975 path has a
conservative certified clearance lower bound of **0.0445441230 m** and was
selected on a **2.3711801014 s** modeled lead. These are synthetic model
numbers, not surveyed-course or team-car performance. An on-demand fixed-path
`SpatialTrack.refine(1.0)` probe made before the continuous certificate and
exit-speed combined-grip gate gave
**16.882064565 s** baseline,
**15.000468902 s** old 0.75 offset, and **14.551839123 s** selected 0.95
offset; all completed and closed speed. The 0.95 line retained about
**0.449 s** over the old fallback, but refined path clearance was not re-audited.
This is a timing-sensitivity probe, not a new eligible comparison or proof of
grid convergence.

On **Synthetic FSAE-style · practice** at the same assumed ±3 m width, Prius
80% torque request, and initial **1 m** cell limit, the current comparison
uses **829** processed cells. Its eligible processed baseline took
**60.3626147273 s** and the selected full-offset path **60.0387107423 s**,
a **0.3239039850 s** modeled lead. All four tested paths passed the scalar
clearance audit; the selected path's conservative minimum assumed clearance
was **0.1173201189 m**. These are software scenario numbers for an analytic
practice shape, not a surveyed event course or calibrated vehicle.

The primary AI run record includes each tested candidate's strategy, nullable
offset strength, eligible or diagnostic result, and audit status. It stores its own
exact solver geometry and telemetry, including the explicit starting speed of
its final pass. Its `settings.path_planning.algorithm` ends in `v7_continuous_scalar_clearance`;
`fourth_strength_policy` names the bounded quadratic, clearance screen, and 0.75 fallback.
Read `candidate_trials[].strategy`, `offset_strength`, path audit, and eligible
versus diagnostic time for the actual fourth probe or optional fifth detour.
A detour has null `offset_strength`; the fourth probe's position in the list
does not imply a fixed 0.75 strength or an eligible result. Every completed
AI trial has its own content-identified record with exact solver geometry,
recorded telemetry, and final-pass start speed. The primary record's
`baseline_record` and `candidate_trials[]` entries identify the selected
record as `selected_result` and link other saved runs by `run_id`. The
existing `comparison_counterpart_run_id` still points to the comparison
counterpart. At most four path records are saved without a patch, or five
when one detour reaches the model. A geometry-screened
trial has its audit and skip reason in the primary record but no model run ID;
an interrupted extra trial likewise keeps its error summary without a
replayable record.
For an audit-failed default course, the primary record is flagged diagnostic,
and no record represents a selected winner. A candidate-only display after
the baseline fails is also marked `diagnostic_only`, even if that candidate
itself completed. Each record identifies the selected source course by ID;
AI path-planning metadata additionally saves the source label, description,
synthetic flag, and exact source-geometry hash. These records do not provide a
full ghost/session replay.

The **Timed sessions · WIP** tab has an enabled **Run 80 m synthetic pose
preview** button, **Save last synthetic trace…** and **Load synthetic
trace…** controls, a **Road condition** selector, and an **Initial lateral
offset (m)** box; **Start timed session**
remains disabled. **Uniform base grip (1.0×)** is the initial choice. **Assumed
bend patch (0.3×)** adds one world-fixed rectangle on the first synthetic
bend, x 36–55 m and y −3–16 m, with a local friction multiplier of 0.3. The
offset defaults to zero; positive starts left of travel and negative right.
The box accepts finite values through the nominal **±1.9 m** CG allowance
under the assumed width. This is an input bound, not a promise that the whole
car starts inside the corridor: at **−1.9 m** on the curved synthetic start,
the sampled axle-span rectangle is outside and the model stops before issuing
controls. The preview runs the separate time-domain four-wheel car on the coherent
synthetic loop using rear-axle pure-pursuit steering, a bounded future
curvature/road-grip speed target, and bounded drive/brake requests. The
controller samples reference-path grip ahead of the car so it can request
braking before the assumed patch. It also reduces that prior target as the
sampled assumed body-corner slack and predicted outward motion approach the
edge. The edge rule is a conservative speed response; the focused offset
cases also completed without it, so these runs do not establish improved
clearance. Both choices are synthetic sensitivity scenarios; neither is a
measured dry/wet tire or road map. The chosen scenario and starting offset
are frozen for the worker and identified in its live status and replay.
An additional **Preview selected AI path (80 m)** button becomes available
only after a faster, fully eligible AI candidate is selected on **Synthetic
loop · AI demo**. It freezes that exact selected polygon and the current
Cell size (max), follows its x/y chords with an explicit sampled-polyline
reference mode, and retains the same synthetic car and assumed corridor.
The selected Prius or TREV model does not drive this pose trace. A
diagnostic path, an unranked comparison, or a different course leaves the
button unavailable. The WIP road condition is its own synthetic scenario,
not a replay of the main AI trial's grip schedule; neither pose time is a
ranked engineering lap result. The WIP tab scrolls vertically. Its wide
preview controls may require a larger window than Analysis and Driver view.
Changing either while idle clears only an old pose preview, not an ordinary
lap replay. The pose preview is limited by
target progress, simulated time, control-step count, and internal integration
steps. A supplied coherent course with cells longer than 0.5 m is validated
and split into analytic straight/circular subarcs before driving, with a
100,000-cell refinement cap; the shipped 0.5 m source grid is retained. The
local projection considers cells overlapping the station window, including
overlapping lap copies across the seam, and clips the station to that window.
These are numerical geometry repairs, not continuous road-edge checks; the
controller still uses short x/y chords. It opens Driver view immediately
and shows the latest simulated planar x/y and heading while solving, then
plays the complete trace. This differs
from mapping station onto reference x/y as ordinary lap playback does. The
display labels its time as **pose-model time** and identifies the synthetic
four-wheel experiment; it does not show an endurance-model lap time, energy,
or battery result. During the live calculation it shows speed, progress,
tracking error, local grip, assumed footprint slack, and yaw rate; controls
and lateral acceleration display dashes until completed replay. Its replay
number boxes then show recorded steering, rear-wheel drive, and front-wheel brake
requests too. The **GRIP SAMPLE (×)** box uses the latest recorded pose sample,
including the terminal sample; issued controls stay held over their recorded
intervals. Display interpolation adds no new physics evaluation. The default
±3 m corridor, 1.8 m vehicle width, and 0.2 m margin are assumptions. The
sampled body-rectangle check covers the span
between axle lines under that corridor, with no surveyed boundary, overhang,
or between-sample swept-area certificate. The future-speed calculation is a
planning heuristic, not a tire-force or clearance certificate. A run that
stops with `road_domain_invalid` may show the base-road fallback in the
local-grip box after a query outside the declared road domain. The status and
Driver view warn that this number is not valid road data.

This WIP preview always uses the fixed 300 kg synthetic four-wheel car and does not
use the selected Prius/TREV profile or feed the default centerline lap. A full
interactive session, ghost,
Terps vehicle/controller, and linked comparison report remain future work.
The saved synthetic pose trace is a versioned short experiment, distinct
from a complete session or the standalone main-lap record replay below.

After a preview, **Save last synthetic trace…** checks and writes the frozen
run to a separate JSON file; the default folder is
`%LOCALAPPDATA%\LapSim\pose_runs` on Windows. **Load synthetic trace…**
checks a selected file in a worker and plays its recorded pose in Driver view
when it has driven steps. A zero-step stop is still a valid record and loads
with an explicit no-driven-step status. The schema-v2 file keeps the exact
processed course, reference-geometry mode, synthetic car, road and patches, controller settings,
control/time/state history, pre-step force evaluations, pose samples,
termination status, and source/runtime identity. Capture computes a
SHA-256 content ID; load checks it. Both check the saved evaluations against
current model equations and run recorded-control numerical replay.
Schema-v2 files additionally recompute each declared controller choice from
the saved state, settings, and assumed road, and reject controls that could
not have been issued by that controller. A zero-control stop has no decisions
to check; legacy schema-v1 files retain recorded-control dynamics replay only.
Evaluation floats allow `1e-9` absolute or `1e-10` relative drift, while
field names, array lengths, and discrete values must match exactly; pose
states have separate replay tolerances. A
matching hash alone does not prove
the simulated dynamics agree, and replay does not validate a measured car.
Earlier schema-v1 coherent-arc traces remain loadable with their original
controller identity and implied strict reference mode.

**Run comparison** simulates two selected saved/built-in profiles with the
same selected centerline course, solver spacing, driver request, and rolling
start speed. It prepares both cars' speed limits and uses the lower first-cell
braking ceiling as a feasible start for both. Each car then runs one recorded
lap; the saved records include that explicit common speed for replay. The
comparison window shows the selected course, shared start, both values, and
B-minus-A differences for each numeric output. Their finish speeds may differ,
so these remain one-pass initial-condition laps. The speed plot
uses solid and dashed black/white lines. Unsaved Prius edits are excluded from
comparison until saved as a named profile.

For a short comparison, raise the Prius mass by 75 kg, choose **Save current**
and give the copy a name. Reopen LapSim, select the synthetic loop, set the
cell size to 1 m, driver request to 80% and uniform grip to 100%. Choose the
built-in Prius for A and the saved copy for B. Click **Run comparison**,
close the results table and return to **Analysis**. Choose **Battery power**
and **Time** to compare both traces. In **Driver view**, select B to watch
the saved setup. Net energy is displayed to five decimals in kWh so a sub-Wh difference is
visible. This is display precision. Differences in finish speed affect the
energy balance, and the example measures model sensitivity only.

Every lap run, including an interrupted run returned by the solver, saves a
content-identified JSON record under `%LOCALAPPDATA%\LapSim\runs`. The record
contains the selected profile manifest, effective car constructor inputs,
editable overrides, exact resampled-course geometry and hash, solver and controller
settings, result status, and aligned telemetry with units and validity flags.
The status line shows the start of the record ID; comparison shows both IDs.
Files stay on your computer and are not added to Git. A record is evidence of
what the model calculated, not evidence that the real vehicle was calibrated.

For the result currently displayed, **Saved run details** opens a read-only,
selectable-text evidence window. It gives full record IDs and file paths,
profile and result status, source course and boundary status, solver path and
cell count, and AI assumption/ranking status when applicable. It includes both
cars after a comparison and follows the primary AI record's available trial
links. The window reports a missing or invalid linked file instead of treating
the link as a completed record. This viewer loads saved model records; it does
not rerun the lap or establish vehicle validation.

### Reopen a comparison

1. After **Run comparison**, choose **Open comparison…** beside **Verify
   saved lap…**. A new window starts with the two full IDs for the comparison
   on screen. **Copy IDs** puts A and B on separate lines. Keep them with
   your notes. **Saved run details** also lists the local filenames.
2. After restarting, choose **Open comparison…** again. Paste the IDs in
   order or use **Browse A…** and **Browse B…** to choose their JSON files
   in the local runs folder. Use the full IDs, not the shortened table
   labels. The reader uses the saved vehicle settings even if the Garage
   has changed.
3. Choose **Verify both**. Leave the window open while the desktop replays
   each lap using its saved controls. Read the two lap times in seconds,
   net energies in kWh and entry and exit speeds in m/s. The signed
   differences use B minus A. Reversing the selections reverses the signs.

Below **Shared start**, check the saved driver request, requested maximum
cell length in metres and assumed uniform road grip. The percentages refer
to the saved inputs. For example, a grip multiplier of 0.9 appears as 90%.
Different requested lengths can produce the same number of cells.
Changing the current desktop settings leaves this report unchanged.

If these inputs differ, the window lists the differing saved values for
A and B before running either replay. Choose a matching pair and verify
again. Other settings can also prevent comparison.

Use two completed v2 Centerline comparison laps from different profiles
with matching course, solver grid, driver request, road conditions and
explicit shared starting speed. Current records have 17 metrics, including
road grip. Early v2 comparisons saved before grip was recorded have 16.
Choose two records from the same format. The reader only accepts the
complete older format on both sides and displays the assumed grip of 1.0.
A replay that disagrees with the current model fails even for a valid old
file. The reader leaves both files unchanged.

Single-lap runs with independent starts,
AI trials and four-wheel lab records belong to their own replay tools.
If a selection is missing, damaged or incompatible, the last good report
stays on screen as **Previous verified comparison**. Correct the selection
and retry. This operation leaves your current simulation and files intact.

The report separates numerical agreement with the recorded model from
source and runtime provenance. Check each lap's sample count, metric errors
and tolerances before interpreting a difference. These are simulated
results. The file hashes describe the files read during verification.
Older lap files have no joint comparison ID, so successful replay alone
cannot establish that A and B were produced together.

### Check a single lap in Python

For a **completed v2 one-lap** record, an engineer can check the saved cell
commands against the current model without opening the GUI:

```python
from lapsim.experiments import (
    LapReplayTolerances, default_run_directory, replay_lap_record,
)

path = default_run_directory() / "<run_id>.json"
report = replay_lap_record(path, tolerances=LapReplayTolerances())
print(report.model_agreement, report.mismatch_reasons)
print(report.provenance_warnings)
for metric in report.metrics:
    print(metric.name, metric.maximum_absolute_error, metric.tolerance, metric.passed)
```

`Controls` stores all six requests as finite built-in floats before physics
and JSON storage. This gives live NumPy-generated requests and restored
requests the same scalar arithmetic. Earlier records preserve the outputs
of their original code; JSON does not retain the former scalar classes.
This policy does not rewrite historical records or resolve their replay
mismatches. Read numerical results and provenance warnings separately.

The checker verifies the record ID and embedded model/track data, restores
allowlisted vehicle constructor inputs, solves the saved path constraints,
and feeds each saved accepted-cell control command back through the endurance
model. It checks completed status and cell count, lap and total time, entry
and exit speed, net pack energy, final SOC, and aligned time, station, speed,
path-ceiling, and control traces. The default absolute limits are 0.01 s for
time, 0.01 m/s for speed, 0.00001 kWh for energy, 0.00001 SOC, and 1e-8 m
for station; recorded control channels must match exactly. The report separates
numerical agreement from source commit, dirty-worktree, Python, platform,
and dependency-version warnings. This check requires the installed model code
and supports neither older v1 records nor incomplete laps. Agreement means
the current code reproduced the saved model outputs, even for a diagnostic
AI run whose path audit failed. For a record
made with explicit controls, the event checks speed ceilings and both the
steering-requested and tire-achieved curvature against the prescribed cell
curvature. `EnduranceRunConfig.path_curvature_tolerance_per_m` defaults to
**1e-9 1/m**; a direct zero-steer circular lap fails this check. The replay
uses the same event gate. This cell check does not establish that integrated
x/y followed the plotted course or that the car stayed clear of boundaries.
The replay is not validation against a measured car or a complete
ghost/session workflow.

The synthetic pose preview retains each issued control and resulting planar
state in its `PoseDriverRun`, which can also be saved through
`PoseRunRecord.capture(run).save(path)` and reconstructed with
`PoseRunRecord.load(path)`. For engineering checks,
`replay_pose_driver(run, tolerances=PoseReplayTolerances())` reintegrates the
saved controls with the same four-wheel configuration and environment. Its
default absolute tolerances are **1e-8 m** for position, **1e-8 rad** for
heading, **1e-8 m/s** for body velocity, **1e-8 rad/s** for yaw rate, and
**1e-8 rad/s** for wheel speed. It also recomputes the recorded sample times,
path progress, cross-track and heading errors, local grip, assumed footprint
slack, projection validity, and stop status under explicit tolerances, and
checks road-validity agreement. This is numerical replay of a short synthetic
maneuver, distinct from the saved
v2 endurance-lap record replay and from a persistent full-session record.
The programmatic replay starts from the trace's recorded initial planar
state; the **pose record loader** additionally checks that the initial state
matches its saved course and offset settings. Neither establishes measured
corridor clearance.

### Four-wheel lab

**Four-wheel lab** opens a separate top-down, time-domain experiment. It
compares two allocations of the same total requested wheel torque on one
synthetic car and shows paths, yaw rate, four wheel-slip traces, and wheel
forces at a movable time cursor. Its white/black desktop controls allow
editing mass, yaw inertia, geometry, tire coefficients, steer, independent
wheel torques, world-frame wind, air density, synthetic drag area, base road
grip, and an optional rectangular lower-grip patch. It displays apparent airspeed,
aero force, and per-wheel grip multiplier. Each A/B experiment saves one
linked JSON record under `%LOCALAPPDATA%\LapSim\dynamics_runs`, including exact
inputs, trajectories, wheel forces, and equation residuals. Road coverage is
shown as assumed unless a validity domain is supplied through the Python API.
The lab is for torque-allocation and equation checks. It has no measured tire
map, dynamic load transfer, motor/inverter/pack limits, or team-car calibration,
and its results must not be treated as lap times. See
[Four-wheel dynamics](four_wheel_dynamics.md) for the equations and checks.

The lab needs a client area of at least **984 × 666 pixels**. Scroll the
left settings column to reach the tire and road inputs. **Compare A and B**
stays below that column. Choose it to run both trajectories. **Comparing**
counts completed steps for A and B. **Checking** counts the steps again
as the lab replays both trajectories against the inputs you started with.

Choose **Cancel** in the same spot before the save begins. Wait for the
button to return to **Compare A and B**. The previous plots and time cursor
stay in place, and you can retry with your current edits. During **Saving**,
let the save finish and check the reported ID or error. Closing the window
waits for the current operation, so use **Cancel** to stop it first.

Choose **Save draft** below **Compare A and B** to keep a snapshot and
continue editing. The UTC time confirms the save. Saving a draft leaves the
displayed comparison unchanged. If the plots show an earlier setup, the
**Inputs changed** notice stays visible. Each save creates a new file.

If you close a lab or exit LapSim with unsaved inputs, choose **Save draft**
to keep editing later, **Discard** to leave those edits behind, or **Cancel**
to stay open. Close waits for any active comparison to finish first. If you
cancelled a comparison, your edits still need a decision. When several labs
are open, cancelling the exit keeps them all open. Once you confirm all
choices, LapSim saves requested drafts before the Garage copy. If a later
write fails, the windows stay open and earlier completed saves remain on
disk. Retry without editing a saved draft to avoid making another copy.

To continue, open **Four-wheel lab → Drafts…**. Select a snapshot by its
UTC time, newest first. Scroll through the 35 inputs before you decide.
Quoted values preserve the text you typed, including a blank or unfinished
entry. On and Off show the checkbox states. **Cancel** closes the preview.
If the file is damaged, missing or changed after selection, select another
snapshot or reselect it to check the current file.

Choose **Resume in new lab** to open the previewed settings in a separate
window. It restores even unfinished input text and inactive grip settings.
Check the entries and choose **Compare A and B** to validate and run them.
The saved draft stays available. **Open saved A/B…** lists calculated
results separately.

After comparing, choose A or B under **Inspect car**
and move the time slider. Match the wheel labels to the car diagram. Resizing
the window keeps the selected car and sample. If you edit the inputs, the
plots still describe the last calculation until you compare again.

After closing and reopening the app, use **Four-wheel lab → Open saved A/B…**.
This window needs **920 × 640 pixels** inside its frame. The run ID has
its own row. Use the horizontal scrollbar under **Wheel forces** to see
the final columns without moving the time slider.
Select **Latest** for the newest file. To choose another, open **Recent…**
and double-check the full ID before pressing **Use ID**. This list shows
up to 50 local files in modification order. It works without the clipboard
or the system file dialog. For older files, use **Browse…** in the lab's
own folder or paste the full run ID. Choose **Verify and plot**. Check the ID above the plots against your
selection. A refused file leaves the last verified report and current setup
intact. Use **Copy ID** to reuse the ID in the entry. The two plotted paths
show position in metres. The yaw-rate comparison uses degrees per second,
with the final difference computed as B minus A.

During a long verification the status shows which trajectory is running and
how many simulation steps have finished. For example, **Verifying B ·
200/800 steps** means that A has finished replaying and B is a quarter of
the way through its saved controls. The final file check still has to pass.

Choose **Cancel** beside the status to stop verification. The lab waits
for the current step or file check and for the worker to exit before
enabling the controls again. **Verification cancelled.** leaves your edits,
saved files, previous plot and time cursor intact. Choose **Verify and plot**
to restart from A. If the result was already complete when you clicked,
the lab reports that outcome.

To try a variation, check the full ID in the verified summary and choose
**New comparison**. A separate lab opens with a copy of the verified
settings. Your first lab keeps its edits. An untouched copy closes
without a prompt. To keep a new result, choose **Compare A
and B** in the copy. Even unchanged inputs get a new record with its own
ID. Its summary shows **Settings copied from** and the original ID.

Editing the ID or failing verification disables the copy action. Verify
the intended file again to enable it. Setups that cannot be represented
exactly in the editor stay view-only. See [copying a verified setup](four_wheel_dynamics.md#copy-a-verified-setup).

Choose **Wheel forces** to inspect both allocations. The slider and
**Previous** and **Next** move through the saved samples. Wheel-frame
forces are in newtons, with positive forward and left directions. Grip
is a multiplier. The last state has no force evaluation. Step back once
for the last interval start. A failed file selection keeps the previous
cursor position, table and plots under their original run ID.

Switch to **Grip map** without moving the slider. Each panel follows one
car. The road rectangle stays fixed in world coordinates, so its edge
moves across the panel as the car drives through it. A tire changes
surface when its contact center crosses that edge. Step through a crossing
and compare the grip multiplier in **Wheel forces** at the same time.
At the final state you can still see tire positions from the saved pose.

Use **Next change** or **Previous change** to skip stretches of steady
grip. The cursor stops once for every sample with a change, even if
multiple tires change together. Read **Grip map** for the car, wheel and
old and new multipliers. The direction always follows increasing time.
On a uniform road both buttons stay disabled. The slider still works.

The team course file is a 989 m fused GNSS/corrected-IMU recording registered
to an earlier official centerline. It is not a surveyed ground-truth path or a
confirmed 2026–27 competition layout. Its source stores centerline geometry,
not course-width measurements.

## Model assumptions

The initial vehicle is a 2026 Toyota Prius LE FWD benchmark. Published Toyota
values seed its combined-system power rating, curb mass, overall dimensions,
wheelbase, and tire size. Since Toyota does not publish a single motor torque
curve for the hybrid system, the benchmark converts net system power into an
idealized one-motor FWD power envelope. This is not a calibrated Prius hybrid
model. The battery, tire grip, drag area, and some chassis values are modeling
assumptions; pack energy is therefore an equivalent-model output.

The core drivetrain supports front, rear, or all driven tires. The Prius
benchmark uses front drive. The source-backed TREV5 scenarios apply reviewed
mass/geometry inputs and optional aero inputs on a fresh repository vehicle;
other tire, motor, battery, and controls settings remain inherited model
assumptions. A future 2026–27 car needs its own confirmed configuration. Do
not infer its motor count or electrical layout from these partial scenarios.

## Numerical method

For every distance cell, the existing vehicle model solves the longitudinal
force balance including aero drag, rolling resistance, tire force limits, and
equivalent rotating mass. Cell time is calculated from constant-acceleration
kinematics. The path solver first finds tire-limited corner speeds, then
performs cyclic backward braking passes. The endurance controller reduces
drive torque or brakes to stay below those path-speed ceilings.

The fused course's default solver grid resamples curvature by a
distance-weighted mean. This
preserves integrated signed curvature over the lap; x/y coordinates are
interpolated at the new cell boundaries. A new global grid can average across
old curvature discontinuities, changing the squared-curvature demand used by
the tire model. For a diagnostic refinement of an existing `SpatialTrack`, the
programmatic `track.refine(maximum_cell_length_m)` instead splits each original
cell, retains every old boundary and its piecewise-constant curvature, and
interpolates interior x/y points along the old chord. It preserves track
length, each original cell's signed turn, and its length-weighted squared
curvature, with a 100,000-cell safety cap. This chord-linear QA method remains
unchanged; it does not perform either synthetic course's analytic subarc
subdivision or certify geometric consistency. It does not change the desktop's
default grid or repair an inconsistent source map. Grid spacing still affects
the speed-envelope and cell integration, so resolution checks remain
necessary. The Prius benchmark is for software demonstration and input
checking, not engineering sign-off.

The supplied ENME408 research report motivates a separate time-domain
four-wheel model rather than changing this prescribed-path solver into a
torque-vectoring claim. The lap and dynamics calculations currently answer
different questions; no motor or battery controller connects them yet.
