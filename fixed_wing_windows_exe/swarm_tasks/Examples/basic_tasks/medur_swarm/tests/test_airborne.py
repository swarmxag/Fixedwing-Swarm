"""Only airborne UAVs take mission commands; idle bots follow their UAV's GPS;
the status reports each UAV's FC loiter radius.

P2: with 3 of 10 UAVs flying and a command given to "all" (nothing selected),
the 7 on the ground must not keep the goal and fly it after takeoff.
P1: a UAV circling its first guided point after takeoff must not stay at home
in the simulation (display / bot avoidance).

Run:  python3 test_airborne.py
"""

import os
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
os.environ.setdefault("SWARM_CMD_PORT", "12898")
os.environ.setdefault("SWARM_CTL_PORT", "12892")
os.environ.setdefault("SWARM_STATE_DIR", tempfile.mkdtemp())
sys.path.insert(0, HERE)
import stubs  # noqa: E402

stubs.install()

import locatePosition  # noqa: E402

from medur_swarm import config, state  # noqa: E402
from medur_swarm.communication import sockets  # noqa: E402
from medur_swarm.tasks import home  # noqa: E402
from medur_swarm.uav import airborne, telemetry  # noqa: E402
from medur_swarm.utils import selected_swarm_indexes  # noqa: E402

ORIGIN = (26.0, 70.0)


class FakeVehicle:
    def __init__(self, armed=True, mode="GUIDED", alt=150.0, lat=26.01, lon=70.01,
                 loiter_rad=None):
        self.armed = armed
        self.mode = SimpleNamespace(name=mode)
        self.location = SimpleNamespace(
            global_relative_frame=SimpleNamespace(lat=lat, lon=lon, alt=alt)
        )
        self.commanded = []
        params = {} if loiter_rad is None else {"WP_LOITER_RAD": loiter_rad}
        self.parameters = SimpleNamespace(
            get=lambda name, wait_ready=True: params.get(name)
        )

    def simple_goto(self, point):
        self.commanded.append(point)


def grounded():
    return FakeVehicle(armed=False, mode="MANUAL", alt=0.0)


class Base(unittest.TestCase):
    def setUp(self):
        self.saved = (
            state.master_flag, state.vehicles, state.pos_array, state.origin,
            dict(state.takeoff_heights), set(state.command_uavs), state.s,
            state.robots, dict(state.last_gps_resync), state.same_alt_flag,
            list(state.different_height),
        )
        state.master_flag = True
        state.origin = ORIGIN
        state.takeoff_heights.clear()
        state.command_uavs = set()
        state.last_gps_resync.clear()
        state.same_alt_flag = False

    def tearDown(self):
        (
            state.master_flag, state.vehicles, state.pos_array, state.origin,
            heights, uavs, state.s, state.robots, resync, state.same_alt_flag,
            different,
        ) = self.saved
        state.takeoff_heights.clear()
        state.takeoff_heights.update(heights)
        state.command_uavs = uavs
        state.last_gps_resync.clear()
        state.last_gps_resync.update(resync)
        state.different_height[:] = different

    def fleet(self, vehicles, ids=None):
        state.vehicles = vehicles
        state.pos_array = ids or list(range(1, len(vehicles) + 1))


class AirborneRule(Base):
    def test_disarmed_is_never_airborne(self):
        self.fleet([FakeVehicle(armed=False, mode="GUIDED", alt=200)])
        self.assertFalse(airborne.is_airborne(0))

    def test_guided_counts_without_takeoff_height(self):
        self.fleet([FakeVehicle(mode="GUIDED", alt=40)])
        self.assertTrue(airborne.is_airborne(0))

    def test_climbing_below_takeoff_height_is_not_airborne(self):
        self.fleet([FakeVehicle(mode="TAKEOFF", alt=80)])
        state.takeoff_heights[1] = 150
        self.assertFalse(airborne.is_airborne(0))

    def test_takeoff_height_reached_counts_before_guided(self):
        self.fleet([FakeVehicle(mode="TAKEOFF", alt=150 - config.TAKEOFF_REACHED_TOLERANCE_M)])
        state.takeoff_heights[1] = 150
        self.assertTrue(airborne.is_airborne(0))

    def test_no_takeoff_height_and_not_guided_is_not_airborne(self):
        self.fleet([FakeVehicle(mode="TAKEOFF", alt=500)])
        self.assertFalse(airborne.is_airborne(0))

    def test_takeoff_heights_are_merged_per_uav(self):
        airborne.apply_takeoff_heights(b'takeoff_heights,{"1": 100, "2": 110}')
        airborne.apply_takeoff_heights(b'takeoff_heights,{"5": 140}')
        self.assertEqual(state.takeoff_heights, {1: 100.0, 2: 110.0, 5: 140.0})

    def test_other_payloads_are_not_takeoff_heights(self):
        self.assertFalse(airborne.apply_takeoff_heights(b"goal_[[1,2]]_1_50_[1]"))


class Selection(Base):
    def setUp(self):
        super().setUp()
        # 10 UAVs: 1-3 flying, 4-10 on the ground.
        self.fleet([FakeVehicle() for _ in range(3)] + [grounded() for _ in range(7)])

    def test_nothing_selected_means_all_airborne(self):
        self.assertEqual(selected_swarm_indexes([]), [0, 1, 2])

    def test_selected_grounded_uav_is_left_out(self):
        self.assertEqual(selected_swarm_indexes(["01", "04"]), [0])

    def test_command_for_only_grounded_uavs_is_refused(self):
        from medur_swarm.boundary import FenceViolation, NoAirborneUAV

        with self.assertRaises(NoAirborneUAV) as refused:
            selected_swarm_indexes(["04", "05"])
        # Refused like a fence violation: nothing assigned, clean status.
        self.assertIsInstance(refused.exception, FenceViolation)
        self.assertIn("4,5", str(refused.exception))
        self.assertEqual(state.command_uavs, set())

    def test_altitude_commands_still_reach_grounded_uavs(self):
        self.assertEqual(
            selected_swarm_indexes([], airborne_only=False), list(range(10))
        )

    def test_selected_airborne_uavs_may_be_commanded(self):
        selected_swarm_indexes(["02", "03"])
        self.assertTrue(airborne.may_command(1))
        self.assertTrue(airborne.may_command(2))
        self.assertFalse(airborne.may_command(3))


class LateTakeoff(Base):
    """A UAV that takes off after a command started is not pulled into it."""

    def setUp(self):
        super().setUp()
        self.saved_helpers = (
            home.advance_bot_with_uav_pacing, home.pursuit_target_with_avoidance,
            home.LocationGlobalRelative,
        )
        home.advance_bot_with_uav_pacing = lambda i, b, goal, label: None
        home.pursuit_target_with_avoidance = lambda i, b: (10.0, 20.0)
        home.LocationGlobalRelative = lambda lat, lon, alt: (lat, lon, alt)
        state.different_height[:4] = [100, 110, 120, 130]
        self.fleet([FakeVehicle(), FakeVehicle(), FakeVehicle(), grounded()])

    def tearDown(self):
        (
            home.advance_bot_with_uav_pacing, home.pursuit_target_with_avoidance,
            home.LocationGlobalRelative,
        ) = self.saved_helpers
        super().tearDown()

    def drive_all(self):
        for i in range(len(state.vehicles)):
            home._drive_home_leg(i, SimpleNamespace(x=0.0, y=0.0), (1.0, 2.0))

    def test_grounded_uav_is_never_sent_the_command(self):
        airborne.note_command_start()
        self.drive_all()
        self.assertEqual(state.vehicles[3].commanded, [])
        self.assertEqual(len(state.vehicles[0].commanded), 1)

    def test_uav_taking_off_later_waits_for_its_own_command(self):
        airborne.note_command_start()
        self.drive_all()
        # UAV 4 takes off and is switched to GUIDED for its first guided point.
        state.vehicles[3] = FakeVehicle()
        self.drive_all()
        self.assertEqual(state.vehicles[3].commanded, [])
        # A new command now includes it.
        airborne.note_command_start()
        self.drive_all()
        self.assertEqual(len(state.vehicles[3].commanded), 1)

    def test_uav_disarmed_mid_command_is_no_longer_sent_targets(self):
        airborne.note_command_start()
        state.vehicles[1].armed = False
        self.drive_all()
        self.assertEqual(state.vehicles[1].commanded, [])

    def test_airborne_uavs_get_the_same_point_as_before(self):
        airborne.note_command_start()
        self.drive_all()
        lat, lon = locatePosition.cartToGeo(ORIGIN, config.END_DISTANCE, (20.0, 40.0))
        self.assertEqual(
            [v.commanded for v in state.vehicles[:3]],
            [[(lat, lon, 100)], [(lat, lon, 110)], [(lat, lon, 120)]],
        )


class IdleBotSync(Base):
    def setUp(self):
        super().setUp()
        self.fleet([FakeVehicle(lat=26.02, lon=70.03), FakeVehicle(lat=26.04, lon=70.05)])
        state.s = SimpleNamespace(
            swarm=[SimpleNamespace(x=0.0, y=0.0), SimpleNamespace(x=0.0, y=0.0)]
        )
        state.robots = [(0.0, 0.0), (0.0, 0.0)]

    def gps_xy(self, i):
        loc = state.vehicles[i].location.global_relative_frame
        x, y = locatePosition.geoToCart(ORIGIN, config.END_DISTANCE, [loc.lat, loc.lon])
        return (x / 2, y / 2)

    def test_idle_bot_moves_to_its_uav_and_busy_bot_is_left_alone(self):
        with state.active_goal_tasks_lock:
            saved = dict(state.active_goal_tasks)
            state.active_goal_tasks.clear()
            state.active_goal_tasks[1] = {"type": "goal"}
        try:
            telemetry.sync_idle_bots_with_telemetry()
        finally:
            with state.active_goal_tasks_lock:
                state.active_goal_tasks.clear()
                state.active_goal_tasks.update(saved)
        bot0 = state.s.swarm[0]
        self.assertAlmostEqual(bot0.x, self.gps_xy(0)[0])
        self.assertAlmostEqual(bot0.y, self.gps_xy(0)[1])
        self.assertEqual((state.s.swarm[1].x, state.s.swarm[1].y), (0.0, 0.0))

    def test_at_most_every_resync_interval(self):
        state.last_gps_resync[0] = time.time()
        state.last_gps_resync[1] = time.time()
        telemetry.sync_idle_bots_with_telemetry()
        self.assertEqual((state.s.swarm[0].x, state.s.swarm[0].y), (0.0, 0.0))


class LoiterRadiusStatus(Base):
    def test_signed_fc_radius_per_uav_and_none_when_unread(self):
        self.fleet([FakeVehicle(loiter_rad=300.0), FakeVehicle(loiter_rad=-450.0),
                    FakeVehicle()], ids=[4, 6, 7])
        self.assertEqual(
            sockets._loiter_radii(), {"4": 300.0, "6": -450.0, "7": None}
        )

    def test_standby_reports_nothing(self):
        self.fleet([FakeVehicle(loiter_rad=300.0)])
        state.master_flag = False
        self.assertEqual(sockets._loiter_radii(), {})


if __name__ == "__main__":
    unittest.main(verbosity=2)
