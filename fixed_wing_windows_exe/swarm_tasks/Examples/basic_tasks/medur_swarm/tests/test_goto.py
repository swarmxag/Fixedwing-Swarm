"""uav/goto.py: GUIDED position commands are rate-limited per UAV, because
each one resets ArduPlane's altitude target and a per-tick resend stalls
climbs (see the module docstring for the SITL numbers).

Run:  python3 test_goto.py
"""

import os
import sys
import unittest
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import stubs  # noqa: E402

stubs.install()

from medur_swarm import config  # noqa: E402
from medur_swarm.uav import goto  # noqa: E402


class FakeVehicle:
    def __init__(self):
        self.sent = []

    def simple_goto(self, location):
        self.sent.append(location)


def point(lat, lon, alt):
    return SimpleNamespace(lat=lat, lon=lon, alt=alt)


class SendGoto(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        self.saved_time = goto.time
        goto.time = SimpleNamespace(monotonic=lambda: self.now)

    def tearDown(self):
        goto.time = self.saved_time

    def test_first_command_is_sent(self):
        v = FakeVehicle()
        self.assertTrue(goto.send_goto(v, point(1, 2, 100)))
        self.assertEqual(len(v.sent), 1)

    def test_per_tick_resend_is_limited_to_the_interval(self):
        v = FakeVehicle()
        sent = 0
        for tick in range(30):  # 3 s of 0.1 s runner ticks
            self.now = 1000.0 + tick * 0.1
            sent += goto.send_goto(v, point(1, 2 + tick * 1e-5, 100))
        self.assertEqual(sent, len(v.sent))
        interval = config.GOTO_MIN_INTERVAL_S
        self.assertLessEqual(sent, int(3.0 / interval) + 1)
        self.assertGreaterEqual(sent, int(3.0 / interval))

    def test_skipped_target_goes_out_on_a_later_tick(self):
        v = FakeVehicle()
        goto.send_goto(v, point(1, 2, 100))
        self.now += 0.1
        self.assertFalse(goto.send_goto(v, point(5, 6, 100)))
        self.now += config.GOTO_MIN_INTERVAL_S
        self.assertTrue(goto.send_goto(v, point(5, 6, 100)))
        self.assertEqual((v.sent[-1].lat, v.sent[-1].lon), (5, 6))

    def test_changed_altitude_is_sent_at_once(self):
        v = FakeVehicle()
        goto.send_goto(v, point(1, 2, 100))
        self.now += 0.1
        self.assertTrue(goto.send_goto(v, point(1, 2, 150)))
        self.assertEqual(v.sent[-1].alt, 150)

    def test_force_always_sends(self):
        v = FakeVehicle()
        goto.send_goto(v, point(1, 2, 100))
        self.now += 0.01
        self.assertTrue(goto.send_goto(v, point(3, 4, 100), force=True))
        self.assertEqual(len(v.sent), 2)

    def test_each_uav_has_its_own_limit(self):
        a, b = FakeVehicle(), FakeVehicle()
        goto.send_goto(a, point(1, 2, 100))
        self.assertTrue(goto.send_goto(b, point(1, 2, 100)))

    def test_plain_tuple_location_still_works(self):
        v = FakeVehicle()  # tests elsewhere pass (lat, lon, alt) tuples
        self.assertTrue(goto.send_goto(v, (1, 2, 100)))
        self.now += 0.1
        self.assertFalse(goto.send_goto(v, (1, 2, 100)))


if __name__ == "__main__":
    unittest.main()
