"""Bot heading follows the UAV's live heading wherever the bot is put on its
UAV (uav/telemetry.py compass_to_math_rad / sync_bot_heading).

  * compass heading -> sim theta (0=N clockwise -> 0=+x counter-clockwise);
  * the sim frame really is +x east / +y north: a bot given the UAV's heading
    moves the same way in lat/lon;
  * _resync_bot_position sets theta as well as x/y; no heading -> theta kept;
  * sync_bot_headings after a simulation rebuild (new bots start at theta 0);
  * every rebuild site calls it right after building the simulation.

Run:  python3 test_bot_heading_sync.py
"""

import contextlib
import io
import math
import os
import re
import sys
import unittest
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import stubs  # noqa: E402

stubs.install()

import locatePosition  # noqa: E402
from swarm_tasks.utils.robot import Bot  # noqa: E402

from medur_swarm import config, state  # noqa: E402
from medur_swarm.uav import telemetry  # noqa: E402

PKG = os.path.dirname(HERE)


class FreeSim:
    def path_crosses_obstacle(self, *a):
        return False

    def check_free(self, *a, **k):
        return True


def make_bot(x, y, theta=0.0):
    with contextlib.redirect_stdout(io.StringIO()):
        b = Bot(x, y, theta=theta)
    b.sim = FreeSim()
    return b


def vehicle(lat, lon, heading):
    loc = SimpleNamespace(lat=lat, lon=lon, alt=100.0)
    return SimpleNamespace(location=SimpleNamespace(global_relative_frame=loc), heading=heading)


def angle_diff(a, b):
    return abs(math.atan2(math.sin(a - b), math.cos(a - b)))


class Base(unittest.TestCase):
    def setUp(self):
        self.saved = (state.origin, state.vehicles, state.s, state.robots, dict(state.last_gps_resync))
        state.origin = (12.95, 80.14)
        state.last_gps_resync.clear()

    def tearDown(self):
        state.origin, state.vehicles, state.s, state.robots = self.saved[:4]
        state.last_gps_resync.clear()
        state.last_gps_resync.update(self.saved[4])

    def place(self, headings):
        """One UAV per heading, 1 km apart, bots 300 m off with theta 2.5."""
        state.vehicles, bots = [], []
        for k, h in enumerate(headings):
            lat, lon = locatePosition.cartToGeo(state.origin, config.END_DISTANCE, (2000.0 * k, 0.0))
            state.vehicles.append(vehicle(float(lat), float(lon), h))
            bots.append(make_bot(1000.0 * k + 150.0, 0.0, theta=2.5))
        state.s = SimpleNamespace(swarm=bots)
        state.robots = [(b.x, b.y) for b in bots]


class Conversion(Base):
    def test_compass_to_math(self):
        for compass, theta_deg in ((0, 90), (90, 0), (180, 270), (270, 180), (45, 45), (315, 135)):
            self.assertAlmostEqual(
                telemetry.compass_to_math_rad(compass), math.radians(theta_deg), places=12
            )

    def test_bot_moves_the_way_the_uav_points_in_lat_lon(self):
        for compass in (0, 45, 90, 135, 180, 225, 270, 315):
            self.place([compass])
            telemetry._resync_bot_position(0, force=True)
            b = state.s.swarm[0]
            lat0, lon0 = locatePosition.cartToGeo(state.origin, config.END_DISTANCE, (b.x * 2, b.y * 2))
            b.step(50.0)  # 100 m along the bot's heading
            lat1, lon1 = locatePosition.cartToGeo(state.origin, config.END_DISTANCE, (b.x * 2, b.y * 2))
            bearing = locatePosition.bearing(float(lat0), float(lon0), float(lat1), float(lon1))
            self.assertLess(angle_diff(math.radians(bearing), math.radians(compass)), math.radians(1.0), compass)


class Resync(Base):
    def test_resync_sets_position_and_heading(self):
        self.place([30, 200])
        telemetry._resync_bot_position(1, force=True)
        b = state.s.swarm[1]
        self.assertAlmostEqual(b.x, 1000.0, places=3)
        self.assertAlmostEqual(b.theta, telemetry.compass_to_math_rad(200), places=12)
        self.assertEqual(state.s.swarm[0].theta, 2.5)  # other bot untouched

    def test_no_heading_keeps_theta(self):
        for heading in (None, float("nan"), "bad"):
            self.place([heading])
            telemetry._resync_bot_position(0, force=True)
            self.assertAlmostEqual(state.s.swarm[0].x, 0.0, places=3)  # position still synced
            self.assertEqual(state.s.swarm[0].theta, 2.5)

    def test_throttled_resync_changes_nothing(self):
        self.place([90])
        telemetry._resync_bot_position(0, force=True)
        state.vehicles[0].heading = 270
        telemetry._resync_bot_position(0)  # within GPS_RESYNC_INTERVAL
        self.assertAlmostEqual(state.s.swarm[0].theta, telemetry.compass_to_math_rad(90), places=12)

    def test_new_command_and_idle_sync_set_heading(self):
        self.place([0, 120, 250])
        with state.active_goal_tasks_lock:
            saved = dict(state.active_goal_tasks)
            state.active_goal_tasks.clear()
        try:
            telemetry.sync_swarm_with_telemetry()
            for b, h in zip(state.s.swarm, (0, 120, 250)):
                self.assertAlmostEqual(b.theta, telemetry.compass_to_math_rad(h), places=12)
            for v in state.vehicles:
                v.heading = (v.heading + 90) % 360
            state.last_gps_resync.clear()
            telemetry.sync_idle_bots_with_telemetry()
            for b, h in zip(state.s.swarm, (90, 210, 340)):
                self.assertAlmostEqual(b.theta, telemetry.compass_to_math_rad(h), places=12)
        finally:
            with state.active_goal_tasks_lock:
                state.active_goal_tasks.clear()
                state.active_goal_tasks.update(saved)


class Rebuild(Base):
    def test_sync_bot_headings_after_a_rebuild(self):
        self.place([10, 100, None])
        for b in state.s.swarm:
            b.theta = 0.0  # what sim.Simulation gives every new bot
        telemetry.sync_bot_headings()
        self.assertAlmostEqual(state.s.swarm[0].theta, telemetry.compass_to_math_rad(10), places=12)
        self.assertAlmostEqual(state.s.swarm[1].theta, telemetry.compass_to_math_rad(100), places=12)
        self.assertEqual(state.s.swarm[2].theta, 0.0)  # no heading: unchanged

    def test_more_bots_than_vehicles_or_no_sim(self):
        self.place([10])
        state.s.swarm.append(make_bot(5.0, 5.0, theta=1.0))
        telemetry.sync_bot_headings()
        self.assertEqual(state.s.swarm[1].theta, 1.0)
        state.s = None
        telemetry.sync_bot_headings()  # no error

    def test_every_rebuild_site_syncs_headings_right_after(self):
        sites = 0
        for root, _, files in os.walk(PKG):
            if os.path.basename(root) == "tests":
                continue
            for name in files:
                if not name.endswith(".py"):
                    continue
                text = open(os.path.join(root, name), encoding="utf-8").read()
                for m in re.finditer(r"state\.s = sim\.Simulation\(", text):
                    sites += 1
                    after = text[m.end():m.end() + 400]
                    close = after.index(")\n")
                    nxt = after[close + 2:].lstrip().split("\n", 1)[0]
                    self.assertTrue(nxt.startswith("sync_bot_headings()"), f"{name}: {nxt!r}")
        self.assertEqual(sites, 11)


if __name__ == "__main__":
    unittest.main()
