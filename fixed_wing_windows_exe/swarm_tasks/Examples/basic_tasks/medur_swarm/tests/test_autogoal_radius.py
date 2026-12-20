"""'Automate Goals' with each UAV's own loiter radius, read once by the server.

Swarm side:
  * equal radii give exactly the old layout; mixed radii are spaced pairwise;
  * an old-style command (one radius number) behaves exactly as before;
  * the per-UAV radius / direction is frozen into each auto-goal task, and the
    handoff and circle start use it -- a plain goal still uses the live radius;
  * a radius change from the GCS updates only the changed UAV of a table layout
    (an old single-radius layout still changes for all, as before);
  * the mismatch warning prints once, only for auto-goal, only after the hold;
  * the table in the message does not disturb the field split or supersede key.

Run:  python3 test_autogoal_radius.py
"""

import contextlib
import io
import math
import os
import random
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
os.environ.setdefault("SWARM_CMD_PORT", "12798")
os.environ.setdefault("SWARM_CTL_PORT", "12792")
os.environ.setdefault("SWARM_STATE_DIR", tempfile.mkdtemp())
sys.path.insert(0, HERE)
import stubs  # noqa: E402

stubs.install()

from shapely.geometry import box  # noqa: E402

from medur_swarm import config, state  # noqa: E402
from medur_swarm.goal_point_generator import (  # noqa: E402
    destination_point,
    loiter_goal_latlon_list,
    loiter_goal_latlon_list_radii,
)
from medur_swarm.tasks import goal, runner  # noqa: E402
from medur_swarm.communication import sockets  # noqa: E402

rng = random.SystemRandom()


def haversine_m(a, b):
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * 6371000.0 * math.asin(math.sqrt(h))


class Bot:
    def __init__(self, x, y):
        self.x, self.y = x, y


class Vehicle:
    def __init__(self, radius):
        self.parameters = {"WP_LOITER_RAD": radius}


class Base(unittest.TestCase):
    def setUp(self):
        self.lat, self.lon = rng.uniform(-50, 50), rng.uniform(-170, 170)
        state.origin = (self.lat - 0.2, self.lon - 0.2)
        state.s = type("Sim", (), {})()
        state.s.env = type("Env", (), {})()
        state.s.env.fence = box(-1e7, -1e7, 1e7, 1e7)  # far away: not under test here
        state.s.swarm = [Bot(0.0, 0.0) for _ in range(3)]
        state.pos_array = [4, 6, 7]
        state.master_flag = False
        state.vehicles = []
        state.active_goal_tasks.clear()
        state.autogoal_layouts = []
        state.autogoal_params = None
        self.saved = {
            name: getattr(runner, name)
            for name in (
                "_uav_loiter_radius_m",
                "advance_bot_with_uav_pacing",
                "_drive_vehicle_towards",
                "pursuit_target_with_avoidance",
                "_start_guided_circle_task",
                "advance_bot_on_loiter_circle",
                "real_uav_avoidance_vector",
            )
        }
        self.live = 200.0
        runner._uav_loiter_radius_m = lambda i: self.live

    def tearDown(self):
        for name, value in self.saved.items():
            setattr(runner, name, value)
        state.origin = None
        state.master_flag = False
        state.vehicles = []
        state.active_goal_tasks.clear()
        state.autogoal_layouts = []
        state.autogoal_params = None

    def goals(self):
        return [state.active_goal_tasks[i]["goals"][0] for i in range(3)]


class Layout(Base):
    def test_equal_radii_are_exactly_the_old_layout(self):
        r, m, brg = rng.uniform(100, 1500), rng.uniform(0, 200), rng.uniform(0, 360)
        old = loiter_goal_latlon_list(self.lat, self.lon, 4, r, brg, m)
        new = loiter_goal_latlon_list_radii(self.lat, self.lon, [r, -r, r, r], brg, m)
        self.assertEqual(old, new)

    def test_mixed_radii_are_spaced_pairwise(self):
        radii = [rng.uniform(100, 1500) for _ in range(4)]
        m, brg = rng.uniform(0, 200), rng.uniform(0, 360)
        pts = loiter_goal_latlon_list_radii(self.lat, self.lon, radii, brg, m)
        self.assertEqual(pts[0], (self.lat, self.lon))
        for k in range(1, 4):
            self.assertAlmostEqual(haversine_m(pts[k - 1], pts[k]), radii[k - 1] + radii[k] + m, delta=0.5)
            # gap between the two circles is exactly the margin
            self.assertGreaterEqual(haversine_m(pts[k - 1], pts[k]) - radii[k - 1] - radii[k], m - 0.5)

    def test_bad_radii_refused(self):
        with self.assertRaises(ValueError):
            loiter_goal_latlon_list_radii(self.lat, self.lon, [300, 0], 90, 50)
        with self.assertRaises(ValueError):
            loiter_goal_latlon_list_radii(self.lat, self.lon, [], 90, 50)


class Command(Base):
    def test_parse_plain_number_and_table(self):
        self.assertEqual(goal._parse_autogoal_radius("350.0"), (350.0, None))
        radius, table = goal._parse_autogoal_radius('{"4":800.0,"6":-600.0}')
        self.assertEqual(radius, 800.0)
        self.assertEqual(table, {4: 800.0, 6: -600.0})

    def test_old_style_command_is_unchanged(self):
        r = rng.uniform(100, 900)
        goal._apply_autogoal(self.lat, self.lon, -1, r, [0, 1, 2], 90.0, 50.0)
        expected = goal._autogoal_centers_to_sim_xy(loiter_goal_latlon_list(self.lat, self.lon, 3, r, 90.0, 50.0))
        self.assertEqual(self.goals(), [tuple(p) for p in expected])
        for i in range(3):
            task = state.active_goal_tasks[i]
            self.assertEqual(task["guided_circle_radius"], r)
            self.assertEqual(task["guided_circle_direction"], -1)
            self.assertNotIn("autogoal_radius", task)
        self.assertNotIn("radii_by_id", state.autogoal_layouts[-1])

    def test_table_with_equal_radii_gives_the_old_centres(self):
        r = rng.uniform(100, 900)
        goal._apply_autogoal(self.lat, self.lon, 1, r, [0, 1, 2], 90.0, 50.0)
        old = self.goals()
        state.active_goal_tasks.clear()
        goal._apply_autogoal(self.lat, self.lon, 1, r, [0, 1, 2], 90.0, 50.0, {4: r, 6: r, 7: r})
        self.assertEqual(self.goals(), old)

    def test_each_uav_gets_its_own_radius_and_direction(self):
        goal._apply_autogoal(self.lat, self.lon, 1, 800.0, [0, 1, 2], 90.0, 50.0, {4: 800.0, 6: -600.0, 7: 300.0})
        got = [
            (state.active_goal_tasks[i]["autogoal_radius"], state.active_goal_tasks[i]["guided_circle_direction"])
            for i in range(3)
        ]
        self.assertEqual(got, [(800.0, 1), (600.0, -1), (300.0, 1)])
        self.assertEqual(state.autogoal_layouts[-1]["radii_by_id"], {4: 800.0, 6: -600.0, 7: 300.0})
        expected = goal._autogoal_centers_to_sim_xy(
            loiter_goal_latlon_list_radii(self.lat, self.lon, [800.0, 600.0, 300.0], 90.0, 50.0)
        )
        self.assertEqual(self.goals(), [tuple(p) for p in expected])

    def test_full_message_parses_and_keeps_its_supersede_key(self):
        msg = 'autogoal_[[%r, %r]]_1_{"4":800.0,"6":-600.0}_[4, 6]_90.0_50.0' % (self.lat, self.lon)
        parsed = goal._parse_autogoal(msg.split("_"))
        self.assertEqual(parsed[3], 800.0)
        self.assertEqual(parsed[4], [4, 6])
        self.assertEqual(parsed[7], {4: 800.0, 6: -600.0})
        self.assertEqual(sockets._supersede_key(msg.encode()), ("autogoal", (4, 6)))
        old = "autogoal_[[1.0, 2.0]]_1_350.0_[4, 6]_90.0_50.0"
        self.assertEqual(sockets._supersede_key(old.encode()), ("autogoal", (4, 6)))
        self.assertIsNone(goal._parse_autogoal(old.split("_"))[7])


class RadiusChange(Base):
    def test_only_the_changed_uav_changes_in_a_table_layout(self):
        goal._apply_autogoal(self.lat, self.lon, 1, 800.0, [0, 1, 2], 90.0, 50.0, {4: 800.0, 6: 600.0, 7: 300.0})
        self.assertTrue(goal._autogoal_radius_change(b"autogoalrad_-500_[6]"))
        got = [
            (state.active_goal_tasks[i]["autogoal_radius"], state.active_goal_tasks[i]["guided_circle_direction"])
            for i in range(3)
        ]
        self.assertEqual(got, [(800.0, 1), (500.0, -1), (300.0, 1)])
        expected = goal._autogoal_centers_to_sim_xy(
            loiter_goal_latlon_list_radii(self.lat, self.lon, [800.0, 500.0, 300.0], 90.0, 50.0)
        )
        self.assertEqual(self.goals(), [tuple(p) for p in expected])

    def test_old_single_radius_layout_changes_for_all_as_before(self):
        goal._apply_autogoal(self.lat, self.lon, 1, 300.0, [0, 1, 2], 90.0, 50.0)
        goal._autogoal_radius_change(b"autogoalrad_450_[6]")
        self.assertEqual([state.active_goal_tasks[i]["guided_circle_radius"] for i in range(3)], [450.0] * 3)
        self.assertNotIn("autogoal_radius", state.active_goal_tasks[0])

    def test_uav_given_another_command_is_not_pulled_back(self):
        goal._apply_autogoal(self.lat, self.lon, 1, 800.0, [0, 1, 2], 90.0, 50.0, {4: 800.0, 6: 600.0, 7: 300.0})
        runner.assign_goal_tasks([2], [(10.0, 10.0)])  # plain goal for UAV 7
        goal._autogoal_radius_change(b"autogoalrad_500_[6]")
        self.assertNotIn("autogoal", state.active_goal_tasks[2])
        self.assertEqual(state.active_goal_tasks[1]["autogoal_radius"], 500.0)


class Handoff(Base):
    def setUp(self):
        super().setUp()
        self.handed = []
        runner.advance_bot_with_uav_pacing = lambda *a, **k: None
        runner._drive_vehicle_towards = lambda *a, **k: None
        runner.pursuit_target_with_avoidance = lambda *a, **k: (0, 0)
        runner._start_guided_circle_task = lambda i, task: self.handed.append(i) or {"type": "guided_circle"}

    def drive(self, task, bot_real_m):
        state.active_goal_tasks[0] = task
        runner._drive_goal_task(0, Bot(bot_real_m / 2.0, 0.0), task, [])
        return bool(self.handed)

    def autogoal_task(self, frozen):
        return {"type": "goal", "goals": [(0.0, 0.0)], "goal_index": 0, "guided_circle_radius": frozen,
                "guided_circle_direction": 1, "autogoal": True, "autogoal_radius": frozen}

    def plain_task(self, radius):
        return {"type": "goal", "goals": [(0.0, 0.0)], "goal_index": 0, "guided_circle_radius": radius,
                "guided_circle_direction": 1}

    def test_autogoal_hands_off_at_the_radius_read_at_command_time(self):
        self.live = 200.0
        self.assertTrue(self.drive(self.autogoal_task(800.0), 500.0))  # inside 800, outside live 200

    def test_autogoal_not_before_its_radius(self):
        self.live = 2000.0
        self.assertFalse(self.drive(self.autogoal_task(800.0), 1000.0))  # live would say yes

    def test_plain_goal_still_uses_the_live_radius(self):
        self.live = 200.0
        self.assertFalse(self.drive(self.plain_task(800.0), 500.0))
        self.assertTrue(self.drive(self.plain_task(800.0), 150.0))

    def test_radius_zero_flies_through_no_circle_handoff(self):
        # Guided Plan WAYPOINT sends 0: no handoff inside the loiter radius,
        # the UAV has to arrive (uav_reached_waypoint) and the goal completes.
        self.live = 200.0
        self.assertFalse(self.drive(self.plain_task("0"), 150.0))

    def test_unknown_radius_hands_off_only_on_the_goal(self):
        self.live = None  # WP_LOITER_RAD not known: no guess
        self.assertFalse(self.drive(self.plain_task(300.0), 500.0))
        self.assertTrue(self.drive(self.plain_task(300.0), 10.0))


class CircleStart(Base):
    def test_autogoal_ring_uses_the_read_radius_and_keeps_it(self):
        self.live = 200.0
        task = {"type": "goal", "goals": [(0.0, 0.0)], "guided_circle_radius": 800.0,
                "guided_circle_direction": -1, "autogoal": True, "autogoal_radius": 800.0}
        circle = runner._start_guided_circle_task(0, task)
        self.assertEqual((circle["radius"], circle["direction"], circle["autogoal_radius"]), (800.0, -1, 800.0))

    def test_plain_goal_ring_uses_the_live_radius(self):
        self.live = 200.0
        task = {"type": "goal", "goals": [(0.0, 0.0)], "guided_circle_radius": 800.0, "guided_circle_direction": 1}
        circle = runner._start_guided_circle_task(0, task)
        self.assertEqual(circle["radius"], 200.0)
        self.assertNotIn("autogoal_radius", circle)

    def test_radius_zero_gives_no_circle(self):
        task = {"type": "goal", "goals": [(0.0, 0.0)], "guided_circle_radius": "0", "guided_circle_direction": 1}
        self.assertIsNone(runner._start_guided_circle_task(0, task))

    def test_unknown_radius_still_circles_the_goal_centre_without_a_ring(self):
        self.live = None
        task = {"type": "goal", "goals": [(3.0, 4.0)], "guided_circle_radius": 800.0, "guided_circle_direction": 1}
        circle = runner._start_guided_circle_task(0, task)
        self.assertEqual(circle["center"], (3.0, 4.0))
        self.assertEqual(circle["circle_points"], [])
        self.assertIsNone(circle["radius"])  # never the 800 from the command


class CircleDrive(Base):
    def setUp(self):
        super().setUp()
        self.sent = []
        runner.advance_bot_on_loiter_circle = lambda *a, **k: False
        runner.real_uav_avoidance_vector = lambda i: (0.0, 0.0)
        runner.advance_bot_with_uav_pacing = lambda *a, **k: (0.0, 0.0)
        runner._drive_vehicle_towards = lambda i, b, p=None: self.sent.append(p)

    def test_circle_without_ring_keeps_sending_the_centre_then_draws_the_ring(self):
        self.live = None
        task = {"type": "guided_circle", "circle_points": [], "circle_index": 0,
                "center": (3.0, 4.0), "radius": None, "direction": 1}
        state.active_goal_tasks[0] = task
        completed = []
        runner._drive_guided_circle_task(0, Bot(0.0, 0.0), task, completed)
        self.assertEqual(completed, [])  # not ended for want of a ring
        self.assertEqual(self.sent, [(3.0, 4.0)])  # the goal centre, no look-ahead
        self.live = 200.0  # radius now known
        runner._drive_guided_circle_task(0, Bot(0.0, 0.0), task, completed)
        self.assertEqual(task["radius"], 200.0)
        self.assertEqual(len(task["circle_points"]), 16)
        self.assertEqual(self.sent[-1], (3.0, 4.0))


class MismatchWarning(Base):
    def run_at(self, task, times):
        state.active_goal_tasks[0] = task
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            for t in times:
                runner._warn_autogoal_radius_mismatch(0, task, now=t)
        return out.getvalue().count("WARNING")

    def test_warns_once_after_the_hold(self):
        state.master_flag = True
        state.vehicles = [Vehicle(-600.0)]
        task = {"type": "guided_circle", "autogoal": True, "autogoal_radius": 800.0}
        self.assertEqual(self.run_at(task, [100.0, 102.0]), 0)  # still inside the hold
        self.assertEqual(self.run_at(task, [103.5, 104.0, 200.0]), 1)

    def test_a_short_blip_does_not_warn(self):
        state.master_flag = True
        state.vehicles = [Vehicle(-600.0)]
        task = {"type": "guided_circle", "autogoal": True, "autogoal_radius": 800.0}
        self.run_at(task, [100.0, 102.0])
        state.vehicles[0].parameters["WP_LOITER_RAD"] = 800.0  # back in step
        self.assertEqual(self.run_at(task, [102.5, 110.0]), 0)

    def test_no_warning_within_tolerance_unreadable_or_plain_goal(self):
        state.master_flag = True
        state.vehicles = [Vehicle(800.0 + config.CIRCLE_RADIUS_REDRAW_TOLERANCE_M - 1)]
        self.assertEqual(self.run_at({"autogoal": True, "autogoal_radius": 800.0}, [0, 10, 20]), 0)
        state.vehicles = [type("NoParams", (), {"parameters": {}})()]
        self.assertEqual(self.run_at({"autogoal": True, "autogoal_radius": 800.0}, [0, 10, 20]), 0)
        state.vehicles = [Vehicle(100.0)]
        self.assertEqual(self.run_at({"type": "goal", "guided_circle_radius": 800.0}, [0, 10, 20]), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
