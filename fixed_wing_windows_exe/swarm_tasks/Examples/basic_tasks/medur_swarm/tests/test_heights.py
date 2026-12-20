"""Heights are kept per UAV id with no defaults; a UAV with none holds its own
current height; "different" uses base + step * position in the sorted
selection; the operator's heights survive a restart.

Run:  python3 test_heights.py
"""

import contextlib
import io
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
os.environ.setdefault("SWARM_CMD_PORT", "12798")
os.environ.setdefault("SWARM_CTL_PORT", "12792")
os.environ.setdefault("SWARM_STATE_DIR", tempfile.mkdtemp())
sys.path.insert(0, HERE)
import stubs  # noqa: E402

stubs.install()

from medur_swarm import heights, state  # noqa: E402
from medur_swarm.tasks import altitude  # noqa: E402


class FakeVehicle:
    def __init__(self, alt=150.0, armed=True):
        self.armed = armed
        self.location = SimpleNamespace(
            global_relative_frame=SimpleNamespace(alt=alt)
        )


def quiet(function, *args):
    with contextlib.redirect_stdout(io.StringIO()) as out:
        result = function(*args)
    return result, out.getvalue()


class Base(unittest.TestCase):
    def setUp(self):
        self.saved = (
            state.pos_array, state.vehicles, state.master_flag,
            state.same_alt_flag, state.same_height,
            state.uav_heights, state.held_heights, heights._path,
        )
        state.pos_array = [1, 3]
        state.vehicles = [FakeVehicle(120.0), FakeVehicle(220.0)]
        state.master_flag = False  # nothing is sent to a UAV
        state.same_alt_flag = False
        state.same_height = None
        state.uav_heights = {}
        state.held_heights = {}
        heights._path = None

    def tearDown(self):
        (
            state.pos_array, state.vehicles, state.master_flag,
            state.same_alt_flag, state.same_height,
            state.uav_heights, state.held_heights, heights._path,
        ) = self.saved


class Ladder(Base):
    def test_one_selected_uav_gets_the_base_whatever_the_step(self):
        self.assertEqual(heights.ladder(300, 100, [3], [1, 3]), {3: 300.0})

    def test_position_in_the_selection_sorted_by_id(self):
        self.assertEqual(
            heights.ladder(300, 100, ["03", "01"], [1, 3]), {1: 300.0, 3: 400.0}
        )

    def test_nothing_selected_means_every_connected_uav(self):
        self.assertEqual(heights.ladder(300, 100, [], [3, 1]), {1: 300.0, 3: 400.0})

    def test_unconnected_uav_in_the_selection_counts(self):
        self.assertEqual(
            heights.ladder(300, 10, [1, 2, 3], [1, 3]),
            {1: 300.0, 2: 310.0, 3: 320.0},
        )


class NoDefaults(Base):
    def test_fresh_start_has_no_height_for_anyone(self):
        self.assertIsNone(heights.commanded(0))
        self.assertIsNone(heights.commanded(1))
        self.assertIsNone(heights.snapshot()["same_height"])
        self.assertEqual(heights.snapshot()["heights"], {})

    def test_no_height_holds_the_uavs_current_height(self):
        alt, printed = quiet(heights.height_for, 1)
        self.assertEqual(alt, 220.0)
        self.assertIn("UAV 3: no height set -- holding its current height 220 m", printed)

    def test_held_height_does_not_follow_the_aircraft(self):
        quiet(heights.height_for, 1)
        state.vehicles[1].location.global_relative_frame.alt = 260.0
        self.assertEqual(heights.height_for(1), 220.0)

    def test_held_height_is_dropped_after_landing(self):
        quiet(heights.height_for, 1)
        state.vehicles[1].armed = False
        state.vehicles[1].location.global_relative_frame.alt = 0.0
        self.assertIsNone(heights.height_for(1))
        self.assertEqual(state.held_heights, {})
        # next flight: its new height is held, not the old one
        state.vehicles[1].armed = True
        state.vehicles[1].location.global_relative_frame.alt = 180.0
        self.assertEqual(quiet(heights.height_for, 1)[0], 180.0)

    def test_no_telemetry_means_nothing_to_send(self):
        state.vehicles[1].location.global_relative_frame.alt = None
        self.assertIsNone(heights.height_for(1))
        self.assertEqual(state.held_heights, {})

    def test_operator_height_replaces_a_held_one(self):
        quiet(heights.height_for, 1)
        heights.set_heights({3: 400})
        self.assertEqual(heights.height_for(1), 400.0)
        self.assertEqual(state.held_heights, {})


class KeptById(Base):
    def test_reordering_never_moves_a_height(self):
        heights.set_heights({1: 300, 3: 400})
        state.pos_array = [3, 1]
        self.assertEqual([heights.commanded(0), heights.commanded(1)], [400.0, 300.0])

    def test_removing_a_uav_ahead_keeps_each_height(self):
        state.pos_array = [1, 2, 3]
        state.vehicles = [FakeVehicle(), FakeVehicle(), FakeVehicle()]
        heights.set_heights({1: 300, 2: 310, 3: 320})
        state.pos_array = [1, 3]
        self.assertEqual(heights.commanded(1), 320.0)

    def test_same_altitude_applies_to_every_uav(self):
        heights.set_heights({1: 300, 3: 400})
        heights.set_same(250)
        self.assertEqual([heights.commanded(0), heights.commanded(1)], [250.0, 250.0])

    def test_leaving_same_altitude_keeps_the_others_at_the_shared_height(self):
        heights.set_heights({1: 300, 3: 400})
        heights.set_same(250)
        heights.set_heights({1: 350})
        self.assertEqual([heights.commanded(0), heights.commanded(1)], [350.0, 250.0])


class DifferentCommand(Base):
    def test_only_the_selected_uav_changes(self):
        heights.set_heights({1: 300, 3: 400})
        _, printed = quiet(altitude.apply_different_heights, 'different,350,10,["01"]')
        self.assertEqual(state.uav_heights, {1: 350.0, 3: 400.0})
        self.assertIn("[different] heights: UAV 1 -> 350 m", printed)

    def test_printed_by_uav_id(self):
        _, printed = quiet(altitude.apply_different_heights, "different,300,100,[]")
        self.assertIn("UAV 1 -> 300 m, UAV 3 -> 400 m", printed)

    def test_unconnected_uav_keeps_its_height_for_later(self):
        _, printed = quiet(altitude.apply_different_heights, 'different,300,100,["01","02","03"]')
        self.assertEqual(state.uav_heights, {1: 300.0, 2: 400.0, 3: 500.0})
        self.assertIn("UAV 2 not connected", printed)

    def test_altitude_command_goes_to_each_connected_uavs_own_index(self):
        sent = []
        saved = altitude.request_altitude_change
        altitude.request_altitude_change = sent.extend
        try:
            state.master_flag = True
            quiet(altitude.apply_different_heights, 'different,300,100,["03","01","02"]')
        finally:
            altitude.request_altitude_change = saved
        self.assertEqual(sent, [(0, 300.0), (1, 500.0)])  # UAV 1, UAV 3


class SavedAcrossRestart(Base):
    def test_restored_at_start(self):
        path = os.path.join(tempfile.mkdtemp(), "node1_heights.json")
        heights.configure(path)
        heights.set_heights({1: 300, 3: 400})
        state.uav_heights = {}  # restart
        _, printed = quiet(heights.configure, path)
        self.assertEqual(state.uav_heights, {1: 300.0, 3: 400.0})
        self.assertIn("UAV 1 -> 300 m, UAV 3 -> 400 m", printed)

    def test_same_altitude_restored(self):
        path = os.path.join(tempfile.mkdtemp(), "node1_heights.json")
        heights.configure(path)
        heights.set_same(250)
        state.same_alt_flag, state.same_height = False, None  # restart
        quiet(heights.configure, path)
        self.assertEqual(heights.commanded(1), 250.0)

    def test_no_file_means_no_heights(self):
        heights.configure(os.path.join(tempfile.mkdtemp(), "missing.json"))
        self.assertEqual(state.uav_heights, {})

    def test_held_heights_are_not_saved(self):
        path = os.path.join(tempfile.mkdtemp(), "node1_heights.json")
        heights.configure(path)
        quiet(heights.height_for, 1)
        heights.set_heights({1: 300})
        state.uav_heights, state.held_heights = {}, {}
        quiet(heights.configure, path)
        self.assertEqual(state.uav_heights, {1: 300.0})
        self.assertIsNone(heights.commanded(1))


if __name__ == "__main__":
    unittest.main()
