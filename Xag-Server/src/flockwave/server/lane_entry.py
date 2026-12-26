"""Which UAVs start their lane path from the east end (server decides).

Search, split and specific split lay every UAV's strip out the same way: the
path starts at the WEST end of the south lane, heading east. A UAV coming
from the east then reaches point 0 heading the wrong way and loops.

The server decides ONCE, per UAV, whether to fly that UAV's path mirrored
east<->west (the same lanes, starting from the east end), from the UAV's live
position and heading. The same decision is used for

  * the preview path sent to the GCS (the generator's path is mirrored here),
  * the command sent to the swarm computer, as a ``;flip=[ids]`` suffix: the
    swarm mirrors exactly those UAVs' path files and decides nothing itself.

so the path shown in the GCS is the path that is flown. The mirror rule is
the same on both sides (medur_swarm/tasks/lane_entry.py): x -> 2*xc - x about
the middle of the first lane (rows 0 and 1).
"""

import csv
import json
import math
from typing import Callable, Iterable, Optional

from .latlon2xy import cartToGeo, geoToCart

__all__ = (
    "NEARER_END",
    "decide_flips",
    "flip_suffix",
    "apply_flips",
    "mirror_rows",
)

#: Master switch. False: no UAV is flipped (and the swarm then flips none).
NEARER_END = True

#: Turn radius used in the cost, sim units (half-scale: 75 = 150 m, a
#: 300 m WP_LOITER_RAD x 0.5 as the swarm bots turn).
TURN_RADIUS_SIM = 75.0

#: Flip only when it saves at least this much entry flying (metres): a
#: near-tie gains nothing and the path then stays as planned.
MIN_SAVING_M = 100.0

END_DISTANCE = 500000


def _wrap(angle: float) -> float:
    return math.atan2(math.sin(angle), math.cos(angle))


def mirror_rows(rows):
    """The same path mirrored east<->west about the middle of its first lane
    (rows 0 and 1). Each row keeps its order and any extra columns."""
    rows = [list(r) for r in rows]
    if len(rows) < 2:
        return rows
    xc = (float(rows[0][0]) + float(rows[1][0])) / 2.0
    return [[2.0 * xc - float(r[0]), float(r[1])] + r[2:] for r in rows]


def entry_cost(pose, rows, radius: float = TURN_RADIUS_SIM) -> float:
    """Rough extra flying (sim units) to start this path from pose (x, y,
    theta or None): the distance to point 0 plus R x (turn onto the line to
    point 0 + turn from that line onto the first lane)."""
    x, y, theta = pose
    x0, y0 = float(rows[0][0]), float(rows[0][1])
    x1, y1 = float(rows[1][0]), float(rows[1][1])
    distance = math.hypot(x0 - x, y0 - y)
    lane = math.atan2(y1 - y0, x1 - x0)
    to_start = lane if distance < 1e-6 else math.atan2(y0 - y, x0 - x)
    turn = abs(_wrap(lane - to_start))
    if theta is not None:
        turn += abs(_wrap(to_start - theta))
    return distance + radius * turn


def uav_pose_sim(origin, lat: float, lon: float, heading_deg: Optional[float]):
    """A UAV's (x, y, theta) in the generators' sim frame (half-scale, +x
    east, +y north, theta math convention), or None without a position."""
    try:
        lat, lon = float(lat), float(lon)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(lat) and math.isfinite(lon)) or (lat == 0 and lon == 0):
        return None
    y, x = geoToCart(origin, END_DISTANCE, [lat, lon])  # this geoToCart: (y, x)
    theta = None
    try:
        if heading_deg is not None and math.isfinite(float(heading_deg)):
            theta = math.radians(90.0 - float(heading_deg))
    except (TypeError, ValueError):
        theta = None
    return (float(x) / 2.0, float(y) / 2.0, theta)


def _latlon_points(origin, rows):
    points = []
    for r in rows:
        lat, lon = cartToGeo(origin, END_DISTANCE, [float(r[0]) * 2, float(r[1]) * 2])
        points.append([float(lat), float(lon)])
    return points


def decide_flips(
    paths,
    ids: Iterable[int],
    poses: dict,
    origin,
    fence_check: Optional[Callable] = None,
    log: Callable = print,
) -> list:
    """UAV ids whose path should be flown mirrored (east end first).

    paths[k] is the generator's path (sim-unit rows) of ids[k]; poses maps a
    UAV id to (lat, lon, heading_deg). A UAV is flipped only if that saves at
    least MIN_SAVING_M of entry flying and, with fence_check(latlon_points,
    what) given, the mirrored path is inside the fence (None = inside).
    """
    if not NEARER_END or origin is None:
        return []
    flips = []
    for k, uav_id in enumerate(ids):
        if k >= len(paths) or len(paths[k]) < 2:
            continue
        pose_ll = poses.get(int(uav_id))
        pose = uav_pose_sim(origin, *pose_ll) if pose_ll else None
        if pose is None:
            log(f"[lane-entry] UAV {uav_id}: no position -- west end (as planned)")
            continue
        rows = paths[k]
        mirrored = mirror_rows(rows)
        saving_m = 2.0 * (entry_cost(pose, rows) - entry_cost(pose, mirrored))
        if saving_m < MIN_SAVING_M:
            log(f"[lane-entry] UAV {uav_id}: west end (as planned)")
            continue
        if fence_check is not None:
            refused = fence_check(_latlon_points(origin, mirrored), f"UAV {uav_id} path")
            if refused:
                log(f"[lane-entry] UAV {uav_id}: east end leaves the fence -- west end")
                continue
        flips.append(int(uav_id))
        log(f"[lane-entry] UAV {uav_id}: east end (saves ~{saving_m:.0f} m)")
    return flips


def flip_suffix(flips) -> str:
    """The suffix appended to a search/split/specificsplit command."""
    return ";flip=" + json.dumps(sorted(int(u) for u in flips))


def _mirror_csv(path: str) -> None:
    with open(path, newline="") as f:
        rows = [r for r in csv.reader(f) if len(r) >= 2]
    with open(path, "w", newline="") as f:
        writer = csv.writer(f)
        for r in mirror_rows(rows):
            writer.writerow(r)


def apply_flips(paths, ids, flips, csv_path_for: Optional[Callable] = None) -> None:
    """Mirror paths[k] in place for every ids[k] in flips (the GCS preview),
    and that UAV's path CSV the generator wrote (csv_path_for(uav_id))."""
    flips = {int(u) for u in flips}
    for k, uav_id in enumerate(ids):
        if int(uav_id) not in flips or k >= len(paths):
            continue
        paths[k] = [r[:2] for r in mirror_rows(paths[k])]
        if csv_path_for is not None:
            try:
                _mirror_csv(csv_path_for(uav_id))
            except OSError as e:
                print(f"[lane-entry] UAV {uav_id}: path file not mirrored ({e})")
