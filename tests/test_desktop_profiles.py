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
