import unittest
from unittest.mock import patch

import numpy as np

import optimizer


class RouteOrderingTests(unittest.TestCase):
    @staticmethod
    def event(order_id, action, station_id, x):
        return {
            "type": action,
            "order_id": order_id,
            "station_id": station_id,
            "location": [float(x), 0.0],
            "time": 0.0,
        }

    def test_route_uses_previous_stop_for_each_next_choice(self):
        events = [
            self.event(1, "pickup", "A", 1),
            self.event(2, "pickup", "B", 2),
            self.event(3, "pickup", "C", 3),
        ]
        times = {
            (None, ("id", "A")): 1,
            (None, ("id", "B")): 2,
            (None, ("id", "C")): 9,
            (("id", "A"), ("id", "B")): 10,
            (("id", "A"), ("id", "C")): 1,
            (("id", "C"), ("id", "B")): 1,
        }

        ordered = optimizer.order_route_events(
            events,
            [0, 0],
            travel_time_lookup=lambda origin, destination: times.get(
                (origin, destination), 99
            ),
        )

        self.assertEqual(["A", "C", "B"], [e["station_id"] for e in ordered])
        self.assertEqual([1, 2, 3], [e["time"] for e in ordered])

    def test_blocked_dropoff_revisits_same_station_after_pickup(self):
        events = [
            self.event(1, "dropoff", "C", 1),
            self.event(1, "pickup", "A", 2),
            self.event(2, "pickup", "C", 1),
        ]
        times = {
            (None, ("id", "C")): 1,
            (None, ("id", "A")): 2,
            (("id", "C"), ("id", "A")): 1,
            (("id", "A"), ("id", "C")): 1,
        }

        ordered = optimizer.order_route_events(
            events,
            [0, 0],
            travel_time_lookup=lambda origin, destination: times.get(
                (origin, destination), 99
            ),
        )

        self.assertEqual(
            [("C", 2, "pickup"), ("A", 1, "pickup"), ("C", 1, "dropoff")],
            [
                (event["station_id"], event["order_id"], event["type"])
                for event in ordered
            ],
        )

    def test_same_visit_merges_all_currently_legal_actions(self):
        events = [
            self.event(1, "pickup", "B", 1),
            self.event(2, "dropoff", "B", 1),
            self.event(1, "dropoff", "D", 2),
        ]

        ordered = optimizer.order_route_events(
            events,
            [0, 0],
            travel_time_lookup=lambda origin, destination: (
                1 if destination == ("id", "B") else 2
            ),
        )

        self.assertEqual(["B", "B", "D"], [e["station_id"] for e in ordered])
        self.assertEqual(["dropoff", "pickup"], [e["type"] for e in ordered[:2]])

    def test_current_station_pickup_has_no_extra_travel(self):
        pickup = self.event(1, "pickup", "S", 1)
        pickup["ready_time"] = 5
        events = [pickup, self.event(1, "dropoff", "D", 2)]

        ordered = optimizer.order_route_events(
            events,
            [0, 0],
            initial_station_keys={("id", "S")},
            travel_time_lookup=lambda origin, destination: (
                99 if origin is None else 2
            ),
        )

        self.assertEqual(["S", "D"], [e["station_id"] for e in ordered])
        self.assertEqual([5, 7], [e["time"] for e in ordered])


class VehicleConstraintTests(unittest.TestCase):
    @patch("optimizer.eta_to_o", return_value=1.0)
    @patch("optimizer.check_detour")
    def test_low_direction_score_remains_a_candidate_with_its_penalty_score(
        self, check_detour, _eta
    ):
        check_detour.return_value = {
            "direction_score": 0.49,
            "route_diff": 90.0,
            "ahead_diff": 90.0,
        }
        orders = [{
            "id": 1,
            "o": np.array([1.0, 0.0]),
            "d": np.array([2.0, 0.0]),
            "u_to": 0.0,
            "passenger_count": 1,
            "pickup_station": {"id": 10, "coordinates": [1.0, 0.0]},
        }]
        vehicles = [{
            "id": 1,
            "pos": np.array([0.0, 0.0]),
            "onboard": [],
            "capacity": 4,
            "reserved_passenger_count": 0,
            "next_station": [0.5, 0.0],
            "current_stations": [],
        }]

        candidates, feasible, scores, _ = optimizer.screen_V_prime(orders, vehicles)

        self.assertEqual([vehicles[0]], candidates)
        self.assertTrue(feasible[(1, 1)])
        self.assertEqual(0.49, scores[(1, 1)])

    @patch("optimizer.eta_to_o", return_value=1.0)
    @patch("optimizer.check_detour")
    def test_borderline_direction_score_remains_feasible(
        self, check_detour, _eta
    ):
        check_detour.return_value = {
            "direction_score": 0.54,
            "route_diff": 70.0,
            "ahead_diff": 70.0,
        }
        orders = [{
            "id": 1,
            "o": np.array([1.0, 0.0]),
            "d": np.array([2.0, 0.0]),
            "u_to": 0.0,
            "passenger_count": 1,
            "pickup_station": {"id": 10, "coordinates": [1.0, 0.0]},
        }]
        vehicles = [{
            "id": 1,
            "pos": np.array([0.0, 0.0]),
            "onboard": [],
            "capacity": 4,
            "reserved_passenger_count": 0,
            "next_station": [0.5, 0.0],
            "current_stations": [],
        }]

        candidates, feasible, _, _ = optimizer.screen_V_prime(orders, vehicles)

        self.assertEqual([vehicles[0]], candidates)
        self.assertTrue(feasible[(1, 1)])

    @patch("optimizer.calc_tau", return_value=1.0)
    @patch("optimizer.calculate_detour_impact_matrix")
    def test_rejected_detour_forces_assignment_variable_to_zero(
        self, detour_matrix, _calc_tau
    ):
        detour_matrix.return_value = {
            (1, 1): {"is_acceptable": False, "max_detour_time": 30.0}
        }
        orders = [{
            "id": 1,
            "o": np.array([1.0, 0.0]),
            "d": np.array([2.0, 0.0]),
            "direct": 1.0,
            "r": 0.0,
            "u_to": 0.0,
            "passenger_count": 1,
        }]
        vehicles = [{
            "id": 1,
            "pos": np.array([0.0, 0.0]),
            "onboard": [{
                "order_id": 99,
                "is_onboard": True,
                "passenger_count": 1,
            }],
            "capacity": 4,
            "reserved_passenger_count": 1,
            "active_order_count": 1,
        }]

        status, matches = optimizer.optimize_batch(
            orders,
            vehicles,
            {(1, 1): True},
            {(1, 1): 1.0},
            {(1, 1): 1.0},
        )

        self.assertIn(status, {"Optimal", "Feasible"})
        self.assertEqual({}, matches)


class DirectionPreferenceTests(unittest.TestCase):
    """Direction is a soft preference, verified through actual CBC assignments."""

    def solve_assignment(self, etas, scores, direction_weight=5.0):
        orders = [{
            'id': 101,
            'o': np.array([117.20, 39.10]),
            'd': np.array([117.21, 39.11]),
            'direct': 5.0,
            'r': 0.0,
            'u_to': 0.0,
            'passenger_count': 1,
        }]
        vehicles = [{
            'id': vehicle_id,
            'pos': np.array([117.19, 39.10]),
            'onboard': [],
            'capacity': 4,
            'reserved_passenger_count': 0,
            'active_order_count': 0,
        } for vehicle_id in etas]
        with (
            patch('optimizer.calc_tau', return_value=5.0),
            patch('optimizer.ENABLE_DETOUR_CHECK', False),
            patch('optimizer.DIRECTION_PENALTY_WEIGHT', direction_weight),
            patch('optimizer.lambda_p', 0.5),
        ):
            status, matches = optimizer.optimize_batch(
                orders, vehicles,
                {(101, vehicle_id): True for vehicle_id in etas},
                {(101, vehicle_id): score for vehicle_id, score in scores.items()},
                {(101, vehicle_id): eta for vehicle_id, eta in etas.items()},
            )
        self.assertEqual('Optimal', status)
        self.assertIn(101, matches)
        return matches[101]['vehicle']

    def test_prefers_aligned_vehicle_with_equal_or_slightly_longer_eta(self):
        for aligned_eta in (1.0, 2.0):
            with self.subTest(aligned_eta=aligned_eta):
                selected = self.solve_assignment(
                    {1: 1.0, 2: aligned_eta}, {1: 0.1, 2: 1.0},
                )
                self.assertEqual(2, selected)

    def test_low_score_vehicle_can_serve_when_it_is_the_only_candidate(self):
        self.assertEqual(1, self.solve_assignment({1: 1.0}, {1: 0.1}))

    def test_direction_preference_still_trades_off_against_excessive_wait(self):
        self.assertEqual(1, self.solve_assignment(
            {1: 1.0, 2: 20.0}, {1: 0.1, 2: 1.0},
        ))

    def test_disabling_direction_penalty_restores_faster_vehicle_choice(self):
        self.assertEqual(1, self.solve_assignment(
            {1: 1.0, 2: 2.0}, {1: 0.1, 2: 1.0}, direction_weight=0.0,
        ))


if __name__ == "__main__":
    unittest.main()
