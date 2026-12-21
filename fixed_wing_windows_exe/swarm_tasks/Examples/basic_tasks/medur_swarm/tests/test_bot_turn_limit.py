"""The bot turns on its aircraft's loiter-radius arc (uav/guidance.py
arc_limited_turn, _fly_loiter_circle).

  * turn radius = the UAV's |WP_LOITER_RAD| (300 m here), never tighter than
    the bank radius V^2/(g*tan UAV_MAX_BANK_DEG); bank radius alone when the
    loiter radius is unknown or BOT_TURN_RADIUS_FROM_LOITER is off;
  * heading change per tick = step / R, so the path radius is R at any leash
    factor (0.15, 1.0, 1.5) -- measured on the flown path;
  * a U-turn is 2R wide; the step length (groundspeed pacing) is unchanged;
  * a waypoint inside the turn circle counts as passed; a final goal there is
    still reached (straight on, then the arc) -- no endless orbit;
  * goal loiter circle: joined without a snap (bank-radius arc), flown in the
    loiter direction (both directions), at its UAV's angle, never backwards;
  * no telemetry, BOT_TURN_LIMIT off, or the loiter ring (leash=False): the old
    instant turn, unchanged.

Run:  python3 test_bot_turn_limit.py
"""

import contextlib
import io
import math
import os
import sys
import unittest
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import stubs  # noqa: E402

stubs.install()

from swarm_tasks.controllers.command import Cmd  # noqa: E402
from swarm_tasks.utils.robot import Bot  # noqa: E402

from medur_swarm import config, state  # noqa: E402
from medur_swarm.uav import guidance  # noqa: E402

G = 9.80665
TICK_S = 0.1
LOITER_M = 300.0


class FreeSim:
    """Bot.step needs a sim: no walls, nothing occupied."""

    def path_crosses_obstacle(self, *a):
        return False

    def check_free(self, *a, **k):
        return True


def make_bot(x=0.0, y=0.0, theta=0.0):
    with contextlib.redirect_stdout(io.StringIO()):  # Bot() prints its state
        b = Bot(x, y, theta=theta)
    b.sim = FreeSim()
    return b


def bank_radius_sim(speed, bank_deg=30.0):
    return speed * speed / (G * math.tan(math.radians(bank_deg))) / 2.0


def wrap(a):
    return math.atan2(math.sin(a), math.cos(a))


def circumradius(p1, p2, p3):
    a = math.dist(p2, p3)
    b = math.dist(p1, p3)
    c = math.dist(p1, p2)
    area2 = abs((p2[0] - p1[0]) * (p3[1] - p1[1]) - (p3[0] - p1[0]) * (p2[1] - p1[1]))
    return a * b * c / (2.0 * area2)


class Base(unittest.TestCase):
    SPEED = 22.0

    def setUp(self):
        self.now = 1000.0
        self.loiter_m = LOITER_M
        self.loiter_dir = 1
        self.saved_time = guidance.time
        self.saved_loiter = guidance.loiter
        guidance.time = SimpleNamespace(monotonic=lambda: self.now)
        guidance.loiter = SimpleNamespace(
            radius_m=lambda i: self.loiter_m, direction=lambda i: self.loiter_dir
        )
        self.saved_cfg = {
            k: getattr(config, k)
            for k in (
                "BOT_TURN_LIMIT",
                "BOT_TURN_RADIUS_FROM_LOITER",
                "BOT_TURN_LOITER_SCALE",
                "UAV_MAX_BANK_DEG",
                "BOT_TURN_MIN_SPEED_MPS",
                "LEASH_PACING",
                "BOT_SMOOTH_AVOIDANCE",
            )
        }
        # The tests' own turn settings, whatever config.py is set to.
        config.BOT_TURN_LIMIT = True
        config.BOT_TURN_RADIUS_FROM_LOITER = True
        config.BOT_TURN_LOITER_SCALE = 1.0
        config.UAV_MAX_BANK_DEG = 30.0
        config.BOT_TURN_MIN_SPEED_MPS = 10.0
        self.saved_master = state.master_flag
        self.saved_vehicles = state.vehicles
        state.master_flag = True
        state.vehicles = [SimpleNamespace(airspeed=self.SPEED, groundspeed=self.SPEED)]
        state.bot_step_last_time.clear()

    def tearDown(self):
        guidance.time = self.saved_time
        guidance.loiter = self.saved_loiter
        for k, v in self.saved_cfg.items():
            setattr(config, k, v)
        state.master_flag = self.saved_master
        state.vehicles = self.saved_vehicles
        state.bot_step_last_time.clear()

    def tick(self):
        self.now += TICK_S


class Turn(Base):
    STEP = 1.1  # sim units this tick

    def turn(self, b, goal, desired, step=None):
        return guidance.arc_limited_turn(0, b, goal, desired, self.STEP if step is None else step)

    def test_turn_per_step_is_step_over_the_loiter_radius(self):
        b = make_bot()
        self.assertAlmostEqual(self.turn(b, (-500.0, 0.0), math.pi / 2), self.STEP / 150.0, places=12)
        self.assertAlmostEqual(b.turn_radius_sim, 150.0)

    def test_turns_the_short_way_both_sides(self):
        b = make_bot()
        self.assertAlmostEqual(self.turn(b, (0.0, -500.0), -math.pi / 2), -self.STEP / 150.0, places=12)

    def test_small_correction_is_taken_exactly(self):
        b = make_bot()
        self.assertAlmostEqual(self.turn(b, (500.0, 1.0), 0.001), 0.001, places=12)

    def test_slow_bot_turns_less_per_tick_same_radius(self):
        b = make_bot()
        self.assertAlmostEqual(self.turn(b, (-500.0, 0.0), math.pi / 2, step=0.165), 0.165 / 150.0, places=12)

    def test_radius_follows_the_aircraft_loiter_radius(self):
        self.loiter_m = 400.0
        b = make_bot()
        self.assertAlmostEqual(self.turn(b, (-500.0, 0.0), math.pi / 2), self.STEP / 200.0, places=12)

    def test_loiter_scale_sets_the_radius_but_never_below_the_bank_radius(self):
        b = make_bot()
        config.BOT_TURN_LOITER_SCALE = 0.5  # 300 m -> 150 m
        self.assertAlmostEqual(self.turn(b, (-500.0, 0.0), math.pi / 2), self.STEP / 75.0, places=12)
        config.BOT_TURN_LOITER_SCALE = 0.1  # 30 m < bank radius 85 m
        self.assertAlmostEqual(
            self.turn(b, (-500.0, 0.0), math.pi / 2), self.STEP / bank_radius_sim(self.SPEED), places=12
        )

    def test_turn_radius_is_printed_once_per_change(self):
        guidance._turn_radius_logged.clear()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            b = make_bot()
            for _ in range(5):
                self.turn(b, (-500.0, 0.0), math.pi / 2)
            config.BOT_TURN_LOITER_SCALE = 0.5
            self.turn(b, (-500.0, 0.0), math.pi / 2)
        lines = [l for l in out.getvalue().splitlines() if l.startswith("[bot-turn]")]
        self.assertEqual(len(lines), 2, lines)
        self.assertIn("300 m (150 plot units) from WP_LOITER_RAD 300 m x 1", lines[0])
        self.assertIn("150 m (75 plot units) from WP_LOITER_RAD 300 m x 0.5", lines[1])

    def test_bank_radius_when_loiter_radius_unknown_smaller_or_off(self):
        bank = bank_radius_sim(self.SPEED)
        for loiter_m, from_loiter in ((None, True), (50.0, True), (300.0, False)):
            self.loiter_m = loiter_m
            config.BOT_TURN_RADIUS_FROM_LOITER = from_loiter
            b = make_bot()
            self.assertAlmostEqual(self.turn(b, (-500.0, 0.0), math.pi / 2), self.STEP / bank, places=12)

    def test_bank_angle_is_the_user_setting(self):
        self.loiter_m = None
        config.UAV_MAX_BANK_DEG = 45.0
        b = make_bot()
        self.assertAlmostEqual(
            self.turn(b, (-500.0, 0.0), math.pi / 2), self.STEP / bank_radius_sim(self.SPEED, 45.0), places=12
        )

    def test_goal_inside_the_turn_circle_flies_straight(self):
        b = make_bot()
        self.assertEqual(self.turn(b, (0.0, 100.0), math.pi / 2), 0.0)  # 200 m left
        # ... but turning AWAY from it (e.g. avoidance) is still allowed.
        self.assertLess(self.turn(b, (0.0, 100.0), -math.pi / 2), 0.0)

    def test_old_turn_without_telemetry_or_when_off(self):
        b = make_bot()
        state.vehicles = [SimpleNamespace(airspeed=0, groundspeed=0)]
        self.assertIsNone(self.turn(b, (-500.0, 0.0), math.pi / 2))
        self.assertIsNone(b.turn_radius_sim)
        state.vehicles = []
        self.assertIsNone(self.turn(b, (-500.0, 0.0), math.pi / 2))
        state.vehicles = [SimpleNamespace(airspeed=self.SPEED, groundspeed=self.SPEED)]
        config.BOT_TURN_LIMIT = False
        self.assertIsNone(self.turn(b, (-500.0, 0.0), math.pi / 2))
        config.BOT_TURN_LIMIT = True
        state.master_flag = False
        self.assertIsNone(self.turn(b, (-500.0, 0.0), math.pi / 2))


class Waypoint(Base):
    def test_point_inside_a_turn_circle_counts_as_passed(self):
        b = make_bot()
        b.turn_radius_sim = 150.0
        self.assertTrue(guidance.bot_at_waypoint(b, (0.0, 100.0), 15))  # 200 m left
        self.assertTrue(guidance.bot_at_waypoint(b, (0.0, -100.0), 15))  # 200 m right
        self.assertTrue(guidance.bot_at_waypoint(b, (-20.0, 60.0), 15))  # just passed, left
        self.assertFalse(guidance.bot_at_waypoint(b, (100.0, 0.0), 15))  # straight ahead
        self.assertFalse(guidance.bot_at_waypoint(b, (-100.0, 0.0), 15))  # straight behind
        self.assertFalse(guidance.bot_at_waypoint(b, (0.0, 320.0), 15))  # beyond the circle

    def test_unchanged_without_a_turn_radius(self):
        b = make_bot()
        self.assertFalse(guidance.bot_at_waypoint(b, (0.0, 100.0), 15))
        b.turn_radius_sim = None
        self.assertFalse(guidance.bot_at_waypoint(b, (0.0, 100.0), 15))
        self.assertTrue(guidance.bot_at_waypoint(b, (10.0, 10.0), 15))
        self.assertTrue(guidance.bot_at_waypoint(b, (2.0, 2.0), 15, is_curve=True))


class Pacing(Base):
    """advance_bot_with_uav_pacing end to end with a real Bot: only the
    steering field and the telemetry readers are faked."""

    def setUp(self):
        super().setUp()
        self.leash = 1.0
        self.saved_fns = {
            n: getattr(guidance, n)
            for n in ("print_sim_vs_real_latlon_with_bot", "signed_uav_lead", "cvg", "_leash_factor")
        }
        guidance.print_sim_vs_real_latlon_with_bot = lambda b, i, label="": 50.0
        guidance.signed_uav_lead = lambda i, b: None
        guidance._leash_factor = lambda i, dis, lead: self.leash
        guidance.cvg = SimpleNamespace(goal_area_cvg=self.toward_goal)
        state.s = SimpleNamespace(swarm=[])

    def tearDown(self):
        for n, f in self.saved_fns.items():
            setattr(guidance, n, f)
        super().tearDown()

    @staticmethod
    def toward_goal(i, b, goal):
        dx, dy = goal[0] - b.x, goal[1] - b.y
        n = math.hypot(dx, dy) or 1.0
        return Cmd([dx / n, dy / n])

    def fly(self, b, goal, ticks, leash=True):
        state.s.swarm = [b]
        path, headings = [(b.x, b.y)], [b.theta]
        for _ in range(ticks):
            self.tick()
            guidance.advance_bot_with_uav_pacing(0, b, goal, label="test", leash=leash)
            path.append((b.x, b.y))
            headings.append(b.theta)
            if math.hypot(goal[0] - b.x, goal[1] - b.y) < 15:
                break
        return path, headings

    def assert_turns_within_arc(self, path, headings, radius_sim):
        # From tick 2 (tick 1 has dt 0 and does not move).
        for k in range(2, len(path)):
            leg = math.dist(path[k - 1], path[k])
            dtheta = abs(wrap(headings[k] - headings[k - 1]))
            self.assertLessEqual(dtheta, leg / radius_sim + 1e-9)

    def test_path_radius_is_the_loiter_radius_at_any_leash(self):
        for leash in (0.15, 1.0, 1.5):
            with self.subTest(leash=leash):
                self.leash = leash
                state.bot_step_last_time.clear()
                b = make_bot(theta=0.0)
                path, headings = self.fly(b, (-3000.0, 0.0), 300)  # goal behind: long turn
                self.assert_turns_within_arc(path, headings, 150.0)
                mid = len(path) // 2
                r = circumradius(path[5], path[mid], path[-5])
                self.assertAlmostEqual(2.0 * r, LOITER_M, delta=0.02 * LOITER_M)

    def test_path_radius_follows_a_400_m_loiter_radius(self):
        self.loiter_m = 400.0
        b = make_bot(theta=0.0)
        path, _ = self.fly(b, (-3000.0, 0.0), 300)
        r = circumradius(path[5], path[150], path[-5])
        self.assertAlmostEqual(2.0 * r, 400.0, delta=8.0)

    def test_u_turn_is_twice_the_loiter_radius_wide(self):
        b = make_bot(theta=0.0)  # heading +x
        goal = (-5000.0, 0.0)  # straight behind
        path, headings = self.fly(b, goal, 6000)
        self.assert_turns_within_arc(path, headings, 150.0)
        width_m = 2.0 * max(abs(y) for _, y in path)
        self.assertAlmostEqual(width_m, 2 * LOITER_M, delta=6.0)

    def test_step_length_is_still_the_groundspeed_step(self):
        b = make_bot()
        path, _ = self.fly(b, (-600.0, 300.0), 50)
        legs = [math.dist(p, q) for p, q in zip(path[2:], path[3:])]
        for leg in legs:
            self.assertAlmostEqual(leg, self.SPEED * TICK_S / 2.0, places=6)

    def test_goal_inside_the_turn_circle_is_reached_not_orbited(self):
        b = make_bot(theta=0.0)
        goal = (0.0, 100.0)  # 200 m to the left: inside the 300 m turn circle
        path, headings = self.fly(b, goal, 3000)
        self.assert_turns_within_arc(path, headings, 150.0)
        self.assertLess(math.hypot(goal[0] - b.x, goal[1] - b.y), 15)
        # Straight on, then about one circle: < 2 laps' worth of travel.
        self.assertLess(len(path) * self.SPEED * TICK_S, 2 * 2 * math.pi * LOITER_M)

    def test_old_instant_turn_when_off_and_on_the_loiter_ring(self):
        for leash, limit_on in ((True, False), (False, True)):
            config.BOT_TURN_LIMIT = limit_on
            state.bot_step_last_time.clear()
            b = make_bot(theta=0.0)
            self.fly(b, (0.0, 600.0), 2, leash=leash)
            # Old Bot.move: ~90 deg turned on the first tick.
            self.assertGreater(abs(b.theta), math.radians(80))


class LoiterCircle(Base):
    """advance_bot_on_loiter_circle: the UAV orbits the goal at 300 m; the
    bot is handed over flying straight at the centre (the old 90 deg snap)."""

    CENTRE = (1000.0, 1000.0)
    R_SIM = LOITER_M / 2.0

    def setUp(self):
        super().setUp()
        self.uav_angle = 0.0
        self.saved_points = guidance.live_gps_plot_points
        guidance.live_gps_plot_points = lambda: [self.uav_xy()]

    def tearDown(self):
        guidance.live_gps_plot_points = self.saved_points
        super().tearDown()

    def uav_xy(self):
        cx, cy = self.CENTRE
        return (cx + self.R_SIM * math.cos(self.uav_angle), cy + self.R_SIM * math.sin(self.uav_angle))

    def orbit(self, b, ticks):
        cx, cy = self.CENTRE
        path, headings, angles = [(b.x, b.y)], [b.theta], []
        for _ in range(ticks):
            self.tick()
            # UAV flies its orbit at groundspeed (clockwise = decreasing angle).
            self.uav_angle -= self.loiter_dir * self.SPEED * TICK_S / LOITER_M
            self.assertTrue(guidance.advance_bot_on_loiter_circle(0, b, self.CENTRE))
            path.append((b.x, b.y))
            headings.append(b.theta)
            angles.append(math.atan2(b.y - cy, b.x - cx))
        return path, headings, angles

    def check(self, start_offset_rad):
        cx, cy = self.CENTRE
        a0 = self.uav_angle - self.loiter_dir * start_offset_rad  # + = bot ahead
        b = make_bot(cx + self.R_SIM * math.cos(a0), cy + self.R_SIM * math.sin(a0), theta=a0 + math.pi)
        path, headings, angles = self.orbit(b, 3000)
        bank = bank_radius_sim(self.SPEED)
        for k in range(1, len(path)):
            leg = math.dist(path[k - 1], path[k])
            dtheta = abs(wrap(headings[k] - headings[k - 1]))
            self.assertLessEqual(dtheta, leg / bank + 1e-9)  # no snap
            if leg > 1e-9:  # only ever forwards along its own heading
                mid = headings[k - 1] + wrap(headings[k] - headings[k - 1]) / 2
                along = (path[k][0] - path[k - 1][0]) * math.cos(mid) + (path[k][1] - path[k - 1][1]) * math.sin(mid)
                self.assertGreater(along, 0.0)
        # Settled: on the circle, at the UAV's angle, going the loiter way.
        for k in range(-200, 0):
            r = math.hypot(path[k][0] - cx, path[k][1] - cy)
            self.assertAlmostEqual(2 * r, LOITER_M, delta=0.02 * LOITER_M)
        lead_m = LOITER_M * wrap(self.loiter_dir * (self.uav_angle - angles[-1]))
        self.assertLess(abs(lead_m), 10.0)
        progress = wrap(angles[-1] - angles[-2]) * -self.loiter_dir
        self.assertGreater(progress, 0.0)

    def test_joins_clockwise_without_snap_and_rides_with_its_uav(self):
        self.check(start_offset_rad=0.25)  # bot 75 m ahead at handoff

    def test_joins_anticlockwise_too(self):
        self.loiter_dir = -1
        self.check(start_offset_rad=0.25)

    def test_catches_up_from_behind(self):
        self.check(start_offset_rad=-0.6)

    def test_old_chord_move_when_off(self):
        config.BOT_TURN_LIMIT = False
        cx, cy = self.CENTRE
        b = make_bot(cx, cy + self.R_SIM, theta=math.pi)  # top, heading -x
        self.orbit(b, 3)
        self.assertGreater(abs(wrap(b.theta - math.pi)), math.radians(60))
        # Old move: straight at the UAV's spot, heading snapped onto the chord.
        ux, uy = self.uav_xy()
        self.assertLess(abs(wrap(b.theta - math.atan2(uy - b.y, ux - b.x))), 0.05)


if __name__ == "__main__":
    unittest.main()
