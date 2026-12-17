"""Full map API regressions with a scratch database, no lifespan or hardware."""
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from PIL import Image


def fake_request(payload):
    return SimpleNamespace(scope={}, json=AsyncMock(return_value=payload),
                           is_disconnected=AsyncMock(return_value=False))


def body(result):
    return result if isinstance(result, dict) else json.loads(result.body)


class ReadyMonitor:
    def __init__(self, *_):
        self.stop = threading.Event()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.stop.set()

    def report(self):
        return dict(reason="", perceptionReady=True, pathObstacle=False, pathAlarmSeq=0)

    async def prepare_for_dispatch(self, check, cancelled):
        await check()
        if cancelled():
            raise ValueError("cancelled")
        return self.report()

    def require_clear(self):
        if self.stop.is_set():
            raise ValueError("closed")

    arm = require_clear

    async def verify_motion(self):
        self.require_clear()


class RouteIntegration(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        root = Path(tmp.name)
        src = Path(__file__).resolve().parents[1] / "backend"
        for folder in ("backend", "frontend", "outputs/map"):
            (root / folder).mkdir(parents=True)
        entry = root / "backend/main.py"
        shutil.copyfile(src / "main.py", entry)
        spec = importlib.util.spec_from_file_location("handoff_test_server", entry)
        cls.m = m = importlib.util.module_from_spec(spec)
        with patch.dict(os.environ, MYAPP_ACCESS_DB=str(root / "access.db"), MYAPP_PUBLIC_MODE="0",
                        MYAPP_LOCAL_AUTH="0", MYAPP_WATER_PRELOAD="0", ROBOT_HOST="mock.invalid"), \
                patch.object(sys, "path", [str(src), *sys.path]):
            spec.loader.exec_module(m)
        floor = dict(floorId="A", mapId="lab", navigationMapId=0, image="blank.png",
                     width=100, height=100, resolution=.1, origin=[-5, -5], requireGrid=True)
        Image.new("RGB", (100, 100), "white").save(m.MAP_DIR / floor["image"])
        m._load_floors_config = lambda: {"floors": [floor]}
        with m.map_waypoints._database(m.LOG_DIR / "map_waypoints.sqlite3") as db:
            db.executemany("INSERT INTO waypoints (floor_id,map_id,id,posX,posY,posZ,angleYaw) "
                           "VALUES ('A','lab',?,?,1,0,0)", [(1, 1), (2, 2)])
            db.execute("INSERT INTO map_routes (id,floor_id,map_id,name) VALUES (1,'A','lab','Test')")
            db.executemany("INSERT INTO map_route_steps (route_id,position,waypoint_id) "
                           "VALUES (1,?,?)", [(0, 1), (1, 2)])

    def setUp(self):
        m = self.m
        m._sequence.clear()
        self.actions, self.samples, self.speeds = [], [], []
        self.x = 0
        self.default_speed = 0
        def query(*args, **kwargs):
            value = self.speeds.pop(0) if self.speeds else self.default_speed
            if isinstance(value, Exception):
                raise value
            self.samples.append((getattr(m, "_nav_handoff", None), value))
            return {"items": dict(MapID=0, PosX=self.x, PosY=1, PosZ=0, Yaw=0, Speed=value,
                                  Location=0, Res=.1, X0=-5, Y0=-5, H=100, ControlMode=1,
                                  Electricity=80, MotionState=3, MotorState=0, ChargeState=0, OnDockState=0)}
        def send(target, *_, before_send):
            before_send()
            self.x = target["PosX"]
            self.actions.append(self.x)
            return dict(ok=True, outcome="success", items={"ErrorCode":"0", "ErrorStatus":"8960"})
        self.cancel = Mock(return_value={"items": {}})
        self.idle = Mock(return_value={"idle": True, "state": 0, "items": {}})
        for obj, name, value in [
            (m.x30_navigation_guard, "Monitor", ReadyMonitor), (m.x30_nav_client, "query_nav_task", self.idle),
            (m.x30_nav_client, "query_robot_status", query), (m.x30_nav_client, "send_nav_goal", send),
            (m.x30_nav_client, "cancel_navigation", self.cancel),
            (m.x30_nav_client, "send_xml_request", Mock(side_effect=AssertionError("network disabled"))),
            (m, "NAV_SAMPLE_INTERVAL", .005), (m, "NAV_SETTLE_TIMEOUT", .2), (m, "NAV_ARRIVAL_TIMEOUT", .2)
        ]:
            p = patch.object(obj, name, value, create=True)
            p.start()
            self.addCleanup(p.stop)

    def goal(self, n, token=None):
        return fake_request(dict(floorId="A", MapID=0, PosX=n, PosY=1, PosZ=0, AngleYaw=0,
                                 routeId=1, routeIndex=n-1, waypointId=n, routeToken=token,
                                 confirmed=True, dryRun=False))

    async def first(self):
        result = body(await self.m.nav_point(self.goal(1)))
        self.assertTrue(result.get("arrived"), result)
        return result["nextRouteToken"]

    async def cancel_route(self):
        return body(await self.m.cancel_nav_point(fake_request({"confirmed": True, "dryRun": False})))

    async def test_speed_spikes_reset_streak_at_both_checks_without_resending(self):
        self.speeds = [0, 0, 0, .05, 0, 0]
        token = await self.first()
        self.assertFalse(self.speeds)
        self.speeds = [.08, 0, -.07, 0, 0, 0, 0]
        result = body(await self.m.nav_point(self.goal(2, token)))
        self.assertTrue(result.get("arrived"), result)
        self.assertFalse(self.speeds)
        self.assertEqual(self.actions, [1, 2])
        phases = [(v["phase"], v["step"]) for v, _ in self.samples if v]
        self.assertEqual(phases.count(("arrival", 1)), 4)
        self.assertEqual(phases.count(("settling", 2)), 4)
        self.assertIsNone(self.m._nav_handoff)
        self.cancel.assert_not_called()

    async def test_cancel_between_points_revokes_token_without_hardware_command(self):
        token = await self.first()
        result = await self.cancel_route()
        self.assertTrue(result.get("continuationCancelled"), result)
        denied = body(await self.m.nav_point(self.goal(2, token)))
        self.assertIs(denied["sent"], False)
        self.assertEqual(self.actions, [1])
        self.cancel.assert_not_called()

    async def test_moving_start_never_queued(self):
        self.speeds = [.05]
        result = body(await self.m.nav_point(self.goal(1)))
        self.assertFalse(result["sent"])
        self.assertEqual(self.actions, [])

    async def test_never_settles_does_not_dispatch_or_reuse_token(self):
        token = await self.first()
        self.default_speed = .13
        result = body(await self.m.nav_point(self.goal(2, token)))
        self.assertFalse(result["sent"])
        self.assertIn("停稳", result["error"])
        self.assertTrue(result["checkRequired"])
        self.default_speed = 0
        self.assertFalse(body(await self.m.nav_point(self.goal(2, token)))["sent"])
        self.assertEqual(self.actions, [1])

    async def test_position_left_previous_point(self):
        token = await self.first()
        self.x = 1.6
        result = body(await self.m.nav_point(self.goal(2, token)))
        self.assertFalse(result["sent"])
        self.assertEqual(self.actions, [1])

    async def test_reported_success_is_not_verified_arrival(self):
        self.speeds = [0, 0]
        self.default_speed = .06
        result = body(await self.m.nav_point(self.goal(1)))
        self.assertIs(result["sent"], True)
        self.assertFalse(result["arrived"])
        self.assertTrue(result["checkRequired"])
        self.assertIsNone(self.m._sequence.pending)
        self.assertEqual(self.actions, [1])

    async def test_cancel_while_settling(self):
        token = await self.first()
        self.speeds = [0, .1, .1, .1]
        waiting = asyncio.create_task(self.m.nav_point(self.goal(2, token)))
        for _ in range(80):
            if any(v and v["phase"] == "settling" for v, _ in self.samples):
                break
            await asyncio.sleep(.001)
        cancelled = await self.cancel_route()
        result = body(await waiting)
        self.assertFalse(result["sent"])
        self.assertTrue(cancelled.get("dispatchPrevented"), cancelled)
        self.assertIsNone(self.m._nav_handoff)
        self.cancel.assert_not_called()
        self.assertEqual(self.actions, [1])

    async def test_aborted_socket_during_cancel_rechecks_without_duplicate(self):
        self.cancel.side_effect = ConnectionAbortedError("10053")
        self.speeds = [0, ConnectionResetError("10054"), 0, 0]
        with patch.object(self.m, "_nav_sending", True):
            result = body(await self.m._cancel_active_nav())
        self.assertIs(result.get("sent"), None)
        self.assertTrue(result["stopped"], result)
        self.assertFalse(self.speeds)
        self.cancel.assert_called_once()

    async def test_manual_and_automatic_cancel_racing_send_only_once(self):
        with patch.object(self.m, "_nav_sending", True):
            results = await asyncio.gather(self.m._cancel_active_nav(), self.m._cancel_active_nav())
        self.cancel.assert_called_once()
        self.assertTrue(results[0]["stopped"])
        self.assertTrue(results[1]["pending"])
        self.assertFalse(results[1]["stopped"])

    async def test_unknown_task_and_disconnect_block_first_goal(self):
        self.idle.return_value = {"idle":False, "state":None, "items":{}}
        self.assertFalse(body(await self.m.nav_point(self.goal(1)))["sent"])
        self.idle.return_value = {"idle":True, "state":0, "items":{}}
        request = self.goal(1)
        request.is_disconnected.return_value = True
        self.assertFalse(body(await self.m.nav_point(request))["sent"])
        self.assertEqual(self.actions, [])

    async def test_disconnect_after_tcp_connect_prevents_send(self):
        request = self.goal(1)
        def connect(*args, before_send):
            request.is_disconnected.return_value = True
            before_send()
            self.fail("disconnected goal was dispatched")
        with patch.object(self.m.x30_nav_client, "send_nav_goal", connect):
            result = body(await self.m.nav_point(request))
        self.assertFalse(result["sent"])
        self.assertIn("断开", result["error"])
        self.cancel.assert_not_called()

    async def test_success_while_still_closer_to_previous_point_is_inconclusive(self):
        m = self.m
        step = m.route_control.Step(("A", "lab", 1, 0), 1, ((1, 1., 1., 0., 0.), (2, 1.3, 1., 0., 0.)))
        self.x = 1.05
        target = dict(PosX=1.3, PosY=1., PosZ=0.)
        with self.assertRaisesRegex(ValueError, "重叠区域"):
            await m._wait_route_stop(m._load_floors_config()["floors"][0], target, self.goal(2), step)
        self.assertIsNone(m._nav_handoff)

    async def test_authenticated_request_does_not_replay_buffer_over_disconnect(self):
        m = self.m
        access = Mock(inflight={}, settings=SimpleNamespace(origin="http://localhost", public=False,
                      cookie_name="session", protected=True, local_auth=False))
        access.store.session.return_value = dict(username="test", role="admin", csrf="token")
        receive = AsyncMock(side_effect=[{"type":"http.request", "body":b"{}", "more_body":False},
                                         {"type":"http.disconnect"}])
        scope = {"type":"http", "path":"/api/nav/point", "method":"POST",
                 "headers":[(b"host", b"localhost"), (b"origin", b"http://localhost"), (b"x-csrf-token", b"token")]}
        async def app(scope, receive, send):
            request = m.Request(scope, receive)
            self.assertEqual(await request.json(), {})
            self.assertTrue(await request.is_disconnected())
        await m.PublicBoundary(app, access)(scope, receive, AsyncMock())
        self.assertEqual(receive.await_count, 2)
