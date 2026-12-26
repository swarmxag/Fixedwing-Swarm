"""Bots give way early (uav/guidance.py give_way_heading), and search hands
each bot the strip generated for its own UAV id.

  * head-on: only the higher UAV id turns, the lower holds its course, and
    they pass at least the separation apart;
  * crossing: the higher id gives way and passes BEHIND the other;
  * parallel lanes 300 m apart, opposite ways: nobody gives way;
  * a bot that is not being flown is replaced by its UAV's live position;
  * the side chosen (left/right) never flips within one encounter;
  * no heading clears it: the lower id helps from the next tick;
  * BOT_GIVE_WAY off: the wanted heading, unchanged;
  * search with GCS order [1, 3, 2] and pos_array [1, 2, 3]: bot 1 (UAV 2)
    flies uav_2_path.csv.

Run:  python3 test_give_way.py
"""

import contextlib
import io
import math
import os
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import stubs  # noqa: E402

stubs.install()

from medur_swarm import config, state  # noqa: E402
from medur_swarm.uav import airborne, guidance  # noqa: E402

SPEED_MPS = 20.0  # 10 sim units/s
DT = 0.5
R = 75.0  # sim units = 150 m turn radius
PINNED = {
    "BOT_GIVE_WAY": True,
    "BOT_GIVE_WAY_SEPARATION_M": 75.0,
    "BOT_GIVE_WAY_HORIZON_S": 30.0,
    "BOT_GIVE_WAY_CLEAR_FACTOR": 1.3,
    "BOT_GIVE_WAY_STEP_DEG": 10.0,
}
SEP = PINNED["BOT_GIVE_WAY_SEPARATION_M"] / 2.0  # sim units


def vehicle(x=0.0, y=0.0, heading=0.0):
    """Fake dronekit vehicle at sim point (x, y) (geoToCart is patched to
    return lat/lon as metres, so lat = 2x, lon = 2y)."""
    return SimpleNamespace(
        groundspeed=SPEED_MPS,
        heading=heading,
        location=SimpleNamespace(
            global_relative_frame=SimpleNamespace(lat=2.0 * x, lon=2.0 * y)
        ),
    )


class GiveWayBase(unittest.TestCase):
    def setUp(self):
        self.saved_state = (
            state.s,
            state.pos_array,
            state.vehicles,
            dict(state.bot_step_last_time),
            state.origin,
        )
        # Pinned: the scenarios are built for these numbers, whatever the
        # live config is tuned to.
        self.saved_cfg = {name: getattr(config, name) for name in PINNED}
        for name, value in PINNED.items():
            setattr(config, name, value)
        self.saved_tasks = dict(state.active_goal_tasks)
        state.active_goal_tasks.clear()
        guidance._give_way.clear()
        guidance._give_way_no_escape.clear()
        guidance._give_way_seen.clear()
        self.saved_airborne = airborne.is_airborne
        self.saved_geo = guidance.locatePosition.geoToCart
        self.saved_loiter = (guidance.loiter.radius_m, guidance.loiter.direction)
        guidance.loiter.radius_m = lambda j: None
        guidance.loiter.direction = lambda j: None
        airborne.is_airborne = lambda j: True
        guidance.locatePosition.geoToCart = lambda origin, end, ll: (ll[0], ll[1])
        state.origin = (0.0, 0.0)
        state.bot_step_last_time.clear()
        self.out = io.StringIO()

    def tearDown(self):
        (
            state.s,
            state.pos_array,
            state.vehicles,
            last,
            state.origin,
        ) = self.saved_state
        state.bot_step_last_time.clear()
        state.bot_step_last_time.update(last)
        state.active_goal_tasks.clear()
        state.active_goal_tasks.update(self.saved_tasks)
        for name, value in self.saved_cfg.items():
            setattr(config, name, value)
        airborne.is_airborne = self.saved_airborne
        guidance.locatePosition.geoToCart = self.saved_geo
        guidance.loiter.radius_m, guidance.loiter.direction = self.saved_loiter

    def setup_bots(self, starts, ids):
        """starts: [(x, y, theta)]; ids: UAV id of each bot."""
        bots = [
            SimpleNamespace(x=x, y=y, theta=t, turn_radius_sim=R) for x, y, t in starts
        ]
        state.s = SimpleNamespace(swarm=bots)
        guidance._give_way_sim[0] = state.s  # this simulation's state starts here
        state.pos_array = list(ids)
        state.vehicles = [vehicle(x, y) for x, y, _ in starts]
        return bots

    def fly(self, bots, goals, seconds):
        """Every bot heads for its goal (arc turns, R, 10 units/s) using
        give_way_heading; returns per-tick lists of positions and flags."""
        history = []
        speed = SPEED_MPS / 2.0
        with contextlib.redirect_stdout(self.out):
            for _ in range(int(seconds / DT)):
                now = time.monotonic()
                for i in range(len(bots)):
                    state.bot_step_last_time[i] = now  # all bots are flown
                decisions = []
                for i, b in enumerate(bots):
                    gx, gy = goals[i]
                    wanted = math.atan2(gy - b.y, gx - b.x)
                    heading, giving_way = guidance.give_way_heading(i, b, wanted)
                    side = guidance._give_way.get(i, {}).get("side")
                    decisions.append((heading, giving_way, side))
                for b, (heading, _, _) in zip(bots, decisions):
                    max_turn = speed * DT / R
                    turn = max(-max_turn, min(max_turn, guidance._wrap_angle(heading - b.theta)))
                    mid = b.theta + turn / 2.0
                    b.x += speed * DT * math.cos(mid)
                    b.y += speed * DT * math.sin(mid)
                    b.theta += turn
                history.append(
                    ([(b.x, b.y) for b in bots], [d[1] for d in decisions], [d[2] for d in decisions])
                )
        return history

    @staticmethod
    def min_gap(history, a=0, b=1):
        return min(math.dist(pos[a], pos[b]) for pos, _, _ in history)


class GiveWayTest(GiveWayBase):
    def test_head_on_only_higher_id_turns(self):
        bots = self.setup_bots([(0, 0, 0.0), (1500, 0, math.pi)], [1, 2])
        history = self.fly(bots, [(2500, 0), (-1000, 0)], 140)
        self.assertGreaterEqual(self.min_gap(history), SEP * 0.95)
        self.assertFalse(any(flags[0] for _, flags, _ in history))  # UAV 1 holds
        self.assertTrue(any(flags[1] for _, flags, _ in history))
        self.assertTrue(all(abs(pos[0][1]) < 1e-6 for pos, _, _ in history))
        self.assertIn("UAV 2 gives way to UAV 1", self.out.getvalue())
        self.assertIn("UAV 2 clear of UAV 1", self.out.getvalue())

    def crossing_point(self, history):
        """(UAV 2's x, UAV 1's x) when UAV 2 crosses UAV 1's line y = 0."""
        for k in range(1, len(history)):
            (p0, p1), _, _ = history[k]
            if history[k - 1][0][1][1] < 0 <= p1[1]:
                return p1[0], p0[0]
        self.fail("UAV 2 never crossed UAV 1's line")

    def test_crossing_together_smallest_detour(self):
        # Both reach (1000, 0) at the same moment without give-way: the
        # smallest turn that keeps the separation is taken (here in front).
        bots = self.setup_bots([(0, 0, 0.0), (1000, -1000, math.pi / 2)], [1, 2])
        history = self.fly(bots, [(2500, 0), (1000, 1500)], 200)
        self.assertGreaterEqual(self.min_gap(history), SEP)
        self.assertFalse(any(flags[0] for _, flags, _ in history))  # UAV 1 holds
        self.assertIn("heading 10 deg", self.out.getvalue())  # one 10 deg step

    def test_crossing_late_passes_behind(self):
        # UAV 2 arrives 3 s after UAV 1 would: passing behind is shorter
        bots = self.setup_bots([(0, 0, 0.0), (1000, -1030, math.pi / 2)], [1, 2])
        history = self.fly(bots, [(2500, 0), (1000, 1500)], 220)
        self.assertGreaterEqual(self.min_gap(history), SEP * 0.95)
        x2, x1 = self.crossing_point(history)
        self.assertLess(x2, x1)  # UAV 1 had already gone by
        self.assertIn("passes behind", self.out.getvalue())

    def test_parallel_lanes_no_action(self):
        # 300 m apart = 150 sim units, flying opposite ways
        bots = self.setup_bots([(0, 0, 0.0), (2000, 150, math.pi)], [1, 2])
        history = self.fly(bots, [(3000, 0), (-1000, 150)], 150)
        self.assertFalse(any(any(flags) for _, flags, _ in history))
        self.assertNotIn("[give-way]", self.out.getvalue())

    def test_side_never_flips_in_one_encounter(self):
        bots = self.setup_bots([(0, 0, 0.0), (1000, -1000, math.pi / 2)], [1, 2])
        history = self.fly(bots, [(2500, 0), (1000, 1500)], 200)
        sides = [sides[1] for _, _, sides in history if sides[1] is not None]
        self.assertTrue(sides)
        self.assertEqual(len(set(sides)), 1)

    def test_switch_off(self):
        bots = self.setup_bots([(0, 0, 0.0), (300, 0, math.pi)], [1, 2])
        config.BOT_GIVE_WAY = False
        self.assertEqual(guidance.give_way_heading(1, bots[1], 1.23), (1.23, False))


class OtherAircraftTest(GiveWayBase):
    def test_idle_bot_uses_live_uav_position(self):
        # Bot 0 is not flown (no recent step): its bot sits far away, but its
        # UAV is dead ahead of bot 1, coming towards it -> bot 1 gives way.
        bots = self.setup_bots([(5000, 5000, 0.0), (0, 0, 0.0)], [1, 2])
        state.vehicles[0] = vehicle(600, 0, heading=270.0)  # flying west
        state.bot_step_last_time[1] = time.monotonic()
        with contextlib.redirect_stdout(self.out):
            heading, giving_way = guidance.give_way_heading(1, bots[1], 0.0)
        self.assertTrue(giving_way)
        self.assertNotAlmostEqual(heading, 0.0)

    def test_idle_bot_far_uav_ignored(self):
        # The stale bot is right ahead, but the UAV itself is far away
        bots = self.setup_bots([(300, 0, math.pi), (0, 0, 0.0)], [1, 2])
        state.vehicles[0] = vehicle(5000, 5000, heading=0.0)
        state.bot_step_last_time[1] = time.monotonic()
        with contextlib.redirect_stdout(self.out):
            self.assertEqual(guidance.give_way_heading(1, bots[1], 0.0), (0.0, False))

    def test_not_airborne_ignored(self):
        bots = self.setup_bots([(300, 0, math.pi), (0, 0, 0.0)], [1, 2])
        state.bot_step_last_time.update({0: time.monotonic(), 1: time.monotonic()})
        airborne.is_airborne = lambda j: j != 0
        with contextlib.redirect_stdout(self.out):
            self.assertEqual(guidance.give_way_heading(1, bots[1], 0.0), (0.0, False))

    def test_no_escape_lower_id_helps(self):
        # Already too close head-on: UAV 2 can't clear it alone
        bots = self.setup_bots([(0, 0, 0.0), (40, 0, math.pi)], [1, 2])
        now = time.monotonic()
        state.bot_step_last_time.update({0: now, 1: now})
        guidance._give_way_seen.update({0: now, 1: now})  # both can give way
        with contextlib.redirect_stdout(self.out):
            self.assertEqual(guidance.give_way_heading(0, bots[0], 0.0), (0.0, False))
            _, yielding = guidance.give_way_heading(1, bots[1], math.pi)
            self.assertTrue(yielding)
            self.assertIn(1, guidance._give_way_no_escape)
            _, helping = guidance.give_way_heading(0, bots[0], 0.0)
        self.assertTrue(helping)


class RightOfWayTest(GiveWayBase):
    """Fixes 3-5: aircraft that cannot give way have right of way, circling
    aircraft are predicted on their circle, a helper keeps helping."""

    CENTER = (1000.0, 0.0)
    RADIUS = 150.0  # sim units = 300 m WP_LOITER_RAD

    def circle_pos(self, angle):
        return (
            self.CENTER[0] + self.RADIUS * math.cos(angle),
            self.CENTER[1] + self.RADIUS * math.sin(angle),
        )

    def fly_past_circle(self, give_way, seconds=60):
        """UAV 2 (bot 0) flies east straight through the west side of the
        loiter circle that UAV 3 (bot 1) flies clockwise; UAV 3 reaches the
        west point (850, 0) at the same moment UAV 2 would. UAV 3 is circling
        (guided_circle task) and never runs give_way_heading. Returns the
        closest real distance, sim units."""
        config.BOT_GIVE_WAY = give_way
        rate = -(SPEED_MPS / 2.0) / self.RADIUS  # clockwise
        angle = math.pi - rate * 20.0  # at the west point after 20 s
        bots = self.setup_bots([(650, 0, 0.0), (*self.circle_pos(angle), 0.0)], [2, 3])
        state.active_goal_tasks[1] = {
            "type": "guided_circle",
            "center": self.CENTER,
            "radius": 2 * self.RADIUS,
            "direction": 1,
        }
        speed = SPEED_MPS / 2.0
        closest = float("inf")
        with contextlib.redirect_stdout(self.out):
            for _ in range(int(seconds / DT)):
                now = time.monotonic()
                state.bot_step_last_time[0] = now
                state.bot_step_last_time[1] = now  # its bot rides the orbit
                b = bots[0]
                heading, _ = guidance.give_way_heading(0, b, 0.0)
                max_turn = speed * DT / R
                turn = max(-max_turn, min(max_turn, guidance._wrap_angle(heading - b.theta)))
                mid = b.theta + turn / 2.0
                b.x += speed * DT * math.cos(mid)
                b.y += speed * DT * math.sin(mid)
                b.theta += turn
                angle += rate * DT
                x, y = self.circle_pos(angle)
                bots[1].x, bots[1].y = x, y
                tangent = angle - math.pi / 2  # clockwise direction of travel
                bots[1].theta = tangent
                state.vehicles[1] = vehicle(x, y, heading=(90.0 - math.degrees(tangent)) % 360)
                closest = min(closest, math.hypot(b.x - x, b.y - y))
        return closest

    def test_circling_higher_id_has_right_of_way(self):
        # Without give-way this is a real conflict ...
        self.assertLess(self.fly_past_circle(False), SEP)
        # ... with it, UAV 2 gives way although its id is LOWER than UAV 3's
        self.setUp()
        closest = self.fly_past_circle(True)
        self.assertGreaterEqual(closest, SEP * 0.95)
        self.assertIn("UAV 2 gives way to UAV 3 (circling)", self.out.getvalue())

    def test_circle_track_follows_the_circle(self):
        # Clockwise from the east point: next positions are south of centre,
        # all at the loiter radius
        points = guidance._circle_track(1150.0, 0.0, (1000.0, 0.0, 150.0, -1.0), 10.0, 20)
        self.assertLess(points[0][1], 0.0)
        for x, y in points:
            self.assertAlmostEqual(math.hypot(x - 1000.0, y), 150.0)

    def test_loiter_circle_from_task(self):
        self.setup_bots([(0, 0, 0.0), (0, 0, 0.0)], [1, 2])
        state.active_goal_tasks[1] = {
            "type": "guided_circle", "center": (10.0, 20.0), "radius": 300.0, "direction": 1,
        }
        self.assertEqual(guidance._loiter_circle(1, 0.0, 0.0), (10.0, 20.0, 150.0, -1.0))
        state.active_goal_tasks[1]["direction"] = -1
        self.assertEqual(guidance._loiter_circle(1, 0.0, 0.0)[3], 1.0)
        state.active_goal_tasks[1] = {"type": "mission"}
        self.assertIsNone(guidance._loiter_circle(1, 0.0, 0.0))

    def test_idle_higher_id_has_right_of_way(self):
        # UAV 2's bot is not flown (finished / idle): its UAV comes head-on at
        # UAV 1, which now gives way although its id is lower.
        bots = self.setup_bots([(0, 0, 0.0), (5000, 5000, 0.0)], [1, 2])
        state.vehicles[1] = vehicle(400, 0, heading=270.0)  # flying west
        state.bot_step_last_time[0] = time.monotonic()
        with contextlib.redirect_stdout(self.out):
            _, giving_way = guidance.give_way_heading(0, bots[0], 0.0)
        self.assertTrue(giving_way)
        self.assertIn("UAV 1 gives way to UAV 2 (not giving way)", self.out.getvalue())

    def test_helper_keeps_helping_until_clear(self):
        # 16:52:27 flip-flop: UAV 2 helped UAV 3 (no way out); UAV 3 dropping
        # in and out of "no way out" every tick must not end UAV 2's help.
        bots = self.setup_bots([(0, 0, 0.0), (300, 0, math.pi)], [2, 3])
        now = time.monotonic()
        state.bot_step_last_time.update({0: now, 1: now})
        guidance._give_way_seen.update({0: now, 1: now})
        with contextlib.redirect_stdout(self.out):
            guidance._give_way_no_escape.add(1)
            _, first = guidance.give_way_heading(0, bots[0], 0.0)
            guidance._give_way_no_escape.discard(1)  # UAV 3 found a way out
            _, second = guidance.give_way_heading(0, bots[0], 0.0)
        self.assertTrue(first)
        self.assertTrue(second)
        self.assertIn("(no way out)", self.out.getvalue())
        self.assertNotIn("clear of", self.out.getvalue())

    def test_helper_stops_once_clear(self):
        bots = self.setup_bots([(0, 0, 0.0), (300, 0, math.pi)], [2, 3])
        now = time.monotonic()
        state.bot_step_last_time.update({0: now, 1: now})
        guidance._give_way_seen.update({0: now, 1: now})
        with contextlib.redirect_stdout(self.out):
            guidance._give_way_no_escape.add(1)
            guidance.give_way_heading(0, bots[0], 0.0)
            guidance._give_way_no_escape.discard(1)
            bots[1].y = 2000.0  # UAV 3 far away now
            state.vehicles[1] = vehicle(300, 2000)
            _, still = guidance.give_way_heading(0, bots[0], 0.0)
        self.assertFalse(still)
        self.assertIn("UAV 2 clear of UAV 3", self.out.getvalue())


class LastPointTest(unittest.TestCase):
    """Fixes 1-2: a mission's last point is sent past the 1/s rate limit on
    the tick it finishes (nothing resends it afterwards)."""

    def test_drive_vehicle_towards_passes_force(self):
        sent = []
        saved = (
            guidance.send_goto,
            guidance.airborne.may_command,
            guidance.heights.height_for,
            state.master_flag,
            state.vehicles,
            state.origin,
            dict(state.uav_lookahead_points),
        )
        try:
            guidance.send_goto = lambda v, p, force=False: sent.append(force)
            guidance.airborne.may_command = lambda i: True
            guidance.heights.height_for = lambda i: 100.0
            state.master_flag = True
            state.vehicles = [SimpleNamespace()]
            state.origin = (13.32, 80.13)
            guidance._drive_vehicle_towards(0, None, (10.0, 10.0))
            guidance._drive_vehicle_towards(0, None, (10.0, 10.0), force=True)
        finally:
            (
                guidance.send_goto,
                guidance.airborne.may_command,
                guidance.heights.height_for,
                state.master_flag,
                state.vehicles,
                state.origin,
                lookahead,
            ) = saved
            state.uav_lookahead_points.clear()
            state.uav_lookahead_points.update(lookahead)
        self.assertEqual(sent, [False, True])

    def drive(self, line_index, num_lines, reached):
        """One _drive_mission_task tick; returns the _drive_vehicle_towards
        calls as (target, force)."""
        from medur_swarm.tasks import runner

        calls = []
        names = (
            "read_specific_line", "bot_at_waypoint", "advance_bot_with_uav_pacing",
            "uav_reached_waypoint", "signed_uav_lead", "real_uav_avoidance_vector",
            "_drive_vehicle_towards", "pursuit_target_with_avoidance",
            "lane_follow_target", "previous_point",
        )
        saved = {n: getattr(runner, n) for n in names}
        saved_state = (state.master_flag, state.pos_array, dict(state.active_goal_tasks))
        try:
            runner.read_specific_line = lambda path, k: [(100.0 + k, 50.0, "False")]
            runner.bot_at_waypoint = lambda *a, **k: False
            runner.advance_bot_with_uav_pacing = lambda *a, **k: (10.0, 1.0)
            runner.uav_reached_waypoint = lambda *a, **k: (reached, 30.0)
            runner.signed_uav_lead = lambda i, b: 1.0
            runner.real_uav_avoidance_vector = lambda i: (0.0, 0.0)
            runner._drive_vehicle_towards = lambda i, b, target=None, force=False: calls.append((target, force))
            runner.pursuit_target_with_avoidance = lambda i, b: ("lookahead",)
            runner.lane_follow_target = lambda b, prev, goal: goal
            runner.previous_point = lambda path, k: None
            state.master_flag = True
            state.pos_array = [2]
            task = {"type": "mission", "csv_path": "x.csv", "line_index": line_index,
                    "num_lines": num_lines, "label": "search"}
            state.active_goal_tasks[0] = task
            with contextlib.redirect_stdout(io.StringIO()):
                runner._drive_mission_task(0, SimpleNamespace(x=0.0, y=0.0, theta=0.0), task, [])
        finally:
            for n, f in saved.items():
                setattr(runner, n, f)
            state.master_flag, state.pos_array, tasks = saved_state
            state.active_goal_tasks.clear()
            state.active_goal_tasks.update(tasks)
        return calls

    def test_finishing_tick_forces_the_last_point(self):
        # UAV flies through its last point (row 9 of 10) this tick
        calls = self.drive(line_index=9, num_lines=10, reached=True)
        self.assertEqual(calls, [((109.0, 50.0), True)])

    def test_mid_path_is_rate_limited_lookahead(self):
        calls = self.drive(line_index=3, num_lines=10, reached=True)
        self.assertEqual(calls, [(("lookahead",), False)])

    def test_last_point_not_yet_reached_not_forced(self):
        calls = self.drive(line_index=9, num_lines=10, reached=False)
        self.assertEqual(calls, [(("lookahead",), False)])


class SearchPairingTest(unittest.TestCase):
    def test_bot_flies_its_own_uav_strip(self):
        import mission_paths
        from medur_swarm import boundary
        from medur_swarm.tasks import search

        tmp = tempfile.mkdtemp()
        saved = (
            mission_paths.uav_output_dir,
            airborne.is_airborne,
            search.assign_mission_tasks,
            boundary.check_csv_paths,
            boundary.snapshot,
            state.origin,
            state.pos_array,
            state.master_flag,
        )
        captured = {}
        try:
            mission_paths.uav_output_dir = lambda: tmp
            airborne.is_airborne = lambda i: True
            search.assign_mission_tasks = lambda paths, what: captured.update(paths)
            boundary.check_csv_paths = lambda *a, **k: None
            boundary.snapshot = lambda *a, **k: None
            state.origin = (13.320867461573059, 80.13033391216732)
            state.pos_array = [1, 2, 3]
            state.master_flag = True
            with contextlib.redirect_stdout(io.StringIO()):
                search.start_search_mission(
                    "search,13.38,80.19,3,300,1500,[1, 3, 2]"
                )
        finally:
            (
                mission_paths.uav_output_dir,
                airborne.is_airborne,
                search.assign_mission_tasks,
                boundary.check_csv_paths,
                boundary.snapshot,
                state.origin,
                state.pos_array,
                state.master_flag,
            ) = saved
        self.assertEqual(
            {i: os.path.basename(p) for i, p in captured.items()},
            {0: "uav_1_path.csv", 1: "uav_2_path.csv", 2: "uav_3_path.csv"},
        )

    def test_flying_ids_keep_command_order(self):
        from medur_swarm.utils import flying_ids_in_order

        saved = state.pos_array
        try:
            state.pos_array = [1, 2, 3, 4]
            # UAV 4 selected but not flying (index 3 left out)
            self.assertEqual(flying_ids_in_order([4, 3, 1, 2], [0, 1, 2]), [3, 1, 2])
        finally:
            state.pos_array = saved


if __name__ == "__main__":
    unittest.main()
