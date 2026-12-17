"""Static clearance tests. All map data is synthetic and private to the test."""

import math
from pathlib import Path
import random
import tempfile
import unittest

from PIL import Image

from backend.map_clearance import TURN_RADIUS, WARNING_RADIUS, clearance, clearance_on_image


class ClearanceTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.floor = {"image": "floor.png", "width": 60, "height": 40,
                      "resolution": 0.1, "origin": [-5.0, -2.0, 0.0]}
        self.image = Image.new("L", (60, 40), 255)
        self.addCleanup(self.image.close)

    def check(self, points):
        self.image.save(self.root / "floor.png")
        return clearance(self.floor, points, self.root)

    def test_distance_to_pixel_side_corner_and_interior(self):
        # Pixel (30, 29) spans [-2.0, -1.9] × [-1.0, -0.9] metres.
        self.image.putpixel((30, 29), 0)
        points = [{"id": 12, "posX": -2.34, "posY": -0.94},
                  {"id": 10, "PosX": -1.6, "PosY": -0.5},
                  {"posX": -1.95, "posY": -0.95}, {"posX": -2.0, "posY": -0.9}]
        result = self.check(points)
        self.assertEqual([p["id"] for p in result], [12, 10, None, None])
        for item, expected in zip(result, (0.34, 0.5, 0, 0)):
            self.assertAlmostEqual(item["distance"], expected)
            self.assertTrue(item["blocked"])

    def test_edges_threshold_and_cap(self):
        self.assertEqual(WARNING_RADIUS, 0.80)
        self.assertAlmostEqual(TURN_RADIUS, math.hypot(.61, .28))
        points = [(-5, 0), (-4.2, 0), (0.201, 0), (-2, -1.81), (-2, 1.6), (-2, 0), (.32, 0), (.33, 0)]
        result = self.check([{"posX": x, "posY": y} for x, y in points])
        for item, expected in zip(result, (0, .80, .799, .19, .4, 1.5, .68, .67)):
            self.assertAlmostEqual(item["distance"], expected)
            self.assertEqual(item["blocked"], expected <= TURN_RADIUS)
            self.assertEqual(item["caution"], TURN_RADIUS < expected < WARNING_RADIUS)

    def test_only_fully_white_cells_are_free(self):
        for mode, color in [("L", 128), ("RGB", (254, 255, 255)), ("RGBA", (255, 255, 255, 0))]:
            with self.image.convert(mode) as image:
                image.putpixel((30, 19), color)
                result = clearance_on_image(self.floor, [{"PosX": -2.23, "PosY": .05}], image)
                self.assertAlmostEqual(result[0]["distance"], .23)
                self.assertEqual(image.getpixel((30, 19)), color)

    def test_invalid_and_outside_positions_fail_the_batch(self):
        valid = {"posX": -2, "posY": 0}
        invalid = [{}, None, {"PosY": 0}, dict(valid, posX=1), dict(valid, posY=2),
                   dict(valid, posX=-5.001), dict(valid, posY=-2.001)]
        invalid.extend(dict(valid, posX=value) for value in (False, "0", None, math.nan, math.inf, -math.inf))
        for point in invalid:
            with self.subTest(point=point), self.assertRaises(ValueError):
                self.check([valid, point])
        tiny = dict(self.floor, width=3, height=3, origin=[0, 0])
        with Image.new("L", (3, 3), 255) as image, self.assertRaises(ValueError):
            clearance_on_image(tiny, [{"posX": 0.3, "posY": 0.1}], image)

    def test_invalid_maps_fail_closed(self):
        self.image.save(self.root / "floor.png")
        for change in ({"origin": [0]}, {"origin": [0, math.nan]}, {"resolution": 0}, {"resolution": -1},
                       {"resolution": math.inf}, {"width": 20}, {"height": 50}, {"image": "../floor.png"},
                       {"image": "missing.png"}, {"image": None}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                clearance(dict(self.floor, **change), [{"posX": -2, "posY": 0}], self.root)

    def test_matches_independent_world_coordinate_projection(self):
        rng = random.Random(110)
        cells = {(rng.randrange(60), rng.randrange(40)) for _ in range(140)}
        for cell in cells:
            self.image.putpixel(cell, 128)
        for scale in (.05, .2, .5):
            floor = dict(self.floor, resolution=scale, origin=[0, 0])
            points = [{"posX": 60 * scale * rng.random(), "posY": 40 * scale * rng.random()} for _ in range(100)]
            results = clearance_on_image(floor, points, self.image)
            for point, result in zip(points, results):
                x, y = point.values()
                nearest = min(1.5, x, y, 60 * scale - x, 40 * scale - y)
                for col, row in cells:
                    px = min(max(x, col * scale), (col + 1) * scale)
                    py = min(max(y, (39 - row) * scale), (40 - row) * scale)
                    nearest = min(nearest, math.dist((x, y), (px, py)))
                self.assertAlmostEqual(result["distance"], nearest, places=11)
