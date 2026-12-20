"""Server side of 'Automate Goals' radii (Xag-Server autogoal_radius.py):
read once, all UAVs in parallel, short retry budget; refuse when a UAV cannot
be read or reads 0; fence check with each UAV's real radius; a radius change
from the GCS settings is checked BEFORE WP_LOITER_RAD is written.

Run:  python3 test_autogoal_radius_server.py
"""

import json
import math
import os
import random
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, *[".."] * 6))
sys.path.insert(0, os.path.join(REPO, "Xag-Server", "src"))

import trio  # noqa: E402

from flockwave.server import autogoal_radius, fence_guard  # noqa: E402

rng = random.SystemRandom()
M_PER_DEG = 111320.0


class FakeUAV:
    def __init__(self, value=None, delay=0.05, error=None):
        self.value, self.delay, self.error = value, delay, error
        self.calls = []

    async def get_parameter(self, name, fetch=False, *, retries=None):
        self.calls.append((name, retries))
        await trio.sleep(self.delay)
        if self.error:
            raise self.error
        return self.value


class OldDriverUAV:
    """Like the virtual-UAV driver: no `retries` argument."""

    def __init__(self, value):
        self.value = value

    async def get_parameter(self, name, fetch=False):
        return self.value


def read(uavs, ids):
    return trio.run(autogoal_radius.read_loiter_radii, uavs, ids)


class Read(unittest.TestCase):
    def test_all_read_at_the_same_time_with_the_short_budget(self):
        uavs = {4: FakeUAV(800.0, 0.5), 6: FakeUAV(-600.0, 0.5), 7: FakeUAV(300.0, 0.5)}
        t0 = time.monotonic()
        radii, refused = read(uavs, [4, 6, 7])
        elapsed = time.monotonic() - t0
        self.assertIsNone(refused)
        self.assertEqual(radii, {4: 800.0, 6: -600.0, 7: 300.0})
        self.assertLess(elapsed, 0.9)  # parallel: ~0.5 s, not 1.5 s
        self.assertEqual(uavs[4].calls, [("WP_LOITER_RAD", autogoal_radius.READ_RETRIES)])
        self.assertEqual(autogoal_radius.READ_RETRIES, 1)  # 2 attempts x 0.7 s

    def test_unreadable_uav_refuses_and_names_it(self):
        uavs = {4: FakeUAV(800.0), 6: FakeUAV(error=TimeoutError("no reply"))}
        radii, refused = read(uavs, [4, 6])
        self.assertIsNone(radii)
        self.assertTrue(refused.startswith("loiter_radius_unread|Command not sent: "))
        self.assertIn("UAV 6", refused)
        self.assertNotIn("4", refused.split("UAV", 1)[1].split("could")[0])

    def test_zero_radius_refuses(self):
        radii, refused = read({4: FakeUAV(0.0), 6: FakeUAV(500.0)}, [4, 6])
        self.assertIsNone(radii)
        self.assertIn("UAV 4 is 0", refused)

    def test_uav_not_on_the_server_refuses_without_reading(self):
        uav = FakeUAV(500.0)
        radii, refused = read({4: uav}, [4, 9])
        self.assertIsNone(radii)
        self.assertIn("UAV 9 is not connected", refused)
        self.assertEqual(uav.calls, [])

    def test_a_hung_read_is_cut_at_the_cap(self):
        uavs = {4: FakeUAV(800.0), 6: FakeUAV(500.0, delay=60)}
        t0 = time.monotonic()
        radii, refused = read(uavs, [4, 6])
        self.assertLess(time.monotonic() - t0, autogoal_radius.READ_CAP_S + 0.5)
        self.assertIsNone(radii)
        self.assertIn("UAV 6", refused)

    def test_driver_without_retries_argument_still_works(self):
        radii, refused = read({4: OldDriverUAV(-450.0)}, [4])
        self.assertEqual((radii, refused), ({4: -450.0}, None))

    def test_radius_table_is_one_message_field(self):
        table = autogoal_radius.radius_table({6: -600.0, 4: 800.0}, [4, 6])
        self.assertNotIn("_", table)
        self.assertEqual(list(json.loads(table).items()), [("4", 800.0), ("6", -600.0)])


class Fence(unittest.TestCase):
    def setUp(self):
        self.lat0, self.lon0 = rng.uniform(-60, 60), rng.uniform(-170, 170)
        self.side_m = rng.uniform(4000, 20000)
        self.dlat = self.side_m / M_PER_DEG
        self.dlon = self.side_m / (M_PER_DEG * math.cos(math.radians(self.lat0)))
        fence_guard.set_outer_fence(
            [[self.lat0, self.lon0], [self.lat0 + self.dlat, self.lon0],
             [self.lat0 + self.dlat, self.lon0 + self.dlon], [self.lat0, self.lon0 + self.dlon]]
        )
        # the operator's point, a quarter in from the west edge, half way up
        self.point = [[self.lon0 + self.dlon / 4, self.lat0 + self.dlat / 2]]  # GUI [lon, lat]
        autogoal_radius.forget()

    def tearDown(self):
        fence_guard._outer = None
        autogoal_radius.forget()

    def test_equal_list_same_answer_as_one_radius(self):
        for _ in range(20):
            n, r = rng.randint(1, 5), rng.uniform(50, self.side_m / 4)
            m, brg = rng.uniform(0, 200), rng.uniform(0, 360)
            self.assertEqual(
                fence_guard.check_autogoal(self.point, n, r, brg, m),
                fence_guard.check_autogoal(self.point, n, [r] * n, brg, m),
            )

    def test_one_big_real_radius_is_caught(self):
        small = self.side_m / 40
        self.assertIsNone(fence_guard.check_autogoal(self.point, 2, [small, small], 90, 50))
        res = fence_guard.check_autogoal(self.point, 2, [small, self.side_m * 0.45], 90, 50)
        self.assertTrue(res.startswith("out_of_boundary|"))
        # the GCS radius (small for all) would have let it through
        self.assertIsNone(fence_guard.check_autogoal(self.point, 2, small, 90, 50))

    def test_settings_change_checked_before_write(self):
        small = self.side_m / 40
        autogoal_radius.remember(self.point, [4, 6], {4: small, 6: -small}, 90, 50)
        self.assertIsNone(autogoal_radius.check_radius_change([6], small * 1.5))
        self.assertTrue(autogoal_radius.check_radius_change([6], self.side_m * 0.45).startswith("out_of_boundary|"))
        self.assertIsNone(autogoal_radius.check_radius_change([9], self.side_m * 0.45))  # not on auto-goal

    def test_note_and_forget(self):
        small = self.side_m / 40
        autogoal_radius.remember(self.point, [4, 6], {4: small, 6: small}, 90, 50)
        autogoal_radius.note_radius_change([6], -2 * small)
        self.assertEqual(autogoal_radius._layouts[0]["radii"], {4: small, 6: -2 * small})
        autogoal_radius.forget([6])
        self.assertEqual(autogoal_radius._layouts[0]["ids"], [4])
        autogoal_radius.remember(self.point, [4], {4: small}, 90, 50)  # a UAV is in one group only
        self.assertEqual(len(autogoal_radius._layouts), 1)
        autogoal_radius.forget()
        self.assertIsNone(autogoal_radius.check_radius_change([4], self.side_m))


class Wiring(unittest.TestCase):
    """app.py: read, then fence check, then stop/send -- and the settings
    change is checked before WP_LOITER_RAD is written."""

    def setUp(self):
        path = os.path.join(REPO, "Xag-Server", "src", "flockwave", "server", "app.py")
        self.src = open(path, encoding="utf-8").read()

    def block(self, msg):
        start = self.src.index('if msg == "%s":' % msg)
        return self.src[start:self.src.index("\n        if msg ==", start + 10)]

    def test_autogoal_order(self):
        b = self.block("autogoal")
        order = ["height_guard.check(", "read_loiter_radii(", "fence_guard.check_autogoal(",
                 "stop_socket()", "autogoal_socket(", "autogoal_radius.remember("]
        positions = [b.index(s) for s in order]
        self.assertEqual(positions, sorted(positions))
        self.assertIn("radius_table(", b)

    def test_goal_reads_the_aircraft_radius_and_never_sends_the_gcs_one(self):
        b = self.block("goal")
        order = ["height_guard.check(", "read_aircraft_radii(", "fence_guard.check_loiter(",
                 "stop_socket()", "goal_socket("]
        positions = [b.index(s) for s in order]
        self.assertEqual(positions, sorted(positions))
        self.assertNotIn('parameters.get("radius")', b)  # the GCS radius is not used

    def test_radius_setting_checks_before_writing(self):
        b = self.block("rad")
        self.assertLess(b.index("check_radius_change("), b.index("_set_parameter_single("))
        self.assertLess(b.index("_set_parameter_single("), b.index("note_radius_change("))

    def test_stop_and_goal_forget(self):
        stop = self.src.index("result = explicit_stop()")  # the swarm stop, not the camera one
        self.assertIn("autogoal_radius.forget()", self.src[stop:stop + 200])
        self.assertIn("autogoal_radius.forget(", self.block("goal"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
