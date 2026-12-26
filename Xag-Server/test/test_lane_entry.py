"""Server side of the lane entry: which UAVs start from the east end, the
``;flip=`` suffix sent to the swarm, and the preview/CSV mirror."""

import csv
import math

import pytest

from flockwave.server import lane_entry
from flockwave.server.latlon2xy import cartToGeo

ORIGIN = (13.320867461573059, 80.13033391216732)

# Two lanes of one strip (sim units), as the generators lay them out: south
# lane west->east, turnaround curve at the east end, north lane east->west.
PATH = [
    [4060.0, 2540.0],
    [5030.0, 2540.0],
    [5150.0, 2500.0],
    [5280.0, 2590.0],
    [5150.0, 2650.0],
    [5030.0, 2640.0],
    [4060.0, 2640.0],
    [3940.0, 2595.0],
]

EAST_HEADING = 90.0  # compass degrees
WEST_HEADING = 270.0


def pose(x, y, heading_deg):
    """(lat, lon, heading) of a UAV at sim point (x, y)."""
    lat, lon = cartToGeo(ORIGIN, lane_entry.END_DISTANCE, [x * 2, y * 2])
    return (float(lat), float(lon), heading_deg)


def decide(poses, paths=None, ids=(7,), fence_check=None):
    logs = []
    flips = lane_entry.decide_flips(
        paths if paths is not None else [PATH],
        list(ids),
        poses,
        ORIGIN,
        fence_check=fence_check,
        log=logs.append,
    )
    return flips, logs


def test_pose_round_trip():
    x, y, theta = lane_entry.uav_pose_sim(ORIGIN, *pose(5390.0, 2650.0, WEST_HEADING))
    assert x == pytest.approx(5390.0, abs=0.5)
    assert y == pytest.approx(2650.0, abs=0.5)
    assert math.cos(theta) == pytest.approx(-1.0)  # heading west


def test_uav_east_of_strip_flips():
    flips, logs = decide({7: pose(5390.0, 2650.0, WEST_HEADING)})
    assert flips == [7]
    assert "east end (saves" in logs[0]


def test_uav_west_of_strip_keeps():
    flips, logs = decide({7: pose(3700.0, 2540.0, EAST_HEADING)})
    assert flips == []
    assert "west end (as planned)" in logs[0]


def test_near_tie_keeps():
    # South of the middle of the strip, heading north: both ends cost about the
    # same, so the path stays as planned.
    flips, _ = decide({7: pose(4545.0, 1500.0, 0.0)})
    assert flips == []


def test_no_position_keeps():
    flips, logs = decide({})
    assert flips == []
    assert "no position" in logs[0]
    flips, _ = decide({7: (0.0, 0.0, 90.0)})
    assert flips == []


def test_fence_refusal_keeps():
    seen = []

    def refuse(points, what):
        seen.append((len(points), what))
        return "outside"

    flips, logs = decide({7: pose(5390.0, 2650.0, WEST_HEADING)}, fence_check=refuse)
    assert flips == []
    assert seen == [(len(PATH), "UAV 7 path")]
    assert "leaves the fence" in logs[0]


def test_fence_inside_flips():
    flips, _ = decide(
        {7: pose(5390.0, 2650.0, WEST_HEADING)}, fence_check=lambda p, w: None
    )
    assert flips == [7]


def test_switch_off_flips_nothing(monkeypatch):
    monkeypatch.setattr(lane_entry, "NEARER_END", False)
    flips, _ = decide({7: pose(5390.0, 2650.0, WEST_HEADING)})
    assert flips == []


def test_each_uav_decided_on_its_own():
    flips, _ = decide(
        {
            1: pose(5390.0, 2650.0, WEST_HEADING),
            2: pose(3700.0, 2540.0, EAST_HEADING),
        },
        paths=[PATH, PATH],
        ids=(1, 2),
    )
    assert flips == [1]


def test_flip_suffix():
    assert lane_entry.flip_suffix([3, 1]) == ";flip=[1, 3]"
    assert lane_entry.flip_suffix([]) == ";flip=[]"


def test_mirror_twice_is_identity():
    twice = lane_entry.mirror_rows(lane_entry.mirror_rows(PATH))
    for a, b in zip(PATH, twice):
        assert a == pytest.approx(b)


def test_apply_flips_mirrors_listed_only(tmp_path):
    def csv_path(uav_id):
        return str(tmp_path / f"uav_{uav_id}.csv")

    for uav_id in (1, 2):
        with open(csv_path(uav_id), "w", newline="") as f:
            csv.writer(f).writerows([r + ["False"] for r in PATH])
    before_2 = (tmp_path / "uav_2.csv").read_text()

    paths = [[list(r) for r in PATH], [list(r) for r in PATH]]
    lane_entry.apply_flips(paths, [1, 2], [1], csv_path)

    # Preview: UAV 1 starts at the east end of the same lane, UAV 2 unchanged
    assert paths[0][0] == pytest.approx([5030.0, 2540.0])
    assert paths[0][1] == pytest.approx([4060.0, 2540.0])
    assert paths[1] == PATH
    # CSV: UAV 1 mirrored the same way with its flag column kept, UAV 2 untouched
    with open(csv_path(1), newline="") as f:
        rows = list(csv.reader(f))
    assert [float(rows[0][0]), float(rows[0][1])] == pytest.approx([5030.0, 2540.0])
    assert all(r[2] == "False" for r in rows)
    assert (tmp_path / "uav_2.csv").read_text() == before_2
