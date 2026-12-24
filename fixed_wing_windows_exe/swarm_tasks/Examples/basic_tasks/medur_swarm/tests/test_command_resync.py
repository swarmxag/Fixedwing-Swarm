"""A command starts from where the aircraft actually are, and a task whose
aircraft is not in GUIDED waits on that aircraft instead of drifting away.

P1: a bot that has drifted from its aircraft is moved back onto it when a
    command arrives -- including a bot with a running task, which nothing
    used to correct, and including a command handled concurrently.
P2: a bot still holding the healthy UAV_BOT_GAP_M lead is left alone, so a
    command does not throw away correct progress for a UAV it never selected.
P3: while an aircraft is not in GUIDED its task is held, its bot rides the
    aircraft, and no guided target is sent; the switch back to GUIDED
    re-anchors once and the mission continues from the real position.
P4: gap watchdog -- in GUIDED, a bot more than BOT_RESYNC_GAP_M from its
    aircraft is re-anchored on it (throttled, not while banked hard), a bot
    within the limit is left alone, and nothing is sent to the aircraft.

Run:  python3 test_command_resync.py
"""

import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
os.environ.setdefault("SWARM_CMD_PORT", "12968")
os.environ.setdefault("SWARM_CTL_PORT", "12962")
os.environ.setdefault("SWARM_STATE_DIR", tempfile.mkdtemp())
sys.path.insert(0, HERE)
import stubs  # noqa: E402

stubs.install()

import locatePosition  # noqa: E402

from medur_swarm import config, state  # noqa: E402
from medur_swarm.uav import goto, mode_gate, telemetry  # noqa: E402

ORIGIN = [17.0, 78.0]


class Frame:
    def __init__(self, lat, lon, alt):
        self.lat, self.lon, self.alt = lat, lon, alt


class Location:
    def __init__(self, lat, lon, alt):
        self.global_relative_frame = Frame(lat, lon, alt)


class Mode:
    def __init__(self, name):
        self.name = name


class Attitude:
    def __init__(self, roll=0.0):
        self.roll = roll  # radians, as dronekit reports it


class Vehicle:
    def __init__(self, lat, lon, alt=150.0, mode="GUIDED", heading=90.0):
        self.location = Location(lat, lon, alt)
        self.attitude = Attitude()
        self.mode = Mode(mode)
        self.armed = True
        self.heading = heading
        self.groundspeed = 25.0
        self.sent = []

    def simple_goto(self, location):
        self.sent.append(location)


class Bot:
    def __init__(self, x, y):
        self.x, self.y, self.theta = x, y, 0.0


class Sim:
    def __init__(self, swarm):
        self.swarm = swarm

    def remove_bot(self, index):
        self.swarm.pop(index)


def sim_xy(lat, lon):
    """Where a bot sits in the sim frame for a given lat/lon (half-scale)."""
    x, y = locatePosition.geoToCart(ORIGIN, config.END_DISTANCE, [lat, lon])
    return x / 2.0, y / 2.0


def offset(lat, metres):
    """A latitude `metres` north of `lat` (~111.32 km per degree)."""
    return lat + metres / 111320.0


class Base(unittest.TestCase):
    """Three UAVs in a line, each with its bot placed exactly on it."""

    def setUp(self):
        self.saved = (
            config.COMMAND_RESYNC_TOLERANCE_M,
            config.MODE_GATE_ENABLED,
            config.GPS_RESYNC_INTERVAL,
            config.BOT_RESYNC_GAP_M,
            config.BOT_RESYNC_INTERVAL_S,
            config.BOT_RESYNC_CHECK_S,
            config.BOT_RESYNC_MAX_ROLL_DEG,
        )
        config.COMMAND_RESYNC_TOLERANCE_M = 100.0
        config.MODE_GATE_ENABLED = True
        config.BOT_RESYNC_GAP_M = 100.0
        config.BOT_RESYNC_INTERVAL_S = 2.0
        config.BOT_RESYNC_CHECK_S = 0.5
        config.BOT_RESYNC_MAX_ROLL_DEG = 15.0
        mode_gate._last_gap_resync.clear()
        mode_gate._last_gap_check.clear()
        state.origin = ORIGIN
        state.master_flag = True
        self.lats = [17.00, 17.01, 17.02]
        state.vehicles = [Vehicle(lat, 78.0) for lat in self.lats]
        state.pos_array = [1, 2, 3]
        state.s = Sim([Bot(*sim_xy(lat, 78.0)) for lat in self.lats])
        state.robots = [(0, 0)] * 3
        state.active_goal_tasks = {}
        state.task_owner = {}
        state.bot_step_last_time = {}
        state.uav_lookahead_points = {}
        state.goal_min_distance = {}
        state.last_gps_resync = {}
        state.command_uavs = {1, 2, 3}
        mode_gate._held.clear()
        goto._last.clear()
        goto._warned.clear()

    def tearDown(self):
        (
            config.COMMAND_RESYNC_TOLERANCE_M,
            config.MODE_GATE_ENABLED,
            config.GPS_RESYNC_INTERVAL,
            config.BOT_RESYNC_GAP_M,
            config.BOT_RESYNC_INTERVAL_S,
            config.BOT_RESYNC_CHECK_S,
            config.BOT_RESYNC_MAX_ROLL_DEG,
        ) = self.saved
        state.vehicles, state.pos_array = [], []
        state.active_goal_tasks = {}
        mode_gate._held.clear()
        mode_gate._last_gap_resync.clear()
        mode_gate._last_gap_check.clear()

    def put_bot(self, i, lat, lon=78.0):
        state.s.swarm[i] = Bot(*sim_xy(lat, lon))

    def gap(self, i):
        return telemetry.bot_gap_m(i)

    def give_task(self, i):
        state.active_goal_tasks[i] = {
            "type": "goal",
            "goals": [sim_xy(17.05, 78.0)],
            "goal_index": 0,
        }


class CommandResync(Base):
    def test_drifted_bot_with_a_task_is_moved_back_onto_its_aircraft(self):
        """The AUTO-drift case: nothing used to correct this bot."""
        self.give_task(1)
        self.put_bot(1, 17.00)  # ~1.1 km from vehicle 1, which is at 17.01
        self.assertGreater(self.gap(1), 1000)
        telemetry.sync_swarm_with_telemetry()
        self.assertLess(self.gap(1), 1.0)

    def test_bot_holding_the_healthy_lead_is_left_alone(self):
        self.give_task(1)
        self.put_bot(1, offset(17.01, 50))  # the UAV_BOT_GAP_M lead
        before = (state.s.swarm[1].x, state.s.swarm[1].y)
        telemetry.sync_swarm_with_telemetry()
        self.assertEqual((state.s.swarm[1].x, state.s.swarm[1].y), before)

    def test_bot_just_past_the_tolerance_is_moved(self):
        self.give_task(1)
        self.put_bot(1, offset(17.01, 150))
        telemetry.sync_swarm_with_telemetry()
        self.assertLess(self.gap(1), 1.0)

    def test_zero_tolerance_moves_every_bot(self):
        config.COMMAND_RESYNC_TOLERANCE_M = 0
        self.give_task(1)
        self.put_bot(1, offset(17.01, 50))  # a healthy lead
        telemetry.sync_swarm_with_telemetry()
        self.assertLess(self.gap(1), 1.0)

    def test_idle_bots_are_always_refreshed(self):
        self.put_bot(2, 17.00)  # idle, far from vehicle 2 at 17.02
        telemetry.sync_swarm_with_telemetry()
        self.assertLess(self.gap(2), 1.0)

    def test_resync_clears_the_state_derived_from_the_old_position(self):
        self.give_task(1)
        self.put_bot(1, 17.00)
        state.bot_step_last_time[1] = 1.0
        state.uav_lookahead_points[1] = (5.0, 5.0)
        state.goal_min_distance[1] = 42.0
        telemetry.sync_swarm_with_telemetry()
        self.assertNotIn(1, state.bot_step_last_time)
        self.assertNotIn(1, state.uav_lookahead_points)
        self.assertNotIn(1, state.goal_min_distance)

    def test_the_task_itself_survives_the_resync(self):
        self.give_task(1)
        self.put_bot(1, 17.00)
        telemetry.sync_swarm_with_telemetry()
        self.assertEqual(state.active_goal_tasks[1]["goal_index"], 0)
        self.assertIn(1, state.active_goal_tasks)

    def test_bot_heading_follows_the_aircraft(self):
        self.give_task(1)
        self.put_bot(1, 17.00)
        state.s.swarm[1].theta = 3.0
        state.vehicles[1].heading = 0.0  # due north -> pi/2 in the sim frame
        telemetry.sync_swarm_with_telemetry()
        self.assertAlmostEqual(state.s.swarm[1].theta, 1.5707963, places=4)

    def test_a_uav_without_a_fix_is_skipped_not_crashed(self):
        self.give_task(1)
        self.put_bot(1, 17.00)
        state.vehicles[1].location = Location(None, None, None)
        telemetry.sync_swarm_with_telemetry()  # must not raise
        self.assertIn(1, state.active_goal_tasks)


class ConcurrentPath(Base):
    """A selected-UAV command handled without preempting the running mission
    went straight to the handlers and re-anchored nothing."""

    def test_check_for_new_command_resyncs_before_handling(self):
        from medur_swarm.communication import dispatch
        from medur_swarm.communication.sockets import pending_command

        self.give_task(1)
        self.put_bot(1, 17.00)
        self.assertGreater(self.gap(1), 1000)

        calls = []
        real = dispatch.sync_swarm_with_telemetry
        dispatch.sync_swarm_with_telemetry = lambda: (
            calls.append(1),
            real(),
        )
        saved_seq = (pending_command.seq, pending_command.data)
        try:
            pending_command.seq = 99
            pending_command.data = b"goal_[[17.05,78.0]]_1_50_[1]"
            state.handled_concurrent_command_seq = 0
            state.last_seq = 0
            try:
                dispatch.check_for_new_command(1)
            except Exception:
                pass  # whatever the handlers do, the resync must have run
        finally:
            dispatch.sync_swarm_with_telemetry = real
            pending_command.seq, pending_command.data = saved_seq
        self.assertEqual(len(calls), 1, "concurrent path did not resync")
        self.assertLess(self.gap(1), 1.0)


class ModeGate(Base):
    def test_not_guided_holds_the_bot_on_its_aircraft(self):
        self.give_task(1)
        state.vehicles[1].mode = Mode("AUTO")
        self.put_bot(1, 17.00)  # drifted
        self.assertFalse(mode_gate.ready(1))
        self.assertLess(self.gap(1), 1.0, "bot was not put on its aircraft")

    def test_guided_is_never_held(self):
        self.give_task(1)
        self.assertTrue(mode_gate.ready(1))
        self.assertEqual(mode_gate.held_states(), {})

    def test_hold_is_reported_for_the_gcs(self):
        state.vehicles[1].mode = Mode("AUTO")
        mode_gate.ready(1)
        self.assertIn(2, mode_gate.held_states())  # sys_id 2 is index 1
        self.assertTrue(mode_gate.held_states()[2].startswith("AUTO"))

    def test_switch_to_guided_reanchors_once_and_resumes(self):
        self.give_task(1)
        state.vehicles[1].mode = Mode("AUTO")
        self.assertFalse(mode_gate.ready(1))
        self.put_bot(1, 17.00)  # drifted while held
        state.bot_step_last_time[1] = 1.0
        state.uav_lookahead_points[1] = (5.0, 5.0)

        state.vehicles[1].mode = Mode("GUIDED")
        self.assertTrue(mode_gate.ready(1))
        self.assertLess(self.gap(1), 1.0)
        self.assertNotIn(1, state.bot_step_last_time)
        self.assertNotIn(1, state.uav_lookahead_points)
        self.assertEqual(mode_gate.held_states(), {})
        # The task is intact: the mission continues, it does not restart.
        self.assertEqual(state.active_goal_tasks[1]["goal_index"], 0)

    def test_hold_does_not_touch_other_uavs(self):
        state.vehicles[1].mode = Mode("AUTO")
        mode_gate.ready(1)
        self.assertTrue(mode_gate.ready(0))
        self.assertTrue(mode_gate.ready(2))
        self.assertEqual(list(mode_gate.held_states()), [2])

    def test_no_telemetry_is_not_held(self):
        state.vehicles[1].mode = Mode(None)
        self.assertTrue(mode_gate.ready(1))

    def test_disabled_gate_never_holds(self):
        config.MODE_GATE_ENABLED = False
        state.vehicles[1].mode = Mode("AUTO")
        self.assertTrue(mode_gate.ready(1))

    def test_removed_uav_drops_its_hold(self):
        state.vehicles[1].mode = Mode("AUTO")
        mode_gate.ready(1)
        mode_gate.forget(2)
        self.assertEqual(mode_gate.held_states(), {})


class GapWatchdog(Base):
    """In GUIDED, a bot over BOT_RESYNC_GAP_M from its aircraft goes back on it."""

    def far(self, i=1, metres=150):
        """Put bot i `metres` north of its aircraft (lat self.lats[i])."""
        self.put_bot(i, offset(self.lats[i], metres))

    def allow_next_check(self, sys_id=2):
        """Let the next ready() measure and resync again (skip the throttles)."""
        mode_gate._last_gap_check.pop(sys_id, None)
        mode_gate._last_gap_resync.pop(sys_id, None)

    def test_bot_over_the_limit_is_put_back_on_its_aircraft(self):
        self.give_task(1)
        self.far(1, 150)
        self.assertGreater(self.gap(1), 100)
        self.assertTrue(mode_gate.ready(1), "GUIDED must still drive the bot")
        self.assertLess(self.gap(1), 1.0)

    def test_bot_within_the_limit_is_left_alone(self):
        self.give_task(1)
        self.far(1, 60)  # a normal follow gap
        before = (state.s.swarm[1].x, state.s.swarm[1].y)
        self.assertTrue(mode_gate.ready(1))
        self.assertEqual((state.s.swarm[1].x, state.s.swarm[1].y), before)

    def test_resync_clears_the_state_built_from_the_old_position(self):
        self.give_task(1)
        self.far(1, 150)
        state.bot_step_last_time[1] = 1.0
        state.uav_lookahead_points[1] = (5.0, 5.0)
        state.goal_min_distance[1] = 42.0
        mode_gate.ready(1)
        self.assertNotIn(1, state.bot_step_last_time)
        self.assertNotIn(1, state.uav_lookahead_points)
        self.assertNotIn(1, state.goal_min_distance)

    def test_heading_follows_the_aircraft(self):
        self.give_task(1)
        self.far(1, 150)
        state.s.swarm[1].theta = 3.0
        state.vehicles[1].heading = 0.0  # due north -> pi/2 in the sim frame
        mode_gate.ready(1)
        self.assertAlmostEqual(state.s.swarm[1].theta, 1.5707963, places=4)

    def test_the_task_survives_the_resync(self):
        self.give_task(1)
        self.far(1, 150)
        mode_gate.ready(1)
        self.assertIn(1, state.active_goal_tasks)
        self.assertEqual(state.active_goal_tasks[1]["goal_index"], 0)

    def test_nothing_is_sent_to_the_aircraft(self):
        self.give_task(1)
        self.far(1, 150)
        mode_gate.ready(1)
        self.assertEqual(state.vehicles[1].sent, [])

    def test_at_most_one_resync_per_interval(self):
        self.give_task(1)
        self.far(1, 150)
        mode_gate.ready(1)
        self.assertLess(self.gap(1), 1.0)
        self.far(1, 150)  # drifted off again straight away
        mode_gate._last_gap_check.pop(2, None)  # past the check interval only
        mode_gate.ready(1)
        self.assertGreater(self.gap(1), 100, "resynced again inside the interval")
        self.allow_next_check()
        mode_gate.ready(1)
        self.assertLess(self.gap(1), 1.0)

    def test_not_while_banked_beyond_the_roll_limit(self):
        self.give_task(1)
        self.far(1, 150)
        state.vehicles[1].attitude.roll = 0.5236  # 30 degrees
        mode_gate.ready(1)
        self.assertGreater(self.gap(1), 100, "resynced in the middle of a turn")
        state.vehicles[1].attitude.roll = -0.0873  # rolled out: -5 degrees
        self.allow_next_check()
        mode_gate.ready(1)
        self.assertLess(self.gap(1), 1.0)

    def test_unknown_roll_does_not_block(self):
        self.give_task(1)
        self.far(1, 150)
        state.vehicles[1].attitude = None
        mode_gate.ready(1)
        self.assertLess(self.gap(1), 1.0)

    def test_roll_limit_none_resyncs_at_any_bank(self):
        config.BOT_RESYNC_MAX_ROLL_DEG = None
        self.give_task(1)
        self.far(1, 150)
        state.vehicles[1].attitude.roll = 0.5236
        mode_gate.ready(1)
        self.assertLess(self.gap(1), 1.0)

    def test_zero_limit_disables_it(self):
        config.BOT_RESYNC_GAP_M = 0
        self.give_task(1)
        self.far(1, 500)
        mode_gate.ready(1)
        self.assertGreater(self.gap(1), 400)

    def test_works_with_the_hold_disabled_too(self):
        config.MODE_GATE_ENABLED = False
        self.give_task(1)
        self.far(1, 150)
        self.assertTrue(mode_gate.ready(1))
        self.assertLess(self.gap(1), 1.0)

    def test_not_in_guided_is_still_a_hold_not_a_watchdog_resync(self):
        self.give_task(1)
        state.vehicles[1].mode = Mode("RTL")
        self.far(1, 150)
        self.assertFalse(mode_gate.ready(1))  # held, bot rides the aircraft
        self.assertLess(self.gap(1), 1.0)
        self.assertNotIn(2, mode_gate._last_gap_resync)

    def test_switch_back_to_guided_counts_as_the_latest_resync(self):
        self.give_task(1)
        state.vehicles[1].mode = Mode("RTL")
        mode_gate.ready(1)
        state.vehicles[1].mode = Mode("GUIDED")
        mode_gate.ready(1)  # re-entry re-anchor
        self.assertIn(2, mode_gate._last_gap_resync)

    def test_no_fix_is_not_resynced_and_does_not_crash(self):
        self.give_task(1)
        state.vehicles[1].location = Location(None, None, None)
        self.assertTrue(mode_gate.ready(1))

    def test_other_uavs_are_not_touched(self):
        self.give_task(1)
        self.far(1, 150)
        self.far(2, 60)
        before = (state.s.swarm[2].x, state.s.swarm[2].y)
        mode_gate.ready(1)
        self.assertEqual((state.s.swarm[2].x, state.s.swarm[2].y), before)

    def test_forget_drops_the_throttle(self):
        self.give_task(1)
        self.far(1, 150)
        mode_gate.ready(1)
        mode_gate.forget(2)
        self.assertNotIn(2, mode_gate._last_gap_resync)
        self.assertNotIn(2, mode_gate._last_gap_check)


class GotoGuard(Base):
    """ArduPlane refuses a guided target outside GUIDED, so nothing is sent."""

    def point(self):
        from dronekit import LocationGlobalRelative

        return LocationGlobalRelative(17.05, 78.0, 150.0)

    def test_nothing_is_sent_outside_guided(self):
        state.vehicles[0].mode = Mode("AUTO")
        self.assertFalse(goto.send_goto(state.vehicles[0], self.point()))
        self.assertEqual(state.vehicles[0].sent, [])

    def test_force_does_not_override_the_mode(self):
        state.vehicles[0].mode = Mode("RTL")
        self.assertFalse(goto.send_goto(state.vehicles[0], self.point(), force=True))
        self.assertEqual(state.vehicles[0].sent, [])

    def test_guided_still_sends(self):
        self.assertTrue(goto.send_goto(state.vehicles[0], self.point()))
        self.assertEqual(len(state.vehicles[0].sent), 1)

    def test_unknown_mode_still_sends(self):
        state.vehicles[0].mode = Mode(None)
        self.assertTrue(goto.send_goto(state.vehicles[0], self.point()))


if __name__ == "__main__":
    unittest.main(verbosity=2)
