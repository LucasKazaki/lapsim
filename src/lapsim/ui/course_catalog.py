"""Explicit desktop course choices and their data provenance.

The shipped fused endurance course remains the default. Both optional analytic
courses are synthetic calculation examples, not surveyed Racing Terps courses
or sources of measured track boundaries.
"""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from math import pi
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory

from lapsim.courses.course_bundle import CourseBundle, course_geometry_sha256
from lapsim.courses.spatial_track import SpatialTrack
from lapsim.courses.solver_grid import resolve_solver_grid, solver_grid_cell_count
from lapsim.courses.track import Curve, Straight, Track

from .simulation import ENDURANCE_TRACK_PATH, load_team_endurance_track


@dataclass(frozen=True, slots=True)
class CourseSpec:
    """Immutable display metadata and starting AI corridor assumptions."""

    course_id: str
    label: str
    description: str
    synthetic: bool
    default_ai_half_width_m: float
    default_ai_vehicle_width_m: float
    default_ai_margin_m: float


DEFAULT_COURSE_ID = "team_endurance_fused_gnss_imu"
SYNTHETIC_DEMO_COURSE_ID = "synthetic_rounded_rectangle_v1"
SYNTHETIC_FSAE_COURSE_ID = "synthetic_fsae_endurance_style_v1"
IMPORTED_COURSE_PREFIX = "imported:"
MAX_SAVED_COURSE_FILES = 64

COURSE_OPTIONS: tuple[CourseSpec, ...] = (
    CourseSpec(
        course_id=DEFAULT_COURSE_ID,
        label="Fused GNSS/IMU · default",
        description=(
            "Shipped 989 m distance-indexed endurance data. Its fused x/y map "
            "and curvature are not one geometrically consistent path. No "
            "surveyed boundaries are included; the ±2.0 m AI half-width is "
            "only a user-editable scenario assumption."
        ),
        synthetic=False,
        default_ai_half_width_m=2.0,
        default_ai_vehicle_width_m=1.8,
        default_ai_margin_m=0.2,
    ),
    CourseSpec(
        course_id=SYNTHETIC_DEMO_COURSE_ID,
        label="Synthetic loop · AI demo",
        description=(
            "Synthetic closed calculation course: two 40 m and two 20 m "
            "straights joined by four 12 m radius quarter-circle arcs. "
            "The starting ±3.0 m AI half-width is a user-editable assumed "
            "demonstration corridor, not a surveyed Racing Terps boundary or "
            "Formula SAE event map."
        ),
        synthetic=True,
        default_ai_half_width_m=3.0,
        default_ai_vehicle_width_m=1.8,
        default_ai_margin_m=0.2,
    ),
    CourseSpec(
        course_id=SYNTHETIC_FSAE_COURSE_ID,
        label="Synthetic FSAE-style · practice",
        description=(
            "Analytic 817.08 m closed practice lap inspired by the 2027 "
            "Formula SAE endurance layout guidance: 60 m and 45 m straights "
            "with alternating 15 m radius turns. The starting ±3.0 m AI "
            "half-width is a user-editable assumption. No surveyed course or "
            "cone boundaries, passing zones, official event layout, or claim "
            "of rule compliance."
        ),
        synthetic=True,
        default_ai_half_width_m=3.0,
        default_ai_vehicle_width_m=1.8,
        default_ai_margin_m=0.2,
    ),
)


def _synthetic_demo_track(maximum_cell_length_m: float) -> SpatialTrack:
    segments = []
    for straight_length_m in (40.0, 20.0, 40.0, 20.0):
        segments.extend((
            Straight(straight_length_m),
            Curve(radius_m=12.0, span_rad=pi / 2.0),
        ))
    return SpatialTrack.from_track(
        Track.from_segments(segments),
        maximum_cell_length_m=maximum_cell_length_m,
    )


def _synthetic_fsae_track(maximum_cell_length_m: float) -> SpatialTrack:
    # Four copies each turn 90 degrees; rotational symmetry closes the lap.
    # The left/right pair forms a chicane, followed by a quarter-turn left corner.
    # This is an analytic practice shape, not a competition course survey.
    motif = (
        Straight(60.0),
        Curve(radius_m=15.0, span_rad=pi / 6.0),
        Straight(45.0),
        Curve(radius_m=15.0, span_rad=-pi / 6.0),
        Straight(60.0),
        Curve(radius_m=15.0, span_rad=pi / 2.0),
    )
    return SpatialTrack.from_track(
        Track.from_segments(motif * 4),
        maximum_cell_length_m=maximum_cell_length_m,
        close_geometry=False,
    )


def load_course(course_id: str = DEFAULT_COURSE_ID) -> SpatialTrack:
    """Load one named course without silently substituting another source."""

    if course_id == DEFAULT_COURSE_ID:
        return load_team_endurance_track()
    if course_id == SYNTHETIC_DEMO_COURSE_ID:
        return _synthetic_demo_track(0.5)
    if course_id == SYNTHETIC_FSAE_COURSE_ID:
        return _synthetic_fsae_track(0.5)
    raise ValueError(f"Unknown course ID: {course_id!r}")


def imported_course_spec(bundle: CourseBundle) -> CourseSpec:
    """Expose one validated bundle revision as an explicit desktop choice."""

    boundary_note = (
        "Its source-relative per-cell widths are retained with provenance, "
        "but optional AI still uses an editable uniform assumed corridor: "
        "the planner changes the reference geometry and has no verified "
        "width-frame transformation yet."
        if bundle.source_cell_corridor is not None else
        "No measured boundaries are included; AI widths remain "
        "user-editable assumptions, not surveyed track clearance."
    )
    return CourseSpec(
        course_id=f"{IMPORTED_COURSE_PREFIX}{bundle.catalog_id}",
        label=(
            f"Imported · {bundle.label[:42]} · {bundle.revision[:16]} · "
            f"{bundle.bundle_sha256[:8]}"
        ),
        description=(
            f"Imported {bundle.catalog_id}: {bundle.description} "
            "The solver x/y, distance, and curvature pass a numerical arc "
            f"coherence check. {boundary_note}"
        ),
        synthetic=bundle.synthetic,
        default_ai_half_width_m=bundle.default_ai_half_width_m,
        default_ai_vehicle_width_m=bundle.default_ai_vehicle_width_m,
        default_ai_margin_m=bundle.default_ai_margin_m,
    )


class ImportedCourseError(ValueError):
    """A portable copy needs attention in the courses folder, not in the setup."""

    def status(self) -> str:
        """Short version for the desktop status bar after the preview closes."""
        problem = str(self).removesuffix(_RECOVERY).strip()
        if "conflicts" in problem:
            problem = "Course conflicts found."
        return f"{problem} Check courses against a trusted backup."


_RECOVERY = (
    "Check the courses folder against a trusted backup. Move suspect copies "
    "aside before importing the original again. Use a new revision for edits."
)


def _conflict(course_id: str) -> str:
    return f"{course_id} conflicts with another saved bundle. All copies skipped. {_RECOVERY}"


def _folder_info(directory: Path) -> os.stat_result:
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ImportedCourseError(f"Expected a local folder without links. {_RECOVERY}")
    return info


def _file_info(path: Path) -> os.stat_result:
    if os.name == "nt" and ":" in path.name:
        raise ImportedCourseError("Select a standalone course file.")
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ImportedCourseError("Expected a single, regular course file without links.")
    return info


def load_course_import(path: Path) -> CourseBundle:
    """Read a standalone manifest, checking the file and its immediate directory."""
    folder = _folder_info(path.parent)
    before = _file_info(path)
    bundle = CourseBundle.load(path)
    after = _file_info(path)
    if (not os.path.samestat(folder, _folder_info(path.parent))
            or not os.path.samestat(before, after) or before.st_size != after.st_size
            or before.st_mtime_ns != after.st_mtime_ns or before.st_ctime_ns != after.st_ctime_ns):
        raise ImportedCourseError("Course file changed while opening. Try again.")
    return bundle


@dataclass
class _Catalog:
    paths: list[Path]
    bundles: dict[str, CourseBundle]
    conflicts: set[str]
    warnings: list[str]

    def check(self, course_id: str, destination: Path) -> bool:
        if course_id in self.conflicts:
            raise ImportedCourseError(_conflict(course_id))
        saved = self.bundles.get(course_id)
        if saved is not None and saved.bundle_sha256 == destination.stem:
            return True
        if destination in self.paths:
            raise ImportedCourseError(f"The imported course has changed. {_RECOVERY}")
        if saved is not None:
            raise ImportedCourseError(f"{course_id} conflicts with the saved course. {_RECOVERY}")
        return False


def _scan(directory: Path) -> _Catalog:
    """Count all JSON entries, but admit only unambiguous, validated revisions."""
    catalog = _Catalog([], {}, set(), [])
    try:
        _folder_info(directory)
    except FileNotFoundError:
        return catalog
    with os.scandir(directory) as entries:
        for entry in entries:
            if entry.name.lower().endswith(".json"):
                catalog.paths.append(Path(entry.path))
                if len(catalog.paths) > MAX_SAVED_COURSE_FILES:
                    raise ImportedCourseError(
                        f"Saved course catalog exceeds {MAX_SAVED_COURSE_FILES} JSON files. "
                        "Move unused files out of courses before reopening."
                    )
    for path in sorted(catalog.paths):
        try:
            bundle = load_course_import(path)
            if path.name != f"{bundle.bundle_sha256}.json":
                raise ValueError("filename does not match validated bundle hash")
        except (OSError, ValueError, TypeError) as error:
            name = path.name if path.name.isprintable() else ascii(path.name)
            reason = "unreadable course bundle" if isinstance(error, OSError) else str(error)
            catalog.warnings.append(f"{name}: {reason}")
            continue
        course_id = f"{IMPORTED_COURSE_PREFIX}{bundle.catalog_id}"
        if course_id in catalog.conflicts:
            continue
        if course_id in catalog.bundles:
            del catalog.bundles[course_id]
            catalog.conflicts.add(course_id)
            catalog.warnings.append(_conflict(course_id))
        else:
            catalog.bundles[course_id] = bundle
    return catalog


def load_imported_course_catalog(
    directory: Path,
) -> tuple[dict[str, CourseBundle], tuple[str, ...]]:
    """Startup keeps built-in courses available even if the catalog is unreadable."""
    try:
        catalog = _scan(directory)
    except (OSError, ImportedCourseError) as error:
        return {}, (f"Saved course catalog could not be read: {error}",)
    return catalog.bundles, tuple(catalog.warnings)


def check_course_copy(directory: Path, course_id: str, bundle: CourseBundle | None) -> None:
    """Recheck the entire ID/revision group on setup preview and approval."""
    catalog = _scan(directory)
    if bundle is None:
        if course_id in catalog.conflicts:
            raise ImportedCourseError(_conflict(course_id))
        raise ImportedCourseError(f"The course is no longer available. {_RECOVERY}")
    if not catalog.check(course_id, directory / f"{bundle.bundle_sha256}.json"):
        raise ImportedCourseError(f"The imported course is missing. {_RECOVERY}")


def keep_course_copy(directory: Path, bundle: CourseBundle) -> None:
    """Reuse matching content unchanged, or publish one complete, new local file."""
    course_id = f"{IMPORTED_COURSE_PREFIX}{bundle.catalog_id}"
    target = directory / f"{bundle.bundle_sha256}.json"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    owner = _folder_info(directory)
    try:
        target.lstat()
    except FileNotFoundError:
        pass
    else:
        check_course_copy(directory, course_id, bundle)
        return
    with TemporaryDirectory(dir=directory, prefix=".import-") as work:
        stage = bundle.save(Path(work) / "course")
        if (load_course_import(stage).bundle_sha256 != bundle.bundle_sha256
                or not os.path.samestat(owner, _folder_info(directory))):
            raise ImportedCourseError("Course changed while saving. Try again.")
        # Check siblings after staging, including another hash for this revision.
        catalog = _scan(directory)
        if catalog.check(course_id, target):
            return
        if len(catalog.paths) >= MAX_SAVED_COURSE_FILES:
            raise ImportedCourseError(
                f"Saved course catalog is limited to {MAX_SAVED_COURSE_FILES} JSON files."
            )
        # Windows rename and POSIX link both fail if another writer got there first.
        try:
            if os.name == "nt":
                os.rename(stage, target)
            else:
                os.link(stage, target, follow_symlinks=False)
        except FileExistsError as exc:
            raise ImportedCourseError(f"The imported course has changed. {_RECOVERY}") from exc
    check_course_copy(directory, course_id, bundle)


def course_source_metadata(
    spec: CourseSpec, source_track: SpatialTrack, *,
    bundle: CourseBundle | None = None,
) -> dict[str, object]:
    """Freeze source identity separately from the eventual solver-grid hash."""

    geometry_hash = course_geometry_sha256(source_track)
    common: dict[str, object] = {
        "metadata_version": 1,
        "selected_course_id": spec.course_id,
        "source_geometry_sha256": geometry_hash,
        "source_geometry_hash_scope": (
            "canonical loaded closed/distance_m/x_m/y_m/curvature_per_m"
        ),
        "boundary_status": "absent",
    }
    if bundle is not None:
        if (
            spec.course_id != f"{IMPORTED_COURSE_PREFIX}{bundle.catalog_id}"
            or source_track != bundle.track
            or geometry_hash != bundle.geometry_sha256
        ):
            raise ValueError("Imported course does not match its validated bundle")
        manifest = bundle.to_dict()
        common["metadata_version"] = 2 if bundle.schema_version == 2 else 1
        common["boundary_status"] = bundle.boundary_status
        common.update({
            "source_kind": bundle.source_kind,
            "revision": bundle.revision,
            "bundle_id": bundle.catalog_id,
            "bundle_sha256": bundle.bundle_sha256,
            "bundle_hash_scope": (
                f"canonical validated v{bundle.schema_version} "
                "course-bundle manifest"
            ),
            "loaded_bundle_file_sha256": bundle.source_file_sha256,
            "declared_source_sha256": manifest["provenance"]["source_sha256"],
            "coordinate_frame": manifest["coordinate_frame"],
            "travel_direction": bundle.travel_direction,
        })
        if bundle.source_cell_corridor is not None:
            corridor = bundle.source_cell_corridor
            common["source_cell_corridor"] = {
                "status": corridor.status,
                "reference_geometry_sha256": corridor.reference_geometry_sha256,
                "corridor_sha256": corridor.corridor_sha256,
                "source_name": corridor.source_name,
                "source_sha256": corridor.source_sha256,
                "coordinate_model": "left_right_normal_offsets_from_source_geometry",
                "used_by_ai_planner": False,
                "reason_not_used": (
                    "AI planner smooths and resamples the source reference; "
                    "a certified width-frame transformation is not implemented"
                ),
            }
        return common
    if spec.course_id == DEFAULT_COURSE_ID:
        if source_track != load_team_endurance_track():
            raise ValueError("Fused course source does not match the catalog")
        sidecar = ENDURANCE_TRACK_PATH.with_suffix(".json")
        common.update({
            "source_kind": "recorded_fusion_unverified",
            "revision": "legacy_unversioned",
            "bundle_id": None,
            "bundle_sha256": None,
            "bundle_hash_scope": None,
            "source_artifact_sha256": {
                "fused_csv": sha256(ENDURANCE_TRACK_PATH.read_bytes()).hexdigest(),
                "fusion_metadata_json": sha256(sidecar.read_bytes()).hexdigest(),
            },
            "coordinate_frame": "legacy_map_registered_xy_unknown_origin",
        })
        return common
    if spec.course_id == SYNTHETIC_DEMO_COURSE_ID:
        if source_track != _synthetic_demo_track(0.5):
            raise ValueError("Synthetic course source does not match the catalog")
        common.update({
            "source_kind": "synthetic",
            "revision": "generator_v1",
            "bundle_id": None,
            "bundle_sha256": None,
            "bundle_hash_scope": None,
            "source_generator": "lapsim.ui.course_catalog._synthetic_demo_track",
            "coordinate_frame": "analytic_local_cartesian_xy_m",
        })
        return common
    if spec.course_id == SYNTHETIC_FSAE_COURSE_ID:
        if source_track != _synthetic_fsae_track(0.5):
            raise ValueError("Synthetic course source does not match the catalog")
        common.update({
            "source_kind": "synthetic",
            "revision": "generator_v1",
            "bundle_id": None,
            "bundle_sha256": None,
            "bundle_hash_scope": None,
            "source_generator": "lapsim.ui.course_catalog._synthetic_fsae_track",
            "coordinate_frame": "analytic_local_cartesian_xy_m",
            "design_reference": (
                "2027 Formula SAE Rules v1.0, D.12.2.2; layout inspiration only"
            ),
            "design_reference_url": (
                "https://www.fsaeonline.com/cdsweb/gen/DownloadDocument.aspx?"
                "DocumentID=da79bcb4-0935-4f7b-83d7-0dbb8ce68d38"
            ),
        })
        return common
    raise ValueError(f"Unknown course ID: {spec.course_id!r}")


def _uses_coherent_arcs(course_id: str, source_track: SpatialTrack) -> bool:
    if course_id in (SYNTHETIC_DEMO_COURSE_ID, SYNTHETIC_FSAE_COURSE_ID):
        if source_track != load_course(course_id):
            raise ValueError("Synthetic course source does not match the catalog")
        return True
    if course_id == DEFAULT_COURSE_ID:
        if source_track != load_team_endurance_track():
            raise ValueError("Fused course source does not match the catalog")
        return False
    if course_id.startswith(IMPORTED_COURSE_PREFIX) and len(course_id) > len(IMPORTED_COURSE_PREFIX):
        return True
    raise ValueError(f"Unknown course ID: {course_id!r}")


def solver_cell_count_for_course(
    course_id: str, source_track: SpatialTrack, maximum_cell_length_m: float,
) -> int:
    """Count the shared effective grid after validating its course identity."""
    return solver_grid_cell_count(source_track, maximum_cell_length_m,
                                  coherent_arcs=_uses_coherent_arcs(course_id, source_track))


def solver_track_for_course(
    course_id: str, source_track: SpatialTrack, maximum_cell_length_m: float,
) -> SpatialTrack:
    """Resolve the same coherent/fused grid used by every execution adapter."""
    return resolve_solver_grid(source_track, maximum_cell_length_m,
                               coherent_arcs=_uses_coherent_arcs(course_id, source_track))


__all__ = [
    "CourseSpec", "COURSE_OPTIONS", "DEFAULT_COURSE_ID", "IMPORTED_COURSE_PREFIX",
    "MAX_SAVED_COURSE_FILES", "load_imported_course_catalog", "load_course_import",
    "ImportedCourseError", "keep_course_copy", "check_course_copy",
    "SYNTHETIC_DEMO_COURSE_ID", "SYNTHETIC_FSAE_COURSE_ID",
    "load_course", "imported_course_spec",
    "course_source_metadata",
    "solver_cell_count_for_course",
    "solver_track_for_course",
]
