"""Lane missions: the SERVER decides which UAVs start from the east end and
sends the list as a ``;flip=[ids]`` suffix; this side mirrors exactly those
UAVs' path files (tasks/lane_entry.py). The bot follows the lane line on
straight legs (guidance.lane_follow_target).

  * split_flip_suffix: no suffix -> (text, []); suffix -> (body, ids); bytes
    accepted; a bad list -> nothing flipped;
  * the east<->west mirror keeps every row's y, the row count and the curve
    flags; mirroring twice gives the original path back;
  * apply_lane_flips mirrors the listed UAVs' files only, leaves the others
    byte-for-byte alone, and survives a missing file;
  * lane following: on the lane the target is L ahead on the lane, off the
    lane it is on the lane line, near the goal it is the goal; no previous
    point or LANE_FOLLOW off -> the goal itself (old behaviour).

Run:  python3 test_lane_entry.py
"""

import contextlib
import csv
import io
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import stubs  # noqa: E402

stubs.install()

from medur_swarm import config, utils  # noqa: E402
from medur_swarm.tasks import lane_entry  # noqa: E402
from medur_swarm.uav import guidance  # noqa: E402

# Two lanes of one strip, as the generators lay them out (sim units): south
# lane west->east, turnaround samples (curve) at the east end, north lane
# east->west, overshoot point past the west end.
PATH = [
    [4060.0, 2540.0, "False"],
    [5030.0, 2540.0, "False"],
    [5150.0, 2500.0, "True"],
    [5280.0, 2590.0, "True"],
    [5150.0, 2650.0, "True"],
    [5030.0, 2640.0, "False"],
    [4060.0, 2640.0, "False"],
    [3940.0, 2595.0, "False"],
]


class FlipSuffixTest(unittest.TestCase):
    def test_no_suffix(self):
        self.assertEqual(utils.split_flip_suffix("search,1,2,3"), ("search,1,2,3", []))

    def test_suffix(self):
        body, flips = utils.split_flip_suffix("split,13.3,80.1,[1, 2];flip=[2, 1]")
        self.assertEqual(body, "split,13.3,80.1,[1, 2]")
        self.assertEqual(flips, [2, 1])

    def test_bytes_and_empty_list(self):
        self.assertEqual(
            utils.split_flip_suffix(b"split,1,[3];flip=[]"), ("split,1,[3]", [])
        )

    def test_bad_list_flips_nothing(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            body, flips = utils.split_flip_suffix("split,1;flip=[x")
        self.assertEqual((body, flips), ("split,1", []))
        self.assertIn("bad flip list", out.getvalue())


class MirrorTest(unittest.TestCase):
    def test_mirror_keeps_y_rows_and_flags(self):
        mirrored = lane_entry.mirror_rows(PATH)
        self.assertEqual(len(mirrored), len(PATH))
        for a, b in zip(PATH, mirrored):
            self.assertEqual(a[1], b[1])
            self.assertEqual(a[2], b[2])
        # First lane now starts at the east end, heading west
        self.assertAlmostEqual(mirrored[0][0], 5030.0)
        self.assertAlmostEqual(mirrored[1][0], 4060.0)

    def test_mirror_twice_is_identity(self):
        twice = lane_entry.mirror_rows(lane_entry.mirror_rows(PATH))
        for a, b in zip(PATH, twice):
            self.assertAlmostEqual(a[0], b[0])
            self.assertEqual(a[1:], b[1:])


class ApplyFlipsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        for uav_id in (1, 2):
            with open(self.csv(uav_id), "w", newline="") as f:
                csv.writer(f).writerows(PATH)
        self.saved = (
            lane_entry.uav_path_csv,
            lane_entry.uav_path_kml,
            lane_entry._write_kml,
        )
        lane_entry.uav_path_csv = self.csv
        lane_entry.uav_path_kml = lambda uav_id: os.path.join(self.tmp, "x.kml")
        lane_entry._write_kml = lambda path, rows: None

    def tearDown(self):
        (
            lane_entry.uav_path_csv,
            lane_entry.uav_path_kml,
            lane_entry._write_kml,
        ) = self.saved

    def csv(self, uav_id):
        return os.path.join(self.tmp, f"uav_{uav_id}.csv")

    def text(self, uav_id):
        with open(self.csv(uav_id)) as f:
            return f.read()

    def apply(self, ids, flips):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            lane_entry.apply_lane_flips(ids, flips, "split")
        return out.getvalue()

    def test_listed_uav_mirrored_other_untouched(self):
        before = self.text(2)
        out = self.apply([1, 2], [1])
        rows = lane_entry.read_rows(self.csv(1))
        self.assertAlmostEqual(rows[0][0], 5030.0)
        self.assertEqual([r[2] for r in rows], [r[2] for r in PATH])
        self.assertEqual(self.text(2), before)
        self.assertIn("UAV 1: split path starts at the east end", out)
        self.assertNotIn("UAV 2", out)

    def test_no_list_changes_nothing(self):
        before = (self.text(1), self.text(2))
        self.apply([1, 2], [])
        self.apply([1, 2], None)
        self.assertEqual((self.text(1), self.text(2)), before)

    def test_flip_for_uav_not_in_mission_ignored(self):
        before = (self.text(1), self.text(2))
        self.apply([1, 2], [9])
        self.assertEqual((self.text(1), self.text(2)), before)

    def test_missing_file_reported(self):
        out = self.apply([5], [5])
        self.assertIn("UAV 5: path NOT flipped", out)


class LaneFollowTest(unittest.TestCase):
    def setUp(self):
        self.saved = (
            config.LANE_FOLLOW,
            config.LANE_FOLLOW_LOOKAHEAD_SCALE,
            config.LANE_FOLLOW_MIN_LOOKAHEAD_SIM,
        )
        config.LANE_FOLLOW = True
        config.LANE_FOLLOW_LOOKAHEAD_SCALE = 2.0
        config.LANE_FOLLOW_MIN_LOOKAHEAD_SIM = 50.0
        self.prev, self.goal = (0.0, 0.0), (1000.0, 0.0)

    def tearDown(self):
        (
            config.LANE_FOLLOW,
            config.LANE_FOLLOW_LOOKAHEAD_SCALE,
            config.LANE_FOLLOW_MIN_LOOKAHEAD_SIM,
        ) = self.saved

    def bot(self, x, y, radius=75.0):
        return SimpleNamespace(x=x, y=y, theta=0.0, turn_radius_sim=radius)

    def test_on_lane_target_ahead_on_lane(self):
        t = guidance.lane_follow_target(self.bot(200, 0), self.prev, self.goal)
        self.assertAlmostEqual(t[0], 350.0)  # 200 + 2 x 75
        self.assertAlmostEqual(t[1], 0.0)

    def test_off_lane_target_on_lane_line(self):
        t = guidance.lane_follow_target(self.bot(200, 100), self.prev, self.goal)
        self.assertAlmostEqual(t[1], 0.0)
        self.assertAlmostEqual(t[0], 350.0)

    def test_behind_lane_start(self):
        t = guidance.lane_follow_target(self.bot(-80, 60), self.prev, self.goal)
        self.assertAlmostEqual(t[0], 150.0)  # never behind the leg start
        self.assertAlmostEqual(t[1], 0.0)

    def test_near_goal_is_goal(self):
        t = guidance.lane_follow_target(self.bot(900, 20), self.prev, self.goal)
        self.assertEqual(t, self.goal)

    def test_unknown_radius_uses_minimum(self):
        t = guidance.lane_follow_target(
            self.bot(200, 0, radius=None), self.prev, self.goal
        )
        self.assertAlmostEqual(t[0], 250.0)

    def test_no_prev_or_flag_off_is_goal(self):
        self.assertEqual(
            guidance.lane_follow_target(self.bot(200, 100), None, self.goal),
            self.goal,
        )
        config.LANE_FOLLOW = False
        self.assertEqual(
            guidance.lane_follow_target(self.bot(200, 100), self.prev, self.goal),
            self.goal,
        )

    def test_previous_point(self):
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "p.csv")
        with open(path, "w", newline="") as f:
            csv.writer(f).writerows(PATH)
        self.assertIsNone(guidance.previous_point(path, 0))
        self.assertEqual(guidance.previous_point(path, 1), (4060.0, 2540.0))
        self.assertEqual(guidance.previous_point(path, 6), (5030.0, 2640.0))
        self.assertIsNone(guidance.previous_point(os.path.join(tmp, "none.csv"), 3))


if __name__ == "__main__":
    unittest.main()
