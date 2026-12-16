"""Run from the project root with python -m unittest discover -s tests -p test_map_routes.py."""

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from fastapi import FastAPI

from backend.map_waypoints import create_router, route_points


class MapRoutesTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "routes.sqlite3"
        # Start with the old table only. A and B deliberately share a map key.
        self.a = {"floorId": "A", "mapId": "local-110", "navigationMapId": 0}
        self.b = dict(self.a, floorId="B")
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript("""
                CREATE TABLE waypoints (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, floor_id TEXT NOT NULL, map_id TEXT NOT NULL,
                    posX REAL NOT NULL, posY REAL NOT NULL, posZ REAL NOT NULL, angleYaw REAL NOT NULL,
                    UNIQUE(floor_id, map_id, posX, posY, posZ, angleYaw)
                );
                INSERT INTO waypoints VALUES
                    (1, 'A', 'local-110', 1, 2, 0.1, 0.3),
                    (2, 'A', 'local-110', 4, 5, 0.2, 0.6),
                    (3, 'A', 'local-110', 7, 8, 0.3, 0.9),
                    (4, 'B', 'local-110', 1, 2, 0.1, 0.3),
                    (5, 'B', 'local-110', 4, 5, 0.2, 0.6);
            """)
        self.open_app()

    def open_app(self):
        self.app = FastAPI()
        self.app.include_router(create_router(lambda: {"floors": [self.a, self.b]}, self.path))

    async def api(self, method, path, body=None, expect=200):
        """Call only the map ASGI router, without a server, hardware or extra test packages."""
        events = []

        async def receive():
            return {"type": "http.request", "body": json.dumps(body).encode()}

        async def send(event):
            events.append(event)

        scope = {"type": "http", "method": method, "path": "/api/map/" + path,
                 "query_string": b"", "headers": [(b"content-type", b"application/json")]}
        await self.app(scope, receive, send)
        result = json.loads(b"".join(event.get("body", b"") for event in events))
        self.assertEqual(events[0]["status"], expect, result)
        return result

    @staticmethod
    def route(name, *ids):
        return {"mapId": "local-110", "name": name, "waypointIds": list(ids)}

    async def test_multiple_routes_reopen_rename_and_reorder(self):
        self.assertEqual(await self.api("GET", "A/routes"), {"routes": []})
        first = await self.api("POST", "A/routes", self.route(" 往返 ", 2, 1, 2))
        rid = first["id"]
        self.assertEqual(first["routes"], [{"id": rid, "name": "往返", "waypointIds": [2, 1, 2]}])
        second = await self.api("POST", "A/routes", self.route("巡检", 3, 1))
        self.open_app()
        self.assertEqual((await self.api("GET", "A/routes"))["routes"], second["routes"])
        updated = await self.api("PUT", f"A/routes/{rid}", self.route("巡检一", 3, 2, 1))
        self.assertEqual(updated["id"], rid)
        self.assertEqual(updated["routes"][0], {"id": rid, "name": "巡检一", "waypointIds": [3, 2, 1]})
        self.assertEqual(updated["routes"][1], second["routes"][1])
        points = (await self.api("GET", "A/waypoints"))["waypoints"]
        self.assertEqual(route_points(self.path, self.a, rid), list(reversed(points)))

    async def test_references_share_height_and_protect_deletion(self):
        first = await self.api("POST", "A/routes", self.route("往返", 1, 2, 1))
        second = await self.api("POST", "A/routes", self.route("短线", 3, 1))
        patch = {"mapId": self.a["mapId"], "posZ": 0.45}
        await self.api("PATCH", "A/waypoints/1", patch)
        point = {"id": 1, "posX": 1, "posY": 2, "posZ": 0.45, "angleYaw": 0.3}
        self.assertEqual(route_points(self.path, self.a, first["id"])[::2], [point, point])
        self.assertEqual(route_points(self.path, self.a, second["id"])[1], point)
        blocked = await self.api("DELETE", "A/waypoints/1", expect=409)
        self.assertIn("路线", blocked["detail"])
        deleted = await self.api("DELETE", f"A/routes/{first['id']}")
        self.assertEqual(deleted, {"id": first["id"], "routes": second["routes"][1:]})
        await self.api("DELETE", "A/waypoints/1", expect=409)
        await self.api("PUT", f"A/routes/{second['id']}", self.route("短线", 3, 2))
        remaining = await self.api("DELETE", "A/waypoints/1")
        self.assertEqual([p["id"] for p in remaining["waypoints"]], [2, 3])

    async def test_foreign_floor_map_version_and_invalid_ids(self):
        first = await self.api("POST", "A/routes", self.route("巡检", 1, 2))
        rid = first["id"]
        self.assertEqual(await self.api("GET", "B/routes"), {"routes": []})
        await self.api("POST", "B/routes", self.route("巡检", 4, 5))
        await self.api("POST", "A/routes", self.route("错图", 1, 4), 409)
        await self.api("PUT", f"B/routes/{rid}", self.route("跨图", 4, 5), 404)
        await self.api("DELETE", f"B/routes/{rid}", expect=404)
        await self.api("GET", "missing/routes", expect=404)
        with self.assertRaises(ValueError):
            route_points(self.path, self.b, rid)
        for bad_id in (0, -1, 2**63, 999):
            await self.api("DELETE", f"A/routes/{bad_id}", expect=404)
            with self.assertRaises(ValueError):
                route_points(self.path, self.a, bad_id)
        self.a["mapId"] = "new-version"
        self.assertEqual(await self.api("GET", "A/routes"), {"routes": []})
        await self.api("PUT", f"A/routes/{rid}", self.route("新名称", 1, 2), 409)
        await self.api("DELETE", f"A/routes/{rid}", expect=404)
        with self.assertRaises(ValueError):
            route_points(self.path, self.a, rid)
        self.a["mapId"] = "local-110"
        self.assertEqual((await self.api("GET", "A/routes"))["routes"], first["routes"])

    async def test_conflicts_and_failed_updates_are_atomic(self):
        first = await self.api("POST", "A/routes", self.route("路线一", 3, 2))
        last = await self.api("POST", "A/routes", self.route("路线二", 1, 2))
        await self.api("POST", "A/routes", self.route(" 路线一 ", 1, 2), 409)
        path = f"A/routes/{first['id']}"
        await self.api("PUT", path, self.route("路线二", 1, 2), 409)
        await self.api("PUT", path, self.route("其他名称", 2, 999, 1), 409)
        await self.api("POST", "A/routes", self.route("其他名称", 3, 4, 2), 409)
        self.assertEqual((await self.api("GET", "A/routes"))["routes"], last["routes"])
        await self.api("POST", "A/routes", self.route("其他名称", 3, 2))

    async def test_bad_input(self):
        for ids in ([], [1], [1, 2, 2], [True, 2], ["1", 2], [1, 2.3], [0, 1], [2**63, 1]):
            await self.api("POST", "A/routes", self.route("巡检", *ids), 422)
        await self.api("POST", "A/routes", self.route("   ", 1, 2), 422)
        await self.api("POST", "A/routes", dict(self.route("巡检", 1, 2), mapId=0), 409)
        self.assertEqual(await self.api("GET", "A/routes"), {"routes": []})

    async def test_numeric_map_id_and_new_points(self):
        self.a.update(mapId=0, origin=[0, 0], resolution=1, width=10, height=10)
        ids = []
        for x in (2, 4):
            point = {"mapId": 0, "posX": x, "posY": 2, "posZ": 0.5, "angleYaw": 0}
            ids.append((await self.api("POST", "A/waypoints", point))["id"])
        route = await self.api("POST", "A/routes", {"name": "一层", "mapId": 0, "waypointIds": ids})
        self.assertEqual([p["id"] for p in route_points(self.path, self.a, route["id"])], ids)
        await self.api("POST", "A/routes", {"name": "旧版", "mapId": 0, "waypointIds": [1, 2]}, 409)

    async def test_damaged_reference_never_shortens_a_route(self):
        first = await self.api("POST", "A/routes", self.route("巡检", 1, 2, 3))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE map_route_steps SET waypoint_id = 4 WHERE position = 1")
        with self.assertRaises(ValueError):
            route_points(self.path, self.a, first["id"])
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE map_route_steps SET waypoint_id = 2 WHERE position = 1")
            db.execute("UPDATE waypoints SET posZ = 'bad' WHERE id = 2")
        with self.assertRaises(ValueError):
            route_points(self.path, self.a, first["id"])
