"""Tests for the default lateral and longitudinal tire models."""

from math import radians, sqrt
from unittest import TestCase

from lapsim import Controls
from vehicle_model import (
    Pacejka52UpcR20LateralModel,
    Pacejka52UpcR20LongitudinalModel,
    Pacejka61LateralModel,
    Tire,
    TireNormalLoads,
    Vehicle,
)


class PacejkaLateralTests(TestCase):
    def test_matlab_reference_values_at_nominal_conditions(self) -> None:
        model = Pacejka61LateralModel()

        self.assertAlmostEqual(model.nominal_load_n, 1080.0)
        self.assertAlmostEqual(model.nominal_pressure_pa, 98_000.0)
        self.assertAlmostEqual(
            model.force_n(1080.0, radians(-10.0)),
            2396.101601414008,
        )
        self.assertAlmostEqual(
            model.force_n(1080.0, radians(10.0)),
            -2383.393727434875,
        )
        self.assertAlmostEqual(model.peak_force_n(1080.0), 2581.2)

    def test_force_is_zero_when_tire_is_unloaded(self) -> None:
        model = Pacejka61LateralModel()

        self.assertEqual(model.force_n(0.0, radians(10.0)), 0.0)
        self.assertEqual(model.peak_force_n(-1.0), 0.0)

    def test_matlab_reference_with_pressure_and_camber(self) -> None:
        model = Pacejka61LateralModel()

        self.assertAlmostEqual(
            model.force_n(
                800.0,
                radians(7.0),
                camber_angle_rad=radians(-2.0),
                inflation_pressure_pa=90_000.0,
            ),
            -1839.778929099007,
        )

    def test_upc_r20_published_lateral_model_is_available(self) -> None:
        model = Pacejka52UpcR20LateralModel()

        model.validate()
        self.assertAlmostEqual(model.nominal_load_n, 1_000.0)
        self.assertAlmostEqual(model.nominal_pressure_pa, 82_737.0)
        self.assertAlmostEqual(model.pcy1, 1.477553032924075)
        self.assertAlmostEqual(model.pdy1, 2.419662634889429)
        self.assertEqual(model.horizontal_shift_scale, 0.0)
        self.assertAlmostEqual(
            model.force_n(
                800.0,
                radians(5.0),
                inflation_pressure_pa=model.nominal_pressure_pa,
            ),
            -1512.8752072737998,
        )

        tire = Tire(
            pacejka_lateral=model,
            inflation_pressure_pa=model.nominal_pressure_pa,
        )
        self.assertGreater(tire.lateral_force_capacity_n(800.0), 0.0)

    def test_upc_r20_published_longitudinal_model_is_available(self) -> None:
        model = Pacejka52UpcR20LongitudinalModel()
        pressure_pa = 10.0 * 6_894.757293168
        camber_rad = radians(-1.0)

        model.validate()
        self.assertAlmostEqual(model.nominal_load_n, 1_000.0)
        self.assertAlmostEqual(model.nominal_pressure_pa, 82_737.0)
        self.assertAlmostEqual(model.pdx1, 2.85110165444411)
        self.assertAlmostEqual(
            model.peak_force_n(
                800.0,
                camber_angle_rad=camber_rad,
                inflation_pressure_pa=pressure_pa,
            ),
            1_852.9587197960823,
        )
        tire = Tire(
            pacejka_longitudinal=model,
            camber_angle_rad=camber_rad,
            inflation_pressure_pa=pressure_pa,
        )
        self.assertAlmostEqual(
            tire.longitudinal_force_capacity_n(800.0),
            model.peak_force_n(
                800.0,
                camber_angle_rad=camber_rad,
                inflation_pressure_pa=pressure_pa,
            ),
        )
        telemetry: dict[str, float] = {}
        tire.update_telemetry(telemetry)
        self.assertAlmostEqual(
            telemetry["tire.pacejka_longitudinal_active"],
            1.0,
        )

    def test_peak_coefficient_decreases_with_load(self) -> None:
        model = Pacejka61LateralModel()

        low_load_mu = model.peak_force_n(500.0) / 500.0
        high_load_mu = model.peak_force_n(1000.0) / 1000.0

        self.assertGreater(low_load_mu, high_load_mu)

    def test_default_lateral_force_uses_longitudinal_coefficients(self) -> None:
        tire = Tire()

        self.assertIsNone(tire.pacejka_lateral)
        self.assertAlmostEqual(
            tire.lateral_coefficient(1080.0),
            tire.longitudinal_coefficient(1080.0),
        )
        self.assertAlmostEqual(tire.lateral_force_capacity_n(1080.0), 1546.782848766)

    def test_pacejka_lateral_model_remains_available_explicitly(self) -> None:
        tire = Tire(pacejka_lateral=Pacejka61LateralModel())

        self.assertAlmostEqual(tire.lateral_force_capacity_n(1080.0), 2581.2)
        self.assertAlmostEqual(
            tire.pure_lateral_force_n(1080.0, radians(10.0)),
            -2383.393727434875,
        )
        self.assertAlmostEqual(tire.longitudinal_coefficient(1080.0), 1.43220634145)

    def test_default_lateral_lookup_uses_load_sensitivity(self) -> None:
        tire = Tire()

        self.assertAlmostEqual(tire.lateral_coefficient(1080.0), 1.43220634145)


class FourCornerTireTests(TestCase):
    loads = TireNormalLoads(500.0, 900.0, 700.0, 1_100.0)

    def test_uniform_road_grip_scales_peak_forces_without_erasing_tire_fit(self) -> None:
        reference = Tire()
        reduced = Tire(road_grip_multiplier=0.7)
        self.assertIsNone(reduced.constant_friction_coefficient)
        for load_n in (500.0, 1_100.0):
            self.assertAlmostEqual(
                reduced.lateral_force_capacity_n(load_n),
                0.7 * reference.lateral_force_capacity_n(load_n),
            )
            self.assertAlmostEqual(
                reduced.longitudinal_force_capacity_n(load_n),
                0.7 * reference.longitudinal_force_capacity_n(load_n),
            )
        self.assertNotEqual(
            reduced.lateral_coefficient(500.0),
            reduced.lateral_coefficient(1_100.0),
        )
        self.assertAlmostEqual(
            reduced.maximum_longitudinal_coefficient,
            0.7 * reference.maximum_longitudinal_coefficient,
        )
        lateral_n = 0.5 * reduced.lateral_force_capacity_n(900.0)
        self.assertAlmostEqual(
            reduced.combined_longitudinal_force_capacity_n(900.0, lateral_n),
            reduced.longitudinal_force_capacity_n(900.0) * sqrt(0.75),
        )

    def test_uniform_road_grip_scales_pacejka_capacity_and_force(self) -> None:
        reference = Tire(
            pacejka_lateral=Pacejka61LateralModel(),
            pacejka_longitudinal=Pacejka52UpcR20LongitudinalModel(),
        )
        reduced = Tire(
            pacejka_lateral=Pacejka61LateralModel(),
            pacejka_longitudinal=Pacejka52UpcR20LongitudinalModel(),
            road_grip_multiplier=0.7,
        )
        self.assertAlmostEqual(
            reduced.lateral_force_capacity_n(800.0),
            0.7 * reference.lateral_force_capacity_n(800.0),
        )
        self.assertAlmostEqual(
            reduced.longitudinal_force_capacity_n(800.0),
            0.7 * reference.longitudinal_force_capacity_n(800.0),
        )
        self.assertAlmostEqual(
            reduced.maximum_longitudinal_coefficient,
            0.7 * reference.maximum_longitudinal_coefficient,
        )
        self.assertAlmostEqual(
            reduced.pure_lateral_force_n(800.0, radians(5.0)),
            0.7 * reference.pure_lateral_force_n(800.0, radians(5.0)),
        )

    def test_uniform_road_grip_rejects_invalid_multiplier(self) -> None:
        for invalid in (False, "bad", 0.0, -0.2, float("nan"), float("inf")):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(
                ValueError, "road_grip_multiplier"
            ):
                Tire(road_grip_multiplier=invalid)

    def test_tire_rejects_nonfinite_friction_inputs(self) -> None:
        tire = Tire()
        for invalid in (float("nan"), float("inf")):
            for field, value in (
                ("constant_friction_coefficient", invalid),
                ("normal_loads_n", [*tire.normal_loads_n[:-1], invalid]),
                ("lateral_coefficients", [*tire.lateral_coefficients[:-1], invalid]),
                (
                    "longitudinal_coefficients",
                    [*tire.longitudinal_coefficients[:-1], invalid],
                ),
            ):
                with self.subTest(field=field, value=invalid):
                    with self.assertRaisesRegex(ValueError, field):
                        Tire(**{field: value})

    def test_tire_rejects_boolean_lookup_table_entries(self) -> None:
        valid_tables = {
            "normal_loads_n": [1, 500.0, 1000],
            "lateral_coefficients": [1, 1.3, 1.2],
            "longitudinal_coefficients": [1, 1.35, 1.2],
        }
        for name, values in valid_tables.items():
            for invalid in (True, False):
                table = [invalid, *values[1:]]
                with self.subTest(field=name, value=invalid, entry_point="constructor"):
                    with self.assertRaisesRegex(ValueError, name):
                        Tire(**(valid_tables | {name: table}))

                tire = Tire(**valid_tables)
                vehicle = Vehicle(tire=tire)
                setattr(tire, name, table)
                with self.subTest(field=name, value=invalid, entry_point="vehicle validation"):
                    with self.assertRaisesRegex(ValueError, name):
                        vehicle.validate()

    def test_each_tire_resolves_its_own_load_force_capacity_and_slip(self) -> None:
        tire = Tire()
        states = tire.calculate_forces(
            self.loads,
            total_lateral_force_n=1_200.0,
            drive_force_request_n=1_000.0,
            front_brake_force_request_n=300.0,
            rear_brake_force_request_n=200.0,
            vehicle_speed_mps=10.0,
            timestep_s=0.01,
        )

        self.assertEqual(
            tuple(state.normal_load_n for state in states.all),
            self.loads.all_n,
        )
        self.assertAlmostEqual(states.lateral_force_n, 1_200.0)
        self.assertLessEqual(states.drive_force_n, 1_000.0)
        self.assertLessEqual(states.braking_force_n, 500.0)
        self.assertTrue(all(state.force_utilization <= 1.0 for state in states.all))
        self.assertNotEqual(states.rear_left.slip_ratio, states.rear_right.slip_ratio)

    def test_braking_relaxation_is_owned_and_applied_by_each_tire(self) -> None:
        tire = Tire(longitudinal_slip_relaxation_length_m=2.0)
        states = tire.calculate_forces(
            self.loads,
            total_lateral_force_n=0.0,
            drive_force_request_n=0.0,
            front_brake_force_request_n=1_000.0,
            rear_brake_force_request_n=500.0,
            vehicle_speed_mps=10.0,
            timestep_s=0.01,
        )

        self.assertLess(states.front_braking_force_n, 1_000.0)
        self.assertLess(states.rear_braking_force_n, 500.0)
        self.assertTrue(all(state.slip_ratio < 0.0 for state in states.all))

    def test_each_brake_force_is_clipped_by_its_own_contact_patch(self) -> None:
        states = Tire().calculate_forces(
            self.loads,
            total_lateral_force_n=0.0,
            drive_force_request_n=0.0,
            front_brake_force_request_n=10_000.0,
            rear_brake_force_request_n=10_000.0,
            vehicle_speed_mps=10.0,
            timestep_s=0.01,
        )

        self.assertTrue(
            all(
                state.braking_force_n == state.longitudinal_capacity_n
                for state in states.all
            )
        )
        self.assertNotEqual(
            states.front_left.braking_force_n,
            states.front_right.braking_force_n,
        )

    def test_tire_slip_sets_vehicle_motor_speed_and_power(self) -> None:
        slipping = Vehicle(initial_speed_mps=10.0)
        no_slip = Vehicle(
            initial_speed_mps=10.0,
            tire=Tire(peak_longitudinal_slip_ratio=0.0),
        )
        controls = Controls(motor_torque_request_nm=100.0)

        slipping.update_state(controls, 0.01)
        no_slip.update_state(controls, 0.01)

        self.assertGreater(slipping.tire.current_states.driven_slip_ratio, 0.0)
        self.assertGreater(
            slipping.drivetrain.current_motor_speed_rpm,
            no_slip.drivetrain.current_motor_speed_rpm,
        )
        self.assertGreater(
            slipping.battery.current_power_w,
            no_slip.battery.current_power_w,
        )

    def test_vehicle_force_balance_is_the_sum_of_all_tires(self) -> None:
        vehicle = Vehicle(initial_speed_mps=12.0)
        vehicle.update_state(
            Controls(motor_torque_request_nm=80.0, steering_angle_rad=0.08),
            0.1,
        )
        states = vehicle.tire.current_states

        self.assertAlmostEqual(vehicle.current_drive_force_n, states.drive_force_n)
        self.assertAlmostEqual(
            vehicle.current_friction_braking_force_n,
            states.braking_force_n,
        )
        self.assertAlmostEqual(
            states.longitudinal_force_n,
            sum(state.longitudinal_force_n for state in states.all),
        )
        self.assertAlmostEqual(
            states.lateral_force_n,
            sum(state.lateral_force_n for state in states.all),
        )
        self.assertAlmostEqual(
            vehicle.current_lateral_force_n,
            states.lateral_force_n,
        )

    def test_turn_direction_changes_the_loaded_side(self) -> None:
        left = Vehicle(initial_speed_mps=12.0)
        right = Vehicle(initial_speed_mps=12.0)
        left.update_state(Controls(steering_angle_rad=0.08), 0.1)
        right.update_state(Controls(steering_angle_rad=-0.08), 0.1)

        self.assertGreater(
            left.tire.current_states.front_right.normal_load_n,
            left.tire.current_states.front_left.normal_load_n,
        )
        self.assertGreater(
            right.tire.current_states.front_left.normal_load_n,
            right.tire.current_states.front_right.normal_load_n,
        )
        self.assertGreater(left.current_lateral_force_n, 0.0)
        self.assertLess(right.current_lateral_force_n, 0.0)
