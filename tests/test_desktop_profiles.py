"""Desktop profile persistence and comparable lap-number extraction."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from lapsim.events.endurance import EnduranceRunResult
from lapsim.ui.comparison import summarize_lap
from lapsim.ui.garage import ProfileStore
from lapsim.ui.presets import VehicleSetup


class DesktopProfileTests(TestCase):
    def test_invalid_vehicle_draft_identifies_field_and_preserves_inputs(self) -> None:
        import tkinter as tk

        from lapsim.ui.app import LapSimDesktop
        from lapsim.ui.course_catalog import COURSE_OPTIONS, SYNTHETIC_DEMO_COURSE_ID, load_course
        from lapsim.ui.garage import CAR_INPUT_KEYS

        tcl = tk.Tcl()
        app = object.__new__(LapSimDesktop)
        app.profile_var = tk.StringVar(tcl, value="Prius")
        app.profile_display_to_id = {"Prius": "prius_2026_le"}
        app.course_spec = next(c for c in COURSE_OPTIONS if c.course_id == SYNTHETIC_DEMO_COURSE_ID)
        app.track = load_course(app.course_spec.course_id)
        setup = VehicleSetup(torque_request_fraction=0.8)
        app.inputs = {k: tk.StringVar(tcl, value=str(getattr(setup, k))) for k in CAR_INPUT_KEYS}
        app.inputs["torque_request_percent"] = tk.StringVar(tcl, value="80")
        app.inputs["solver_step_m"] = tk.StringVar(tcl, value="1")
        for key, bad, label in (
            ("mass_kg", "", "Mass (kg)"),
            ("peak_power_kw", "nan", "Net system power (kW)"),
            ("wheelbase_m", "1e500", "Wheelbase (m)"),
            ("tire_radius_m", "0", "Tire radius (m)"),
            ("tire_mu", "-0.1", "Tire friction μ"),
            ("drag_area_m2", "0.8 m²", "Drag area CdA (m²)"),
            ("top_speed_kph", "inf", "Speed limit (km/h)"),
        ):
            with self.subTest(key=key):
                app.inputs[key].set(bad)
                with self.assertRaises(ValueError) as raised:
                    app._read_run_inputs()
                self.assertIn(label, str(raised.exception))
                self.assertIn("positive", str(raised.exception))
                self.assertEqual(app.inputs[key].get(), bad)
                app.inputs[key].set(str(getattr(setup, key)))
                self.assertEqual(app._read_run_inputs(), (setup, 1.0, 0.8))

    def test_non_file_is_never_a_writable_profile_store(self) -> None:
        with TemporaryDirectory() as directory:
            store = ProfileStore(Path(directory) / "profiles.json")
            store.path.mkdir()
            with self.assertRaises(ValueError):
                store.list_profiles()
            with self.assertRaises(ValueError):
                store.save("Test", VehicleSetup())
            self.assertTrue(store.path.is_dir())

    def test_boolean_mass_cannot_be_saved_as_one_kg(self) -> None:
        with TemporaryDirectory() as directory:
            store = ProfileStore(Path(directory) / "profiles.json")
            with self.assertRaises(ValueError):
                store.save("Invalid", VehicleSetup(mass_kg=True))
            self.assertFalse(store.path.exists())

    def test_unreadable_profile_file_is_not_a_new_garage(self) -> None:
        with TemporaryDirectory() as directory:
            store = ProfileStore(Path(directory) / "profiles.json")
            self.assertEqual(store.list_profiles(), ())
            saved = store.save("Original", VehicleSetup())
            original = store.path.read_bytes()
            with patch.object(Path, "read_text", side_effect=PermissionError("unreadable")):
                with self.assertRaises(PermissionError):
                    store.list_profiles()
                with self.assertRaises(PermissionError):
                    store.save("Another", VehicleSetup())
                with self.assertRaises(PermissionError):
                    store.delete(saved.profile_id)
            self.assertEqual(store.path.read_bytes(), original)

    def test_invalid_profile_store_never_loses_existing_records(self) -> None:
        with TemporaryDirectory() as directory:
            store = ProfileStore(Path(directory) / "profiles.json")
            saved = store.save("Original", VehicleSetup())
            original = store.path.read_bytes()
            first = json.loads(original)["profiles"][0]
            second = dict(first, name="Other", profile_id="user:second")

            def pair(**changes):
                return json.dumps({
                    "schema_version": 1, "profiles": [first, {**second, **changes}],
                }).encode()

            invalid = {
                "empty": b"",
                "utf8": b"\xff",
                "array": b"[]",
                "bool version": b'{"schema_version":true,"profiles":[]}',
                "duplicate key": b'{"schema_version":1,"profiles":[1],"profiles":[]}',
                "duplicate name": pair(name=" ORIGINAL "),
                "duplicate id": pair(profile_id=saved.profile_id),
                "unusable label": pair(name="\ud800"),
                "unknown field": pair(extra="would be dropped"),
            }
            for case, value in {
                "true": True, "false": False, "null": None, "numeric text": "1500",
                "huge": 10**400, "infinite": float("inf"), "zero": 0,
            }.items():
                invalid[case] = pair(inputs={**saved.inputs, "mass_kg": value})
            for case, payload in invalid.items():
                with self.subTest(case=case):
                    store.path.write_bytes(payload)
                    with self.assertRaises(ValueError):
                        store.list_profiles()
                    with self.assertRaises(ValueError):
                        store.save("Another", VehicleSetup())
                    with self.assertRaises(ValueError):
                        store.delete(saved.profile_id)
                    self.assertEqual(store.path.read_bytes(), payload)
            store.path.write_bytes(original)
            self.assertEqual(store.list_profiles(), (saved,))

    def test_saved_setup_round_trips_without_run_settings(self) -> None:
        with TemporaryDirectory() as directory:
            store = ProfileStore(Path(directory) / "profiles.json")
            setup = VehicleSetup(mass_kg=1500.0, torque_request_fraction=0.35)
            saved = store.save("Prius load case", setup)

            reloaded = ProfileStore(store.path).list_profiles()
            self.assertEqual(len(reloaded), 1)
            self.assertEqual(reloaded[0].profile_id, saved.profile_id)
            self.assertEqual(reloaded[0].setup(0.8).mass_kg, 1500.0)
            self.assertEqual(reloaded[0].setup(0.8).torque_request_fraction, 0.8)

            with self.assertRaisesRegex(ValueError, "already has that name"):
                store.save("prius load case", setup)
            store.delete(saved.profile_id)
            self.assertEqual(store.list_profiles(), ())

    def test_lap_summary_uses_same_distance_and_telemetry_for_comparison(self) -> None:
        result = EnduranceRunResult(
            completed_laps=1,
            driving_time_s=10.0,
            lap_times_s=(10.0,),
            pack_energy_kwh=0.2,
            final_state_of_charge=0.8,
            failure_reason=None,
            telemetry={
                "vehicle.speed_mps": (0.0, 5.0, 10.0),
                "vehicle.lateral_acceleration_mps2": (0.0, -9.80665, 1.0),
            },
        )
        summary = summarize_lap(result, 100.0)
        self.assertAlmostEqual(summary.lap_time_s, 10.0)
        self.assertAlmostEqual(summary.peak_speed_kph, 36.0)
        self.assertAlmostEqual(summary.average_speed_kph, 36.0)
        self.assertAlmostEqual(summary.distance_m, 100.0)
        self.assertAlmostEqual(summary.pack_energy_kwh, 0.2)
        self.assertAlmostEqual(summary.peak_lateral_g, 1.0)

    def test_lap_summary_includes_rolling_start_in_peak_speed(self) -> None:
        result = EnduranceRunResult(
            completed_laps=1,
            driving_time_s=10.0,
            lap_times_s=(10.0,),
            pack_energy_kwh=0.2,
            final_state_of_charge=0.8,
            failure_reason=None,
            telemetry={
                "vehicle.speed_mps": (10.0, 8.0),
                "vehicle.lateral_acceleration_mps2": (0.0, 0.0),
            },
            starting_speed_mps=20.0,
            ending_speed_mps=8.0,
        )

        summary = summarize_lap(result, 100.0)

        self.assertAlmostEqual(summary.peak_speed_kph, 72.0)


class ProfileCopyTests(TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = ProfileStore(Path(directory.name) / "profiles.json")
        self.car = VehicleSetup(
            mass_kg=1500.125, peak_power_kw=144.665775168, wheelbase_m=2.75123456789,
            tire_radius_m=0.3175, tire_mu=0.901, drag_area_m2=0.57654,
            top_speed_kph=172.25, torque_request_fraction=0.35,
        )

    def test_first_copy_checks_exact_values_without_run_settings(self) -> None:
        from lapsim.ui.garage import save_profile_copy

        saved, = save_profile_copy(self.store, {}, "  Loaded Prius  ", self.car)
        self.assertEqual(saved.name, "Loaded Prius")
        self.assertEqual(saved.setup(0.35), self.car)
        self.assertEqual(saved.setup().torque_request_fraction, 1.0)
        self.assertEqual(len(saved.inputs), 7)
        self.assertNotIn("torque_request_fraction", saved.inputs)
        self.assertEqual(ProfileStore(self.store.path).list_profiles(), (saved,))
        before = self.store.path.read_bytes()
        expected = {saved.profile_id: saved}
        with self.assertRaisesRegex(ValueError, "already has that name"):
            save_profile_copy(self.store, expected, "loaded prius", self.car)
        with self.assertRaises(ValueError):
            save_profile_copy(self.store, expected, "Bad", VehicleSetup(mass_kg=True))
        self.assertEqual(self.store.path.read_bytes(), before)

    def test_legacy_id_and_integer_survive_and_reload_order_wins(self) -> None:
        from lapsim.ui.garage import save_profile_copy

        first = self.store.save("Original", VehicleSetup())
        legacy = {"profile_id": "user:old", "name": " Older ",
                  "inputs": {**first.inputs, "mass_kg": 1500}}
        document = json.loads(self.store.path.read_bytes())
        document["profiles"].append(legacy)
        self.store.path.write_text(json.dumps(document), encoding="utf-8")
        expected = {p.profile_id: p for p in self.store.list_profiles()}
        write = self.store._write
        with patch.object(self.store, "_write", side_effect=lambda rows, **options: write(rows[::-1], **options)):
            loaded = save_profile_copy(self.store, expected, " New ", self.car)
        self.assertEqual(loaded, self.store.list_profiles())
        self.assertEqual([p.name for p in loaded], ["New", "Older", "Original"])
        self.assertEqual(loaded[1].profile_id, "user:old")
        self.assertEqual(loaded[1].inputs["mass_kg"], 1500.0)
        self.assertEqual(loaded[2], first)
        self.assertEqual(list(expected.values()), [first, loaded[1]])

    def test_changed_or_missing_store_refuses_before_write(self) -> None:
        from math import inf, nextafter
        from lapsim.ui.garage import save_profile_copy

        saved = self.store.save("Prior", VehicleSetup())
        expected = {saved.profile_id: saved}
        row = json.loads(self.store.path.read_bytes())["profiles"][0]
        changed = [
            [], [{**row, "profile_id": "user:other"}], [{**row, "name": "Changed"}],
            [row, {**row, "profile_id": "user:other", "name": "Extra"}],
        ]
        for key, value in saved.inputs.items():
            changed.append([{**row, "inputs": {**saved.inputs, key: nextafter(value, inf)}}])
        cases = [None, b"[]"] + [
            json.dumps({"schema_version": 1, "profiles": rows}).encode() for rows in changed
        ]
        with patch.object(self.store, "_write") as write:
            for index, raw in enumerate(cases):
                with self.subTest(index=index):
                    if raw is None:
                        self.store.path.unlink()
                    else:
                        self.store.path.write_bytes(raw)
                    with self.assertRaises((OSError, ValueError)):
                        save_profile_copy(self.store, expected, "New", self.car)
                    write.assert_not_called()
                    if raw is None:
                        self.assertFalse(self.store.path.exists())
                    else:
                        self.assertEqual(self.store.path.read_bytes(), raw)

    def test_reload_must_confirm_all_old_and_new_values(self) -> None:
        from math import inf, nextafter
        from lapsim.ui.garage import save_profile_copy

        old = self.store.save("Original", VehicleSetup())
        original = self.store.path.read_bytes()
        write = self.store._write

        def changed(rows, **options):
            write(rows, **options)
            document = json.loads(self.store.path.read_bytes())
            profiles = document["profiles"]
            if key == "missing":
                del profiles[index]
            elif key == "extra":
                profiles.append({**profiles[0], "profile_id": "user:extra", "name": "Other"})
            elif key in ("profile_id", "name"):
                profiles[index][key] = "user:changed"
            else:
                inputs = profiles[index]["inputs"]
                inputs[key] = nextafter(inputs[key], inf)
            self.store.path.write_text(json.dumps(document), encoding="utf-8")

        for index in (0, 1):
            for key in ("missing", "extra", "profile_id", "name", *old.inputs):
                with self.subTest(index=index, key=key):
                    self.store.path.write_bytes(original)
                    with patch.object(self.store, "_write", side_effect=changed) as writer:
                        with self.assertRaisesRegex(OSError, "written.*reload"):
                            save_profile_copy(self.store, {old.profile_id: old}, "New", self.car)
                        writer.assert_called_once()

    def test_unreadable_after_write_warns_before_another_save(self) -> None:
        from lapsim.ui.garage import save_profile_copy

        write = self.store._write

        def unreadable(rows, **options):
            write(rows, **options)
            self.store.path.write_bytes(b"{")

        with patch.object(self.store, "_write", side_effect=unreadable) as writer:
            with self.assertRaisesRegex(OSError, "written.*reload"):
                save_profile_copy(self.store, {}, "New", self.car)
            writer.assert_called_once()
        self.assertEqual(self.store.path.read_bytes(), b"{")

    def test_copy_rejects_duplicate_id_before_overwriting(self) -> None:
        from uuid import UUID
        from lapsim.ui.garage import save_profile_copy

        saved = self.store.save("Prior", VehicleSetup())
        before = self.store.path.read_bytes()
        with patch("lapsim.ui.garage.uuid4", return_value=UUID(saved.profile_id[5:])):
            with self.assertRaisesRegex(ValueError, "new profile ID"):
                save_profile_copy(self.store, {saved.profile_id: saved}, "Second", self.car)
        self.assertEqual(self.store.path.read_bytes(), before)

    def test_write_failure_does_not_claim_publication(self) -> None:
        from lapsim.ui.garage import save_profile_copy

        with patch.object(self.store, "_write", side_effect=PermissionError("read only")):
            with self.assertRaisesRegex(PermissionError, "read only"):
                save_profile_copy(self.store, {}, "New", self.car)
        self.assertFalse(self.store.path.exists())

    def test_matching_returned_and_reloaded_values_still_must_match_requested_car(self) -> None:
        from lapsim.ui.garage import save_profile_copy

        write = self.store._write

        def changed(rows, **options):
            # Simulate a writer rounding the returned profile and the file together.
            rows[-1].inputs["peak_power_kw"] = 144.7
            write(rows, **options)

        with patch.object(self.store, "_write", side_effect=changed):
            with self.assertRaisesRegex(OSError, "written.*reload"):
                save_profile_copy(self.store, {}, "New", self.car)
        self.assertEqual(self.store.list_profiles()[0].inputs["peak_power_kw"], 144.7)

    def test_delete_refuses_corrupt_stage_and_preserves_original(self) -> None:
        original = self.store.save("Remove", self.car)
        other = self.store.save("Keep", self.car)
        expected = {p.profile_id: p for p in (original, other)}
        before = self.store.path.read_bytes()
        read = Path.read_bytes

        def corrupt(stage):
            if stage.name.startswith(".car_profiles_"):
                stage.write_bytes(b"{")
            return read(stage)

        with patch.object(Path, "read_bytes", corrupt):
            with self.assertRaisesRegex(OSError, "staged Garage"):
                self.store.delete_selected(original.profile_id, expected, ("Edited", self.car))
        self.assertEqual(self.store.path.read_bytes(), before)
        self.assertEqual(list(self.store.path.parent.glob(".car_profiles_*")), [])

    def test_delete_refuses_replaced_stage_even_with_identical_bytes(self) -> None:
        original = self.store.save("Remove", self.car)
        before = self.store.path.read_bytes()
        read = Path.read_bytes

        def exchange(stage):
            if stage.name.startswith(".car_profiles_"):
                replacement = stage.with_name("replacement")
                replacement.write_bytes(read(stage))
                replacement.replace(stage)
            return read(stage)

        with patch.object(Path, "read_bytes", exchange):
            with self.assertRaisesRegex(OSError, "staged Garage"):
                self.store.delete_selected(original.profile_id, {original.profile_id: original}, None)
        self.assertEqual(self.store.path.read_bytes(), before)
        foreign, = self.store.path.parent.glob(".car_profiles_*")
        self.assertEqual(json.loads(foreign.read_bytes())["profiles"], [])

    def test_delete_rechecks_other_cars_after_staging(self) -> None:
        original = self.store.save("Remove", self.car)
        other = self.store.save("Keep", self.car)
        expected = {p.profile_id: p for p in (original, other)}
        current = self.store._current_profiles

        def check(profiles):
            if list(self.store.path.parent.glob(".car_profiles_*")):
                document = json.loads(self.store.path.read_bytes())
                document["profiles"][1]["name"] = "Renamed"
                self.store.path.write_text(json.dumps(document), encoding="utf-8")
            return current(profiles)

        with patch.object(self.store, "_current_profiles", side_effect=check):
            with self.assertRaisesRegex(ValueError, "changed on disk"):
                self.store.delete_selected(original.profile_id, expected, None)
        kept, renamed = self.store.list_profiles()
        self.assertEqual(kept, original)
        self.assertEqual((renamed.profile_id, renamed.name), (other.profile_id, "Renamed"))
        self.assertEqual(list(self.store.path.parent.glob(".car_profiles_*")), [])

    def test_delete_verifies_copy_against_detached_values_without_second_write(self) -> None:
        original = self.store.save("Remove", self.car)
        other = self.store.save("Keep", self.car)
        expected = {p.profile_id: p for p in (original, other)}
        write = self.store._write

        def round_copy(rows, **options):
            rows[-1].inputs["peak_power_kw"] = 144.7
            write(rows, **options)

        with patch.object(self.store, "_write", side_effect=round_copy) as writer:
            with self.assertRaisesRegex(OSError, "written.*verified"):
                self.store.delete_selected(original.profile_id, expected, ("Edited", self.car))
        writer.assert_called_once()
        kept, edited = self.store.list_profiles()
        self.assertEqual(kept, other)
        self.assertEqual(edited.inputs["peak_power_kw"], 144.7)

    def test_all_profile_writers_refuse_contention_and_unlock_after_interrupt(self) -> None:
        from lapsim.ui.garage import save_profile_copy

        original = self.store.save("Original", self.car)
        expected = {original.profile_id: original}
        other = ProfileStore(self.store.path)
        before = self.store.path.read_bytes(), self.store.path.stat().st_mtime_ns

        with self.assertRaises(KeyboardInterrupt):
            with other._writer_guard():
                for op in (
                    lambda: self.store.save("Direct", self.car),
                    lambda: save_profile_copy(self.store, expected, "Copy", self.car),
                    lambda: self.store.delete(original.profile_id),
                    lambda: self.store.delete_selected(original.profile_id, expected, None),
                    lambda: self.store.delete_selected(original.profile_id, expected, ("Edited", self.car)),
                ):
                    with self.assertRaisesRegex(OSError, "Garage is busy"):
                        op()
                    self.assertEqual((self.store.path.read_bytes(), self.store.path.stat().st_mtime_ns), before)
                    self.assertEqual(list(self.store.path.parent.glob(".car_profiles_*")), [])
                raise KeyboardInterrupt
        saved = self.store.save("Retry", self.car)
        self.assertEqual(other.list_profiles(), (original, saved))

    def test_direct_save_and_delete_keep_intervening_profile(self) -> None:
        original = self.store.save("Original", self.car)
        other = ProfileStore(self.store.path)
        write = self.store._write
        expected = [original]

        def intervene(rows, **options):
            expected.append(other.save(f"Other {len(expected)}", self.car))
            write(rows, **options)

        with patch.object(self.store, "_write", side_effect=intervene):
            with self.assertRaisesRegex(ValueError, "changed on disk"):
                self.store.save("Stale", self.car)
            self.assertEqual(self.store.list_profiles(), tuple(expected))
            with self.assertRaisesRegex(ValueError, "changed on disk"):
                self.store.delete(original.profile_id)
            self.assertEqual(self.store.list_profiles(), tuple(expected))
        self.assertEqual(list(self.store.path.parent.glob(".car_profiles_*")), [])

    def test_bad_lock_target_refuses_without_replacing_the_garage(self) -> None:
        lock = self.store.path.with_name(self.store.path.name + ".lock")
        lock.mkdir()
        with self.assertRaises(OSError):
            self.store.save("New", self.car)
        self.assertTrue(lock.is_dir())
        self.assertFalse(self.store.path.exists())
        self.assertEqual(list(self.store.path.parent.glob(".car_profiles_*")), [])

    def test_verify_publication_under_lock_and_release_after_error(self) -> None:
        first = self.store.save("Original", self.car)
        other = ProfileStore(self.store.path)
        read = Path.read_bytes
        observed = []

        def read_under_lock(path):
            raw = read(path)
            if path == self.store.path:
                observed.append(json.loads(raw)["profiles"][-1]["name"])
                with self.assertRaisesRegex(OSError, "Garage is busy"):
                    # Use the real second handle without recursive publishing.
                    with other._writer_guard():
                        self.fail("Readback ran outside the Garage lock")
                raise OSError("interrupted verification")
            return raw

        with patch.object(Path, "read_bytes", read_under_lock):
            with self.assertRaisesRegex(OSError, "written.*verified"):
                self.store.save("Committed", self.car)
        self.assertEqual(observed, ["Committed"])
        kept, committed = other.list_profiles()
        self.assertEqual((kept, committed.name), (first, "Committed"))
        after = other.save("After reload", self.car)
        self.assertEqual(self.store.list_profiles(), (first, committed, after))
