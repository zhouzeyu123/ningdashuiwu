"""Offline checks. Run python -m unittest discover -s tests -p test_route_control.py."""

import math
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from backend import map_waypoints
from backend.route_control import Sequence, Step, check_route, read_step


FLOOR = {
    "floorId": "A", "mapId": "plant-v1", "navigationMapId": 0, "requireGrid": True,
    "origin": [-2, 1], "resolution": 0.5, "width": 8, "height": 6, "image": "grid.png",
}
# Saved order differs from ID order. The final point is in PNG column 6, row 1.
POINTS = (
    (3, -1.75, 1.25, 0.10, 0.0),
    (1, -0.75, 2.75, 0.25, -0.5),
    (2, 1.25, 3.25, 0.35, 1.0),
)
START = Step(("A", "plant-v1", 9, 0), 0, POINTS)
NEXT = replace(START, index=1)
LAST = replace(START, index=2)


class ReadStepTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "test.sqlite3"
        with map_waypoints._database(self.db) as db:
            db.executemany("INSERT INTO waypoints (floor_id, map_id, id, posX, posY, posZ, angleYaw) "
                           "VALUES ('A', 'plant-v1', ?, ?, ?, ?, ?)", POINTS)
            db.execute("INSERT INTO map_routes (id, floor_id, map_id, name) VALUES (9, 'A', 'plant-v1', 'West')")
            db.executemany("INSERT INTO map_route_steps (route_id, position, waypoint_id) VALUES (9, ?, ?)",
                           [(i, point[0]) for i, point in enumerate(POINTS)])
        self.payload = {"routeId": 9, "routeIndex": 1, "waypointId": 1}
        self.target = {"MapID": 0, "PosX": -0.75, "PosY": 2.75, "PosZ": 0.25, "AngleYaw": -0.5}

    def test_single_goal_and_saved_route(self):
        self.assertIsNone(read_step({}, None, self.target, self.db))
        self.assertEqual(read_step(self.payload, FLOOR, self.target, self.db), NEXT)
        for key in ("PosX", "PosY", "PosZ", "AngleYaw"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                read_step(self.payload, FLOOR, {**self.target, key: self.target[key] + 0.01}, self.db)

    def test_reject_missing_mistyped_foreign_and_out_of_order_steps(self):
        for payload in ({"routeToken": "orphan"}, {"routeId": 9}, dict(self.payload, routeIndex=True),
                        dict(self.payload, routeId="9"), dict(self.payload, waypointId=1.0),
                        dict(self.payload, routeIndex=-1), dict(self.payload, routeIndex=3),
                        dict(self.payload, waypointId=2), dict(self.payload, routeId=10)):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                read_step(payload, FLOOR, self.target, self.db)
        for floor in (None, dict(FLOOR, floorId="B"), dict(FLOOR, mapId="plant-v2")):
            with self.subTest(floor=floor), self.assertRaises(ValueError):
                read_step(self.payload, floor, self.target, self.db)

    def test_later_height_edit_invalidates_token_even_when_next_target_matches(self):
        sequence = Sequence()
        token = sequence.arrived(START)
        with map_waypoints._database(self.db) as db:
            db.execute("UPDATE waypoints SET posZ = 0.37 WHERE id = 2")
        current = read_step(self.payload, FLOOR, self.target, self.db)
        self.assertEqual(current.points[1], NEXT.points[1])
        self.assertNotEqual(current.points[2], NEXT.points[2])
        with self.assertRaises(ValueError):
            sequence.begin(current, token)


class SequenceTest(unittest.TestCase):
    def test_requires_arrival_and_consumes_each_token_once(self):
        sequence = Sequence()
        sequence.begin(START, None)
        with self.assertRaises(ValueError):
            sequence.begin(NEXT, None)
        token = sequence.arrived(START)
        self.assertIsInstance(token, str)
        sequence.begin(NEXT, token)
        with self.assertRaises(ValueError):
            sequence.begin(NEXT, token)
        last_token = sequence.arrived(NEXT)
        self.assertNotEqual(last_token, token)
        sequence.begin(LAST, last_token)
        self.assertIsNone(sequence.arrived(LAST))
        with self.assertRaises(ValueError):
            sequence.begin(LAST, last_token)

    def test_bad_token_consumes_pending_handoff(self):
        for invalid in (None, 0, b"wrong", "错误", "wrong"):
            with self.subTest(token=invalid):
                sequence = Sequence()
                token = sequence.arrived(START)
                with self.assertRaises(ValueError):
                    sequence.begin(NEXT, invalid)
                with self.assertRaises(ValueError):
                    sequence.begin(NEXT, token)

    def test_skip_reorder_and_map_or_route_change(self):
        for changed in (LAST, replace(NEXT, points=POINTS[::-1]),
                        replace(NEXT, key=("B", "plant-v1", 9, 0)),
                        replace(NEXT, key=("A", "plant-v2", 9, 0)),
                        replace(NEXT, key=("A", "plant-v1", 10, 0)),
                        replace(NEXT, key=("A", "plant-v1", 9, 1))):
            with self.subTest(step=changed), self.assertRaises(ValueError):
                sequence = Sequence()
                sequence.begin(changed, sequence.arrived(START))

    def test_expiry_and_reset(self):
        sequence = Sequence()
        with patch("backend.route_control.time.monotonic", side_effect=[10, 41]):
            token = sequence.arrived(START)
            with self.assertRaises(ValueError):
                sequence.begin(NEXT, token)
        for restart in (START, None):
            token = sequence.arrived(START)
            sequence.begin(restart, None)
            with self.assertRaises(ValueError):
                sequence.begin(NEXT, token)
        token = sequence.arrived(START)
        sequence.clear()
        with self.assertRaises(ValueError):
            sequence.begin(NEXT, token)


class RoutePreflightTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.image = Image.new("L", (8, 6), 255)
        self.addCleanup(self.image.close)
        self.path = self.root / FLOOR["image"]
        self.image.save(self.path)

    def test_checks_all_pixels_before_first_goal_with_inverted_y_axis(self):
        self.image.putpixel((6, 4), 0)  # Mirror of the last point, outside the route.
        self.image.save(self.path)
        check_route(START, FLOOR, 0, self.root)
        for shade in (128, 0):
            self.image.putpixel((6, 1), shade)
            self.image.save(self.path)
            with self.subTest(shade=shade), self.assertRaisesRegex(ValueError, "第 3 点"):
                check_route(START, FLOOR, 0, self.root)

    def test_later_height_must_match_both_start_and_preceding_point(self):
        # Last 0.5 exceeds the start limit only. From -0.3 to 0.2 exceeds the step limit only.
        for heights in ((0.1, 0.25, 0.5), (0, -0.3, 0.2)):
            points = tuple((*p[:3], z, p[4]) for p, z in zip(POINTS, heights))
            with self.subTest(heights=heights), self.assertRaisesRegex(ValueError, "第 3 点"):
                check_route(replace(START, points=points), FLOOR, 0, self.root)
        with self.assertRaises(ValueError):
            check_route(START, FLOOR, None, self.root)

    def test_reject_outside_invalid_and_wrong_map(self):
        for index, value in ((1, 2.0), (2, 0.99), (1, math.nan), (3, math.inf), (4, math.pi + 0.1)):
            last = list(POINTS[-1])
            last[index] = value
            with self.subTest(field=index, value=value), self.assertRaisesRegex(ValueError, "第 3 点"):
                check_route(replace(START, points=(*POINTS[:-1], tuple(last))), FLOOR, 0, self.root)
        for floor in (dict(FLOOR, width=7), dict(FLOOR, image="../grid.png")):
            with self.subTest(floor=floor), self.assertRaises(ValueError):
                check_route(START, floor, 0, self.root)
