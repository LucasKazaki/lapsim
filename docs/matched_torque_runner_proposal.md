# Registered matched torque-control course runner

**Status: source-only proposal, 2 December 2026.** No simulator rollout was
launched for this proposal. No runner is registered by this document, and no
result, replay, vehicle validation or competition score is claimed.

## Purpose

Add a narrow registered entry point for two torque-allocation strategies on
one unchanged, synthetic course. Keep preparation, registration, execution,
result verification and publication distinct. The first eligible experiment is
a stock rear-drive synthetic comparison; it is not a substitute for the
standing-start AWD skidpad objective.

The existing [rear-drive control study](closed_loop_lab.md) already performs
equal-split and traction-limited comparisons with a common 1-second synthetic
maneuver, but it does not time a course. The legacy
[`controller_tournament`](../src/lapsim/experiments/controller_tournament.py)
search runs multiple scenarios and tunes additional parameters. The documented
[guarded course acceptance](public_courses_20261026.md) runs one fixed
strategy. None is an existing registered two-strategy course entry point.

The stock [`tournament_rollout`](../src/lapsim/experiments/tournament_rollout.py)
API provides the underlying synthetic course physics, fixed feedback driver
and allocation alternatives. Its direct Python call is not a replacement for
registration. [Draft PR #175](https://github.com/LucasKazaki/lapsim/pull/175)
separately restricts configured physical-finish mode to the exact original
synthetic stadium and reference controller. This proposal does not change or
relax that mode or its guards.

## First proposed fixture

Freeze the stock `TRAIN[0]` case at public source
`6d6f355221c66047a83003ff6ccc8ccc63467c75`:

| Input | Both arms |
|---|---|
| Model/topology | Existing powered four-wheel plant; `synthetic_rwd`, two independent rear actuators; not calibrated team hardware |
| Course | `Case("train_dry")`, stock stadium, 98.83185307179559 m; assumed corridor, no official gates |
| Course geometry SHA-256 | `746ccc5abed820d155b3853a19f869202744921801a8fd1083deac2fd226ada7` |
| Start | Legacy flying start, 5 m/s; same explicit source initial state, zero initial offset, yaw integral and actuator memory |
| Grip and pack | Grip 1.0, no patch, SOC 0.7, 580 V; stock synthetic profile parameters |
| Brake/regen/temperature | Both regen available and friction fallback enabled; 40 °C; existing stock acceptance and physical constraints |
| Driver | Same stock pure-pursuit feedback policy and source; cruise 9 m/s, identical settings and model, not the newer frozen native driver |
| Clocks | Original 10 ms controller, 50 ms feedback driver, 50 ms one-lap logging; unchanged adaptive plant step limits |
| Inputs and bounds | No physical/parameter overrides, custom plant, configured profile, random injected disturbances, reverse or mirror |
| Termination | One projected-course lap with its original 30 s simulated-time and integration-work limits; no new or unequal cutoff |

Arm A uses `Controller("fixed")`. Arm B uses
`replace(arm_a, philosophy="traction")`. All other controller fields,
including drive scale, slip target, yaw gains and regen policy, are identical.
A feedback driver can respond differently when the plant behaves differently;
the policy and initial state stay pinned, not its replayed pedal samples.
Report actual proposed, limited and achieved commands separately, and retain
any inactive-controller or identical-result outcome.

### Offline manifest check

Using existing stock `TRAIN[0]`, `course_for`, `fixture`,
`controller_tournament.sources()` and `canonical()` functions, preparation
read the course and model/driver configuration without advancing the plant.
The proposed canonical JSON object for each arm contains keys
`source_commit`, `source_files`, `case`, `profile`, `geometry_sha256`,
`car`, `actuation`, `driver`, `parameter_overrides` and `controller`;
the original stock fixture and 16 source-file SHA-256 values are used.
The preparation result differs only at `controller.philosophy` and has:

- Fixed-arm proposal SHA-256:
  `d3fafad51be8c444ebd6b3ccbef8a081acf74634504e5fb5d67663c8ef51ee53`
- Traction-arm proposal SHA-256:
  `7cf6db974bfeb3c65b68cab1da3630c8c98fd36db7f5b5d0942016f55266c2aa`

These hashes bind a **proposed configuration**, not an admitted run, a
registration permit or a result. A future implementation must construct and
validate the full effective execution manifest, including the initial state,
environment, clocks, pinned interpreter/dependencies and finish policy, before
launch and compare the same information against both returned records.

## Smallest implementation increment

1. Expose a preparation-only function and a distinct guarded runner entry
   point for exactly this fixed pair. Reuse the existing source validators,
   canonical serialization, source identity and stock rollout; do not add
   a search mode or configurable physics overrides. Reject any extra input
   or mismatch outside the one allowed strategy field.
2. Integrate with the existing runner authority, not a new self-issued
   permit. Before any worker launch, validate the authority's exact
   registered source/tree, command, environment, fixture, driver, pair hashes
   and resource/termination policy. If the authority is unavailable, expired,
   not verified, or admits only one arm or a different topology, stop before
   process creation. A hash or a user-editable Boolean is not authorization.
3. Execute the two validated arms independently under the unchanged registered
   resource guards and identical source stopping criteria. Preserve each
   original raw result, terminal status, telemetry, source and configuration
   hashes and guard receipts; no silent retry, alternate backend or changed
   cutoff for one arm. Repeat the pair with the same inputs if authorized and
   practical. A failed or uncompleted arm remains visible with no score.
4. At readback, compare actual `case`, `car`, `actuation`, `topology`,
   `driver`, `environment`, `course`, `clocks` and overrides. Recompute the
   two configuration and result hashes. Display observed lap time only for
   eligible projected completions, alongside net energy, slip, work, limits,
   commands and failure reasons. No claim of official points, new skidpad data
   or the driver's physical finish.
5. Only after the pair passes accepted-result and provenance review, project
   the recorded samples using a source-matched viewer/export contract and
   render a video from those traces. Label it a **synthetic rear-drive stadium
   comparison (flying start; projected finish)**, preserving the separate
   historical October R11 replay. Do not publish a fabricated recording.

## Acceptance tests before registration

| Test | Required observation |
|---|---|
| Pair and identity | Two independently built manifests differ only at `controller.philosophy`; precise source, geometry, driver, effective plant and limits match. |
| Mutation | Changes to topology, any physical parameter, seed/realization, driver, geometry, clocks, start, regen/fallback, stop policy, extra keys or strategy tuning are rejected. |
| Admission | Missing, wrong-source, expired, single-arm or unverified authority leaves the plant process unstarted. An ordinary mock registry may test denial, not grant real authority. |
| Resource and failures | Both arms use the same registered guard and unchanged numerical stop criteria; no-score results and raw failure rows are retained. |
| Readback | Actual result inputs match the prepared manifests; raw/result hashes and telemetry are retained; unexpected or mismatched receipt prevents publication. |
| Repeat and replay | A permitted repeated pair agrees under the declared determinism contract, or differences are reported. Renderer consumes actual trace samples only and displays the fixture and strategy identity. |

The owner of the existing registered runner is the acceptance authority for
the execution increment. Registration cannot be inferred from this proposal,
the public source tree, prior RWD evidence or a passed source-only test.

## Separate AWD physical-finish work

The original standing-start AWD/skidpad question requires its own independently
reviewed and registered driver, fixture and finish policy, with equal
front/rear requested allocation and only the torque-control technique changed.
The stock legacy runner and this RWD proposal do not establish that capability.
Any later AWD pair must verify its own topology, same driver artifact,
requested split and actual actuator-limited split, start, clock, rules and
accepted physical gate/finish contract. Do not extend PR #175 by removing its
reference-only restriction or retroactively label a projected completion as
an official skidpad result.
