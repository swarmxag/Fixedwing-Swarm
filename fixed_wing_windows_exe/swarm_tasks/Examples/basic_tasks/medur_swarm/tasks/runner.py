"""Background per-bot task driver.

Once a bot has an entry in state.active_goal_tasks (assigned by a Goal,
Search, or Split/Split-Search command -- see the sibling task modules --
this background thread keeps driving it every tick, independent of
whatever the foreground dispatch loop in main.py is doing for any other
bot. This is what lets a command targeted at a UAV subset run concurrently
with whatever the rest of the swarm is doing.
"""

import csv
import math
import os
import shutil
import threading
import time
import traceback

import locatePosition

from medur_swarm import boundary, config, heights, state
from medur_swarm.communication import lifecycle
from medur_swarm.uav import link_monitor, loiter, mode_gate
from medur_swarm.utils import generate_points, read_specific_line
from medur_swarm.uav.guidance import (
    _drive_vehicle_towards,
    _uav_loiter_radius_m,
    advance_bot_on_loiter_circle,
    advance_bot_with_uav_pacing,
    pursuit_target_with_avoidance,
    signed_uav_lead,
    bot_at_waypoint,
    lane_follow_target,
    previous_point,
    real_uav_avoidance_vector,
    uav_reached_waypoint,
)


def _reset_mission_state():
    """Clear the mission-scoped state shared/leaked across the
    interruptible mission loops (Goal, Guided Circle, Navigate, Search,
    Split/Specific Split) so a freshly dispatched command -- whether it
    arrived normally or preempted a running mission -- never inherits
    residue from whatever ran before it. Called once per dispatched
    command, right before the command is matched against the if-chain
    below. Connection/topology state (vehicles, pos_array, origin, s)
    is intentionally left alone -- a new mission keeps flying the same
    connected swarm, it does not drop it.
    """
    state.landing_flag = False
    state.removed_uav_grid = []
    state.removed_grid_path_length = []
    state.removed_grid_path_end = []
    state.removed_area_claimed = []
    state.deferred_removed_segments = []
    state.removed_grid_path_array = [0] * len(state.pos_array)
    state.removed_grid_path_array_start_val = [0] * len(state.pos_array)
    state.checkall_removed_grid_path_array_start_val = [0] * len(state.pos_array)
    state.removed_grid_filename = [0] * len(state.pos_array)
    state.removed_grid_path_array_flag = False
    state.removed_grid_path_array_index = 0
    state.uncovered_area_points = []
    state.uncovered_area_filename = []
    state.uncovered_area_end = []
    state.group_goal_flag = False
    state.guided_circle_flag = False
    state.guided_circle_formation_flag = False
    # No foreground search/split/specificsplit loop is running at dispatch time
    # (we only get here between missions), so clear the set that tells
    # apply_different_heights which bots such a loop is currently flying.
    state.foreground_mission_indexes = set()
    # Stale look-ahead markers from the previous mission -- the new mission's
    # first drive tick repopulates this per bot.
    state.uav_lookahead_points.clear()


def clear_all_active_tasks():
    """'stop' dispatch-loop command: drop every in-flight background
    task. The caller (main.py) must abort the rest of that dispatch
    iteration immediately afterward, matching the original's unconditional
    `continue` right after this."""
    lifecycle.note_cancel_all()
    with state.active_goal_tasks_lock:
        state.active_goal_tasks.clear()
    mission_leftover_areas.clear()  # nobody left to take them over
    # Drop the stored "Automate Goals" layout too, so a later on-board
    # radius change doesn't silently resurrect a stopped loiter formation.
    state.autogoal_params = None
    state.autogoal_layouts = []
    state.goal_min_distance.clear()
    state.bot_step_last_time.clear()
    print("[goal-task] cleared by stop")


def _largest_loiter_radius_m(indexes):
    """Largest own WP_LOITER_RAD of these UAVs, or None if any one of them is
    not known (see uav/loiter.py: no default)."""
    radii = [_uav_loiter_radius_m(i) for i in indexes]
    if not radii or any(r is None for r in radii):
        return None
    return max(radii)


def assign_goal_tasks(
    selected_indexes, goal_xy, guided_circle_radius=None, guided_circle_direction=None
):
    """guided_circle_radius only says whether to circle at the end (> 0) or
    fly through (0, Guided Plan WAYPOINT). The circle itself is the UAV's OWN
    WP_LOITER_RAD and direction (_start_guided_circle_task), never this
    number."""
    # Refuse (FenceViolation) before touching any task if a goal is outside the fence.
    boundary.check_points(goal_xy, "goal")
    # Each UAV orbits the FINAL point at its own live WP_LOITER_RAD; earlier
    # points are flown through, so only the last one gets the circle check.
    if goal_xy and selected_indexes:
        radius = _largest_loiter_radius_m(selected_indexes)
        if radius is None and state.master_flag:
            # Refuse only for a UAV this computer has an aircraft link for: an
            # index with no aircraft has nothing to command or to check.
            unknown = [
                state.pos_array[i] if i < len(state.pos_array) else i
                for i in selected_indexes
                if i < len(state.vehicles) and _uav_loiter_radius_m(i) is None
            ]
            if unknown:
                raise boundary.FenceViolation(
                    f"final goal: WP_LOITER_RAD of UAV {unknown} not known from "
                    "the aircraft -- its loiter circle cannot be checked against "
                    "the fence, nothing assigned"
                )
            radius = _largest_loiter_radius_m(
                [i for i in selected_indexes if i < len(state.vehicles)]
            )
        if radius is not None:
            boundary.check_loiter([(goal_xy[-1], radius)], "final goal")
    with state.active_goal_tasks_lock:
        for slot, bot_index in enumerate(selected_indexes):
            # Fresh task -- start the closest-approach latch and the
            # groundspeed-pacing clock over for this bot.
            state.goal_min_distance.pop(bot_index, None)
            state.bot_step_last_time.pop(bot_index, None)
            lifecycle.claim(bot_index)
            state.active_goal_tasks[bot_index] = {
                "type": "goal",
                "goals": list(goal_xy),
                "goal_index": 0,
                "guided_circle_radius": guided_circle_radius,
                "guided_circle_direction": guided_circle_direction,
                # Used by _start_guided_circle_task to stagger this bot's
                # starting ring slot instead of every bot in the group
                # converging on circle_points[0] at once.
                "circle_slot": slot,
                "circle_slot_count": len(selected_indexes),
            }
    print(
        "[goal-task] assigned",
        selected_indexes,
        goal_xy,
        "circle_radius",
        guided_circle_radius,
        "circle_direction",
        guided_circle_direction,
    )


def assign_autogoal_tasks(
    selected_indexes,
    per_uav_goal_xy,
    guided_circle_radius,
    guided_circle_direction,
    per_uav_radius=None,
    per_uav_direction=None,
):
    """'Automate Goals' variant of assign_goal_tasks.

    Unlike a normal goal command -- where every selected bot shares one
    ordered waypoint list -- here each bot gets its OWN single-point goal
    (its dedicated loiter center, laid out by
    goal_point_generator.generate_loiter_goal_points). On arrival the
    existing _start_guided_circle_task turns that into a loiter circle of
    `guided_circle_radius` around that same center, so every bot ends up
    on its own non-overlapping circle.

    Every center must be inside the fence, or nothing is assigned.

    circle_slot/circle_slot_count are pinned to 0/1: each bot owns its
    circle alone, so there is no group of bots to stagger it against.

    Re-calling this (e.g. after a mid-flight radius change regenerates the
    layout) simply overwrites each bot's task, same "new command
    terminates the old one" behavior assign_goal_tasks already has.

    per_uav_radius / per_uav_direction (slot order): each UAV's own loiter
    radius and direction, read from the aircraft once when the command was
    given. They are frozen into the task ("autogoal_radius") and used for the
    handoff to the circle; None keeps the single-radius behaviour.
    """
    boundary.check_points(per_uav_goal_xy[: len(selected_indexes)], "auto-goal")
    # The layout radius can be ahead of the live WP_LOITER_RAD during a radius
    # change, so check whichever circle is bigger.
    try:
        layout_radius = abs(float(guided_circle_radius))
    except (TypeError, ValueError):
        layout_radius = 0.0

    def slot_radius(slot):
        if per_uav_radius and slot < len(per_uav_radius):
            return abs(float(per_uav_radius[slot]))
        return layout_radius

    boundary.check_loiter(
        [
            (
                per_uav_goal_xy[slot],
                max(slot_radius(slot), _uav_loiter_radius_m(bot_index) or 0.0),
            )
            for slot, bot_index in enumerate(selected_indexes)
            if slot < len(per_uav_goal_xy)
        ],
        "auto-goal",
    )
    with state.active_goal_tasks_lock:
        for slot, bot_index in enumerate(selected_indexes):
            if slot < len(per_uav_goal_xy):
                goal_xy = tuple(per_uav_goal_xy[slot])
            elif per_uav_goal_xy:
                goal_xy = tuple(per_uav_goal_xy[-1])
            else:
                continue
            # Same fresh-task reset as assign_goal_tasks -- matters here too,
            # since a mid-flight radius change re-runs this for every UAV.
            state.goal_min_distance.pop(bot_index, None)
            state.bot_step_last_time.pop(bot_index, None)
            lifecycle.claim(bot_index)
            task = {
                "type": "goal",
                "goals": [goal_xy],
                "goal_index": 0,
                "guided_circle_radius": guided_circle_radius,
                "guided_circle_direction": guided_circle_direction,
                "circle_slot": 0,
                "circle_slot_count": 1,
                # Part of the "Automate Goals" layout: a radius change only
                # re-spaces UAVs still carrying this (goal.regenerate_autogoal)
                # and never pulls another UAV in.
                "autogoal": True,
            }
            if per_uav_radius and slot < len(per_uav_radius):
                task["guided_circle_radius"] = abs(float(per_uav_radius[slot]))
                task["autogoal_radius"] = abs(float(per_uav_radius[slot]))
                if per_uav_direction and slot < len(per_uav_direction):
                    task["guided_circle_direction"] = per_uav_direction[slot]
            state.active_goal_tasks[bot_index] = task
    print(
        "[autogoal-task] assigned",
        selected_indexes,
        per_uav_goal_xy,
        "circle_radius",
        per_uav_radius if per_uav_radius else guided_circle_radius,
        "circle_direction",
        per_uav_direction if per_uav_direction else guided_circle_direction,
    )


def assign_mission_tasks(csv_paths_by_index, label):
    """Registers a waypoint-follow task (used by search and split) for each
    given bot index, keyed by its own per-drone CSV file. Runs in the same
    background thread/dict as goal tasks, so a search or split assigned to
    one UAV subset progresses independently of whatever goal/search/split
    the rest of the swarm is doing -- assigning any task type to a bot
    index simply overwrites whatever task (of any type) that index had
    before, matching the "new command terminates the old one, never
    resumes it" behavior goal already has."""
    global _mission_counter
    _mission_counter += 1
    with state.active_goal_tasks_lock:
        for bot_index, csv_path in csv_paths_by_index.items():
            try:
                with open(csv_path, "rt") as f:
                    num_lines = sum(1 for _ in csv.reader(f))
            except Exception as e:
                print(f"[{label}-task] failed to read {csv_path}: {e}")
                continue
            lifecycle.claim(bot_index)
            state.active_goal_tasks[bot_index] = {
                "type": "mission",
                "label": label,
                "csv_path": csv_path,
                "line_index": 0,
                "num_lines": num_lines,
                # Drones of one command share leftover lanes only with each
                # other (see _keep_lost_mission_lane / _mission_takeover).
                "mission_id": _mission_counter,
            }
    print(f"[{label}-task] assigned", csv_paths_by_index)


_mission_counter = 0
# Unfinished lanes of background mission-task drones that were removed (lost),
# each {"mission_id", "csv_path", "start", "end", "claimed"}. Taken over by a
# drone of the same command that finishes (see _mission_takeover).
mission_leftover_areas = []


def _keep_lost_mission_lane(task):
    """A background search/split drone is being removed: keep the rest of
    its lane (or of the area it had taken over) for its mission's other
    drones. A copy of the file is kept, because a later command rewrites it."""
    if not task or task.get("type") != "mission":
        return
    line_index = int(task.get("line_index", 0))
    end = int(task.get("num_lines", 0))
    if line_index >= end or task.get("mission_id") is None:
        return
    area = {
        "mission_id": task["mission_id"],
        "csv_path": _keep_lane_copy(task["csv_path"]),
        "start": line_index - 1 if line_index > 1 else line_index,
        "end": end,
        "claimed": False,
    }
    mission_leftover_areas.append(area)
    print(
        f"[takeover] kept the unfinished lane of the removed drone: "
        f"{os.path.basename(str(task['csv_path']))} rows {area['start']}..{end}"
    )


def _mission_time_to(k, task, point):
    """How far mission drone k flies before it can be at `point`: the rest of
    its task's points, then on to `point` (same airspeed -> distance ~ time)."""
    bot = state.s.swarm[k]
    line_index = int(task.get("line_index", 0))
    end = int(task.get("num_lines", 0))
    rest = _lane_points(task["csv_path"])[line_index:end] if line_index < end else []
    length, (ex, ey) = _path_left(bot.x, bot.y, rest)
    return length + math.hypot(point[0] - ex, point[1] - ey)


def _mission_takeover(i, b, task):
    """Mission drone i has finished its task's last point. Give it the
    unclaimed leftover lane of its own command that it reaches soonest -- if
    no other drone of that command still flying would get there first.
    Returns "taken" (task now flies the area), "wait" (an area is pending but
    another drone is nearer; keep the task alive, so it can still take one
    later) or "done" (nothing left for it)."""
    mission_id = task.get("mission_id")
    pending = [
        a
        for a in mission_leftover_areas
        if not a["claimed"] and a["mission_id"] == mission_id
    ]
    if not pending:
        return "done"
    others = [
        (k, t)
        for k, t in state.active_goal_tasks.items()
        if k != i
        and t.get("type") == "mission"
        and t.get("mission_id") == mission_id
        and k < len(state.s.swarm)
    ]
    best = None
    for area in pending:
        points = _lane_points(area["csv_path"])
        if area["start"] >= len(points):
            area["claimed"] = True  # nothing readable left in it
            continue
        point = points[area["start"]]
        mine = math.hypot(point[0] - b.x, point[1] - b.y)
        sooner = min(
            ((_mission_time_to(k, t, point), k) for k, t in others), default=None
        )
        if sooner is not None and sooner[0] < mine:
            key = (area["csv_path"], area["start"], sooner[1])
            if key not in _takeover_wait_logged:
                _takeover_wait_logged.add(key)
                print(
                    f"[takeover] {os.path.basename(area['csv_path'])} waits for UAV "
                    f"{state.pos_array[sooner[1]]} ({sooner[0] * 2:.0f} m to go) -- "
                    f"nearer than finished UAV {state.pos_array[i]} ({mine * 2:.0f} m)"
                )
            continue
        if best is None or mine < best[0]:
            best = (mine, area)
    if best is None:
        return "wait" if any(not a["claimed"] for a in pending) else "done"
    mine, area = best
    area["claimed"] = True
    task["csv_path"] = area["csv_path"]
    task["line_index"] = area["start"]
    task["num_lines"] = area["end"]
    print(
        f"[takeover] UAV {state.pos_array[i]} finished -> takes over "
        f"{os.path.basename(area['csv_path'])} rows {area['start']}..{area['end']} "
        f"(start point {mine * 2:.0f} m away)"
    )
    return "taken"


def remove_goal_task_index(removed_index):
    with state.active_goal_tasks_lock:
        lifecycle.note_task_removed(removed_index)
        _keep_lost_mission_lane(state.active_goal_tasks.get(removed_index))
        if removed_index in state.active_goal_tasks:
            del state.active_goal_tasks[removed_index]
        shifted_tasks = {}
        for bot_index, task in state.active_goal_tasks.items():
            new_index = bot_index - 1 if bot_index > removed_index else bot_index
            shifted_tasks[new_index] = task
        state.active_goal_tasks.clear()
        state.active_goal_tasks.update(shifted_tasks)
    print(
        "[goal-task] compacted after remove",
        removed_index,
        sorted(state.active_goal_tasks.keys()),
    )


def _preserve_removed_search_work(m, selected_indexes, all_csv_paths, grid_indexes):
    """Keep the unfinished work of the UAV being removed from index m, once,
    so it can be redistributed; called before its slots are dropped.

    Before redistribution its own file is left from its progress to the end
    of the file. During redistribution its own file is already done, but
    the segment it was given is not: the rest of that segment is deferred
    to the next round (see start_deferred_redistribution_round). A UAV that
    is not flying this mission (idle, or just added) leaves nothing."""
    if m not in selected_indexes:
        return
    if takeover_in_progress(m):
        # It was flying an area it had taken over: the rest of that area goes
        # straight back on the list, for the next UAV that finishes.
        segment = state.removed_grid_path_array[m]
        next_line = state.removed_grid_path_array_start_val[m]
        state.removed_uav_grid.append(state.removed_grid_filename[m])
        state.removed_grid_path_length.append(next_line)
        state.removed_grid_path_end.append(segment[1])
        print(
            "[takeover] kept the rest of a taken-over area",
            (state.removed_grid_filename[m], next_line, segment[1]),
        )
        return
    if state.removed_grid_path_array_flag:
        segment = (
            state.removed_grid_path_array[m]
            if m < len(state.removed_grid_path_array)
            else 0
        )
        finished = (
            m < len(state.checkall_removed_grid_path_array_start_val)
            and state.checkall_removed_grid_path_array_start_val[m] == 1
        )
        if segment and not finished:
            next_line = state.removed_grid_path_array_start_val[m]
            if next_line < segment[1]:
                state.deferred_removed_segments.append(
                    (state.removed_grid_filename[m], next_line, segment[1])
                )
                print(
                    "[mission-topology] kept unfinished segment",
                    state.deferred_removed_segments[-1],
                )
        return
    if 0 <= m < len(all_csv_paths) and all_csv_paths[m]:
        state.removed_uav_grid.append(all_csv_paths[m])
        state.removed_grid_path_length.append(
            grid_indexes[m] if m < len(grid_indexes) else 0
        )
        state.removed_grid_path_end.append(None)


def start_deferred_redistribution_round(selected_indexes):
    """Segments kept from UAVs removed during a redistribution round are
    redistributed once every remaining UAV has finished its current segment
    -- no UAV is re-targeted mid-segment. Resets the round so the existing
    allocation (search.py/split.py) runs again over just those segments."""
    if not state.deferred_removed_segments or not state.removed_grid_path_array_flag:
        return
    checkall = state.checkall_removed_grid_path_array_start_val
    if not all(x < len(checkall) and checkall[x] == 1 for x in selected_indexes):
        return
    if state.uncovered_area_points:
        return  # the current round still has areas waiting for a UAV
    segments = state.deferred_removed_segments
    state.deferred_removed_segments = []
    state.removed_uav_grid = [s[0] for s in segments]
    state.removed_grid_path_length = [s[1] for s in segments]
    state.removed_grid_path_end = [s[2] for s in segments]
    size = len(state.pos_array)
    state.removed_grid_path_array = [0] * size
    state.removed_grid_path_array_start_val = [0] * size
    state.removed_grid_filename = [0] * size
    state.checkall_removed_grid_path_array_start_val = [0] * size
    state.removed_grid_path_array_index = 0
    state.removed_grid_path_array_flag = False
    print("[mission-topology] redistributing kept segments", segments)


def removed_area_end(x, default_end):
    """Last line (exclusive) of removed area x; the end of the file unless
    the area is the rest of a segment (see state.removed_grid_path_end).

    For a whole-file area that is the line count of THAT area's own file, read
    from disk -- default_end (the calling UAV's own line count) is only the
    fallback. Lanes of different UAVs are not always the same length, so using
    the caller's count could cut a taken-over lane short or read past its end."""
    ends = state.removed_grid_path_end
    end = ends[x] if x < len(ends) else None
    if end is not None:
        return int(end)
    try:
        with open(state.removed_uav_grid[x], newline="") as f:
            return sum(1 for _ in csv.reader(f))
    except Exception:
        return int(default_end)


# --- Self-healing: first finisher takes over the nearest leftover area -------
#
# Leftover areas (state.removed_uav_grid & co.) come from UAVs that were lost
# or diverted to another task mid-lane. Each area is taken over WHOLE by ONE
# UAV: the first UAV to finish its own lane takes the area whose start point is
# nearest to it, the next finisher the next nearest, and so on. A UAV that
# finishes a taken-over area may take another. UAVs with nothing left hold
# where they finished. Bookkeeping per UAV i reuses the redistribution arrays:
#   removed_grid_filename[i]              file of the area it flies
#   removed_grid_path_array[i]            (start, end) rows of that area
#   removed_grid_path_array_start_val[i]  row it is flying to now


def takeover_in_progress(i):
    """True while UAV i is flying an area it has taken over."""
    seg = (
        state.removed_grid_path_array[i]
        if 0 <= i < len(state.removed_grid_path_array)
        else 0
    )
    return bool(seg) and state.removed_grid_path_array_start_val[i] < seg[1]


def taking_over(i, grid_indexes, line_counts):
    """UAV i has finished its own lane and flies (or has flown) a taken-over
    area: read its points from removed_grid_filename[i], not its own lane."""
    if grid_indexes[i] < int(line_counts[i]):
        return False
    seg = (
        state.removed_grid_path_array[i]
        if 0 <= i < len(state.removed_grid_path_array)
        else 0
    )
    return bool(seg)


def _leftover_area_rows(x, default_end):
    """(start, end) rows of leftover area x. The start is one row before the
    point the UAV was heading to, so the takeover flies that whole leg, the
    same convention as the old allocation."""
    next_line = int(state.removed_grid_path_length[x])
    start = next_line - 1 if next_line > 1 else max(next_line, 0)
    return start, removed_area_end(x, default_end), next_line


def unclaimed_leftover_areas(default_end):
    """Indexes of leftover areas no UAV has taken yet and with work left."""
    claimed = state.removed_area_claimed
    claimed.extend([False] * (len(state.removed_uav_grid) - len(claimed)))
    areas = []
    for x in range(len(state.removed_uav_grid)):
        if claimed[x]:
            continue
        start, end, next_line = _leftover_area_rows(x, default_end)
        if next_line < end:
            areas.append(x)
        else:
            claimed[x] = True  # nothing left in it; don't re-read it every tick
    return areas


_lane_rows_cache = {}
_takeover_wait_logged = set()


def _lane_points(path):
    """All (x, y) points of a lane file, cached until the file changes."""
    try:
        stamp = os.path.getmtime(path)
    except OSError:
        return []
    cached = _lane_rows_cache.get(path)
    if cached and cached[0] == stamp:
        return cached[1]
    points = []
    try:
        with open(path, newline="") as f:
            for row in csv.reader(f):
                points.append((float(row[0]), float(row[1])))
    except Exception as e:
        print("[takeover] could not read lane", path, e)
    _lane_rows_cache[path] = (stamp, points)
    return points


def _path_left(x, y, points):
    """Length of flying from (x, y) through every point in order; returns
    (length, last point)."""
    length = 0.0
    for px, py in points:
        length += math.hypot(px - x, py - y)
        x, y = px, py
    return length, (x, y)


def _time_to_area(k, area_start, grid_indexes, line_counts):
    """How far UAV k has to fly before it can be at area_start: the rest of
    its own lane (or of the area it is taking over), then from where that ends
    to area_start. All UAVs fly at the same airspeed, so distance ~ time."""
    bot = state.s.swarm[k]
    if grid_indexes[k] < int(line_counts[k]):
        rest = _lane_points(state.all_uav_csv_grid_array[k])[int(grid_indexes[k]) :]
    elif takeover_in_progress(k):
        seg = state.removed_grid_path_array[k]
        start = state.removed_grid_path_array_start_val[k]
        rest = _lane_points(state.removed_grid_filename[k])[start : seg[1]]
    else:
        rest = []
    length, (ex, ey) = _path_left(bot.x, bot.y, rest)
    return length + math.hypot(area_start[0] - ex, area_start[1] - ey)


def claim_nearest_leftover_area(
    i, bot, default_end, active_indexes=None, grid_indexes=None, line_counts=None
):
    """UAV i has just finished (its own lane, or a taken-over area). A leftover
    area goes to the UAV that can be at its start soonest -- counting what each
    UAV still searching has left to fly, not only the UAVs already free. UAV i
    takes the nearest area it is that UAV for; an area another UAV will reach
    sooner waits for that UAV, which takes it when it finishes. Returns True
    if UAV i got an area."""
    best = None
    for x in unclaimed_leftover_areas(default_end):
        start, end, _ = _leftover_area_rows(x, default_end)
        try:
            row = read_specific_line(state.removed_uav_grid[x], start)
            px, py = float(row[0][0]), float(row[0][1])
        except Exception as e:
            print("[takeover] could not read area start", state.removed_uav_grid[x], e)
            continue
        distance = math.hypot(px - bot.x, py - bot.y)
        if active_indexes is not None:
            others = [
                (_time_to_area(k, (px, py), grid_indexes, line_counts), k)
                for k in active_indexes
                if k != i and k < len(state.s.swarm)
            ]
            sooner = min(others) if others else None
            if sooner is not None and sooner[0] < distance:
                key = (str(state.removed_uav_grid[x]), start, sooner[1])
                if key not in _takeover_wait_logged:
                    _takeover_wait_logged.add(key)
                    uav_k = (
                        state.pos_array[sooner[1]]
                        if sooner[1] < len(state.pos_array)
                        else sooner[1]
                    )
                    uav_i = state.pos_array[i] if i < len(state.pos_array) else i
                    print(
                        f"[takeover] {os.path.basename(str(state.removed_uav_grid[x]))} "
                        f"rows {start}..{end} waits for UAV {uav_k} "
                        f"({sooner[0] * 2:.0f} m to go) -- nearer than free UAV {uav_i} "
                        f"({distance * 2:.0f} m)"
                    )
                continue
        if best is None or distance < best[0]:
            best = (distance, x, start, end)
    if best is None:
        return False
    distance, x, start, end = best
    state.removed_area_claimed[x] = True
    state.removed_grid_filename[i] = state.removed_uav_grid[x]
    state.removed_grid_path_array[i] = (start, end)
    state.removed_grid_path_array_start_val[i] = start
    state.checkall_removed_grid_path_array_start_val[i] = 0
    uav = state.pos_array[i] if i < len(state.pos_array) else i
    print(
        f"[takeover] UAV {uav} finished -> takes over the nearest leftover area "
        f"{os.path.basename(str(state.removed_uav_grid[x]))} rows {start}..{end} "
        f"(start point {distance * 2:.0f} m away)"
    )
    return True


def takeover_search_done(active_indexes, grid_indexes, line_counts, default_end):
    """Every UAV still searching has finished its own lane and any area it took
    over, and no leftover area is waiting for a UAV."""
    for x in active_indexes:
        if grid_indexes[x] < int(line_counts[x]) or takeover_in_progress(x):
            return False
    return not unclaimed_leftover_areas(default_end)


def _keep_lane_copy(path):
    """Copy a lane file aside and return the copy's path (or `path` itself if
    the copy fails). A diverted UAV's own file is overwritten as soon as it is
    given a new search, but its unfinished lane must stay readable until the
    other UAVs have flown it."""
    try:
        folder = os.path.join(os.path.dirname(path), "removed")
        os.makedirs(folder, exist_ok=True)
        stem = os.path.splitext(os.path.basename(path))[0]
        copy = os.path.join(
            folder, f"{stem}_diverted_{time.strftime('%Y%m%d_%H%M%S')}.csv"
        )
        shutil.copy2(path, copy)
        return copy
    except Exception as e:
        print("[mission-topology] could not copy diverted lane", path, e)
        return path


def keep_diverted_search_work(
    selected_indexes, diverted_indexes, preserved, all_csv_paths, grid_indexes
):
    """UAVs of a running search/split that have been given a goal (or another
    concurrent task) stop flying their lane. Treat that like a removal as far
    as the lane goes: keep the unfinished part, once, so the UAVs that finish
    their own lanes take it over (search.py/split.py allocation).

    diverted_indexes: the loop's set of UAVs it no longer drives; updated here.
    preserved: the loop's set of diverted UAVs whose lane is already kept.
    Both are remapped by synchronize_mission_topology (pass them as index_sets).
    Diverted UAVs are also marked finished in the redistribution round, so they
    never hold it up."""
    for i in selected_indexes:
        if i in state.active_goal_tasks:
            diverted_indexes.add(i)
    checkall = state.checkall_removed_grid_path_array_start_val
    for i in selected_indexes:
        if i not in diverted_indexes:
            continue
        if i < len(checkall):
            checkall[i] = 1
        if i in preserved:
            continue
        preserved.add(i)
        paths = list(all_csv_paths)
        if 0 <= i < len(paths) and paths[i]:
            paths[i] = _keep_lane_copy(paths[i])
        before = len(state.removed_uav_grid), len(state.deferred_removed_segments)
        _preserve_removed_search_work(i, selected_indexes, paths, grid_indexes)
        kept = (
            len(state.removed_uav_grid),
            len(state.deferred_removed_segments),
        ) != before
        print(
            f"[mission-topology] UAV {state.pos_array[i] if i < len(state.pos_array) else i} "
            f"diverted from the search -- its unfinished lane "
            f"{'will be searched by the UAVs that finish' if kept else 'had nothing left'}"
        )


def remap_allocation_to_active(active_indexes):
    """The redistribution allocation hands out segments to slots 0..n-1 in
    order, which is only the right bot when the UAVs still searching are
    exactly bots 0..n-1. With UAVs diverted (or a subset search) they are not,
    so move each slot's segment to the real bot index it belongs to.
    A no-op when active_indexes == [0..n-1], i.e. the normal case."""
    active = list(active_indexes)
    if active == list(range(len(active))):
        return
    for values in (
        state.removed_grid_path_array,
        state.removed_grid_path_array_start_val,
        state.removed_grid_filename,
    ):
        source = list(values)
        moved = [0] * max(len(source), len(state.pos_array))
        for slot, bot in enumerate(active):
            if slot < len(source) and bot < len(moved):
                moved[bot] = source[slot]
        values[:] = moved


def synchronize_mission_topology(
    selected_indexes,
    csv_file_paths,
    all_csv_paths,
    grid_indexes,
    line_counts,
    current_goals,
    planned_paths,
    index_sets=(),
):
    """Apply queued UAV removals to one foreground search/split mission.

    These lists are all indexed by the simulator's compacted bot index. A
    removed UAV must therefore remove the matching CSV *slot* before indexes
    are shifted; otherwise the UAV after it is given the removed UAV's path.
    The resize also makes adding an idle UAV safe while a selected subset is
    still executing.

    index_sets: the loop's own sets of bot indexes (e.g. diverted_indexes),
    remapped in place so they keep naming the same UAVs.
    """
    # In arrival order: each queued index is in the frame left by the removal
    # before it, so two removals of "index 6" are two different UAVs. (A
    # sorted set() collapsed them into one and misaligned every array.)
    removed_indexes = list(state.remove_bot_array) if state.remove_bot_flag else []
    for removed_index in removed_indexes:
        _preserve_removed_search_work(
            removed_index, selected_indexes, all_csv_paths, grid_indexes
        )
        # csv_file_paths is indexed by selected_indexes, not by bot index.
        if removed_index in selected_indexes:
            path_slot = selected_indexes.index(removed_index)
            if path_slot < len(csv_file_paths):
                csv_file_paths.pop(path_slot)
        for values in (
            all_csv_paths,
            grid_indexes,
            line_counts,
            current_goals,
            planned_paths,
            state.removed_grid_path_array,
            state.removed_grid_path_array_start_val,
            state.removed_grid_filename,
            state.checkall_removed_grid_path_array_start_val,
        ):
            if 0 <= removed_index < len(values):
                values.pop(removed_index)
        selected_indexes = [
            index - 1 if index > removed_index else index
            for index in selected_indexes
            if index != removed_index
        ]
        for index_set in index_sets:
            remapped = {
                index - 1 if index > removed_index else index
                for index in index_set
                if index != removed_index
            }
            index_set.clear()
            index_set.update(remapped)

    # Addition appends an IDLE bot. Keep every foreground bookkeeping array
    # aligned, but do not add that new bot to selected_indexes: it must not be
    # accidentally assigned a path from the already-running mission.
    target_size = len(state.pos_array)
    for values, fill in (
        (all_csv_paths, 0),
        (grid_indexes, 0),
        (line_counts, 0),
        (current_goals, None),
        (planned_paths, None),
    ):
        del values[target_size:]
        values.extend([fill] * (target_size - len(values)))
    # Redistribution slots only ever grow here (an added, idle UAV gets an
    # empty one); they are allocated by bot index, so never truncate them.
    for values in (
        state.removed_grid_path_array,
        state.removed_grid_path_array_start_val,
        state.removed_grid_filename,
        state.checkall_removed_grid_path_array_start_val,
    ):
        values.extend([0] * (target_size - len(values)))

    if removed_indexes:
        print(
            "[mission-topology] removed indexes",
            removed_indexes,
            "remaining selected indexes",
            selected_indexes,
        )
        state.remove_bot_array = []
        state.remove_bot_flag = False
    return selected_indexes


def _build_circle_points(center_xy, radius, direction):
    """8 ring points of `radius` metres around a sim-frame centre, returned in
    the sim frame. Shared by the initial handoff and by the mid-flight rebuild
    that keeps the plotted ring matching a changed WP_LOITER_RAD."""
    center_lat, center_lon = locatePosition.cartToGeo(
        state.origin, config.END_DISTANCE, [center_xy[0] * 2, center_xy[1] * 2]
    )
    circle_latlon = generate_points(center_lat, center_lon, 16, radius, direction)
    points = []
    for m in circle_latlon:
        x, y = locatePosition.geoToCart(state.origin, config.END_DISTANCE, m)
        points.append((x / 2, y / 2))
    return points


def _ring_entry_index(i, circle_points, center):
    """Pick the ring point this bot should enter the loiter on.

    The point geometrically nearest the bot wins, so a UAV arriving from the
    north takes the north arc instead of being sent across the circle. Any
    point another bot on this same ring is currently heading for is skipped --
    the search walks outward from the nearest one until it finds a free
    index -- so the bots still fan out onto distinct points, which is what the
    old slot rule was for.

    That old rule spread them by `circle_slot`, the bot's position in the
    selection list, which takes no account of where the aircraft actually is.
    With every bot approaching from the same side (the normal case -- they
    launch together) it handed the slot-0 bot the arc in front of it and sent
    the rest around the ring: measured on a 1920 m ring, one bot was assigned
    a point 4842 m away, 2.5 radii, straight across the circle.

    Called from _start_guided_circle_task, which the runner only reaches while
    holding active_goal_tasks_lock -- so reading the other bots' live tasks
    here is safe.
    """
    point_count = len(circle_points)
    if point_count == 0:
        return 0
    bot = state.s.swarm[i]
    nearest = min(
        range(point_count),
        key=lambda k: (circle_points[k][0] - bot.x) ** 2
        + (circle_points[k][1] - bot.y) ** 2,
    )
    # Ring points another bot on this same centre is already tracking. Matching
    # on the live circle_index (not a stored entry index) means a point frees
    # up again as soon as its bot walks on past it.
    taken = set()
    for other_index, other_task in state.active_goal_tasks.items():
        if other_index == i or other_task.get("type") != "guided_circle":
            continue
        if tuple(other_task.get("center") or ()) != tuple(center):
            continue
        other_ring_index = other_task.get("circle_index")
        if other_ring_index is not None:
            taken.add(other_ring_index % point_count)
    if nearest not in taken:
        return nearest
    for step in range(1, point_count):
        for candidate in (
            (nearest + step) % point_count,
            (nearest - step) % point_count,
        ):
            if candidate not in taken:
                return candidate
    # More bots than ring points -- doubling up is unavoidable; disp_field in
    # advance_bot_with_uav_pacing keeps them apart from here.
    return nearest


# --- Loiter rings: separate radius per UAV circling the same goal -----------
#
# Each UAV that starts circling a goal another UAV is also circling (or flying
# to) gets its own WP_LOITER_RAD: base + slot * GUIDED_CIRCLE_RING_STEP_M, with
# base = the lowest original radius in that group. The original value (sign
# kept: ArduPlane reads it as the circle direction) is restored as soon as the
# UAV is no longer circling. Parameter writes run on a side thread because
# dronekit waits for the autopilot to confirm them.
#
# sys id -> {"vehicle": vehicle, "original": signed WP_LOITER_RAD}
_ring_originals = {}
_ring_lock = threading.Lock()


def _same_goal(a, b):
    """Two sim-frame points within GUIDED_CIRCLE_SAME_GOAL_M metres."""
    return (
        a is not None
        and b is not None
        and 2.0 * math.hypot(a[0] - b[0], a[1] - b[1])
        <= config.GUIDED_CIRCLE_SAME_GOAL_M
    )


def _original_loiter_radius(i):
    """UAV i's own signed WP_LOITER_RAD before any ring was applied, or None."""
    sys_id = state.pos_array[i]
    with _ring_lock:
        if sys_id in _ring_originals:
            return _ring_originals[sys_id]["original"]
    return loiter.signed_radius_m(i)


def _write_loiter_radius(vehicle, value, why):
    def write():
        try:
            # vehicle.parameters["WP_LOITER_RAD"] = value
            print(f"[loiter-ring] WP_LOITER_RAD -> {value:.0f} m ({why})")
        except Exception as e:
            print(f"[loiter-ring] WP_LOITER_RAD write failed ({why})", e)

    threading.Thread(target=write, daemon=True, name="loiter-ring-param").start()


def _commanded_height(i):
    return heights.commanded(i)


def _ring_candidates(base):
    """Ring radii to try, in order. Normal mode: GUIDED_CIRCLE_RING_COUNT
    rings spread over base .. base + GUIDED_CIRCLE_RING_BAND_M, then (only if
    every one is blocked) rings outside the band every RING_STEP_M. Same
    altitude mode: base + k * RING_STEP_M, since height can't separate them."""
    step = config.GUIDED_CIRCLE_RING_STEP_M
    if state.same_alt_flag:
        return [base + k * step for k in range(len(state.vehicles) + 1)]
    count = max(1, int(config.GUIDED_CIRCLE_RING_COUNT))
    band = config.GUIDED_CIRCLE_RING_BAND_M
    in_band = (
        [base + band * k / (count - 1) for k in range(count)] if count > 1 else [base]
    )
    outer = [in_band[-1] + step * (k + 1) for k in range(len(state.vehicles))]
    return in_band + outer


def _pick_ring(i, center, base):
    """(slot, radius) for UAV i. Preferred ring = UAV i's height rank among
    every UAV on this goal (circling or still flying to it) mod
    GUIDED_CIRCLE_RING_COUNT, so with the 10 m height step drones sharing a
    ring are 3 steps (30 m) apart in height whatever order they arrive in.
    If that ring already has a UAV within GUIDED_CIRCLE_RING_MIN_VERTICAL_M
    of this height (the group changed, same altitude, uneven heights), the
    first unblocked candidate is used instead. Caller holds
    active_goal_tasks_lock."""
    my_height = _commanded_height(i)
    occupants = []  # (ring radius, height) of UAVs circling this goal
    group = [(my_height if my_height is not None else 0.0, i)]
    for j, other in state.active_goal_tasks.items():
        if j == i:
            continue
        if other.get("type") == "guided_circle":
            if not _same_goal(other.get("center"), center):
                continue
            ring = other.get("ring")
            if ring:
                occupants.append((ring["radius"], _commanded_height(j)))
        elif not (
            other.get("type") == "goal"
            and other.get("goals")
            and _same_goal(other["goals"][-1], center)
        ):
            continue
        h = _commanded_height(j)
        group.append((h if h is not None else 0.0, j))
    rank = sorted(group).index((my_height if my_height is not None else 0.0, i))
    candidates = _ring_candidates(base)

    def blocked(radius):
        return any(
            abs(r - radius) < 1.0
            and (
                h is None
                or my_height is None
                or abs(h - my_height) < config.GUIDED_CIRCLE_RING_MIN_VERTICAL_M
            )
            for r, h in occupants
        )

    if not state.same_alt_flag:
        preferred = rank % max(1, int(config.GUIDED_CIRCLE_RING_COUNT))
        if not blocked(candidates[preferred]):
            return preferred, candidates[preferred]
    for slot, radius in enumerate(candidates):
        if not blocked(radius):
            return slot, radius
    return len(candidates) - 1, candidates[-1]


def _assign_loiter_ring(i, center):
    """Give UAV i its own ring radius around `center`. Returns the ring dict
    stored on the circle task, or None when rings are off or not possible.
    Caller holds active_goal_tasks_lock."""
    if not config.GUIDED_CIRCLE_RINGS or not state.master_flag:
        return None
    if i >= len(state.vehicles):
        return None
    own = _original_loiter_radius(i)
    if own is None:
        return None
    base = None
    group_radii = [abs(own)]
    for j, other in state.active_goal_tasks.items():
        if j == i:
            continue
        if other.get("type") == "guided_circle":
            if not _same_goal(other.get("center"), center):
                continue
            ring = other.get("ring")
            if ring:
                base = ring["base"]  # already circling: keep its base
        elif other.get("type") == "goal" and other.get("goals"):
            if not _same_goal(other["goals"][-1], center):
                continue
            if j < len(state.vehicles):
                radius = _original_loiter_radius(j)
                if radius is not None:
                    group_radii.append(abs(radius))
    if base is None:
        base = min(group_radii)
    slot, radius = _pick_ring(i, center, base)
    sys_id = state.pos_array[i]
    vehicle = state.vehicles[i]
    with _ring_lock:
        _ring_originals.setdefault(sys_id, {"vehicle": vehicle, "original": own})
    signed = math.copysign(radius, own)
    if abs(signed - own) > 0.5:
        _write_loiter_radius(vehicle, signed, f"UAV {sys_id} ring slot {slot}")
    print(
        f"[loiter-ring] UAV {sys_id} slot {slot}: radius {radius:.0f} m "
        f"(base {base:.0f}, own {abs(own):.0f})"
    )
    return {"slot": slot, "base": base, "radius": radius}


def _restore_loiter_rings():
    """Put back the original WP_LOITER_RAD of every UAV no longer circling.
    Caller holds active_goal_tasks_lock."""
    with _ring_lock:
        if not _ring_originals:
            return
        entries = list(_ring_originals.items())
    for sys_id, entry in entries:
        still_circling = False
        for j, task in state.active_goal_tasks.items():
            if (
                task.get("type") == "guided_circle"
                and j < len(state.vehicles)
                and state.vehicles[j] is entry["vehicle"]
            ):
                still_circling = True
                break
        if still_circling:
            continue
        with _ring_lock:
            _ring_originals.pop(sys_id, None)
        _write_loiter_radius(
            entry["vehicle"], entry["original"], f"UAV {sys_id} restored"
        )


def apply_loiter_radius_change(indexes, signed_radius):
    """The operator changed the loiter radius of UAVs `indexes` (the server
    has already written WP_LOITER_RAD = signed_radius on them). Keep the ring
    bookkeeping in step so the old radius is never written back:
      1. the saved "original" radius becomes the new one, so a later restore
         puts back what the operator set last;
      2. selected UAVs circling with a ring get their ring re-picked around
         the new radius (base = new radius), so UAVs sharing a goal stay on
         separate rings and later arrivals use the new base.
    UAVs not in `indexes` are not touched; no task is replaced."""
    try:
        signed_radius = float(signed_radius)
    except (TypeError, ValueError):
        return
    if signed_radius == 0 or not indexes:
        return
    new_abs = abs(signed_radius)
    with state.active_goal_tasks_lock:
        for i in indexes:
            if i >= len(state.pos_array):
                continue
            sys_id = state.pos_array[i]
            with _ring_lock:
                entry = _ring_originals.get(sys_id)
                if entry is not None:
                    entry["original"] = signed_radius
                    print(
                        f"[loiter-ring] UAV {sys_id} saved radius -> "
                        f"{signed_radius:.0f} m (radius change)"
                    )
        if not config.GUIDED_CIRCLE_RINGS or not state.master_flag:
            return
        circling = []
        for i in indexes:
            task = state.active_goal_tasks.get(i)
            if (
                task
                and task.get("type") == "guided_circle"
                and task.get("ring")
                and i < len(state.vehicles)
            ):
                circling.append(i)
        # Drop the old rings first so they don't block the new picks.
        for i in circling:
            state.active_goal_tasks[i]["ring"] = None
        for i in circling:
            task = state.active_goal_tasks[i]
            slot, radius = _pick_ring(i, task["center"], new_abs)
            task["ring"] = {"slot": slot, "base": new_abs, "radius": radius}
            sys_id = state.pos_array[i]
            if abs(radius - new_abs) > 0.5:
                _write_loiter_radius(
                    state.vehicles[i],
                    math.copysign(radius, signed_radius),
                    f"UAV {sys_id} ring slot {slot} after radius change",
                )
            print(
                f"[loiter-ring] UAV {sys_id} slot {slot}: radius {radius:.0f} m "
                f"(base {new_abs:.0f}, radius change)"
            )


AUTOGOAL_RADIUS_MISMATCH_HOLD_S = 3.0


def _readable_loiter_radius_m(i):
    """Live |WP_LOITER_RAD| of UAV i, or None if it cannot be read (no
    default: a missing value must not look like a mismatch)."""
    if not state.master_flag or i >= len(state.vehicles):
        return None
    return loiter.radius_m(i)


def _warn_autogoal_radius_mismatch(i, task, now=None):
    """Auto-goal tasks only, console only -- nothing is commanded. The layout
    was made with the radius read when Automate Goals was given
    (task["autogoal_radius"]). If the aircraft's radius has differed from it
    for AUTOGOAL_RADIUS_MISMATCH_HOLD_S (e.g. changed in Mission Planner),
    say so once per task so the operator can re-send Automate Goals. The hold
    skips the moment between a GCS radius write and the swarm re-spacing."""
    frozen = task.get("autogoal_radius")
    if not frozen or task.get("autogoal_radius_warned"):
        return
    live = _readable_loiter_radius_m(i)
    now = time.time() if now is None else now
    mismatch = (
        live is not None
        and abs(live - float(frozen)) > config.CIRCLE_RADIUS_REDRAW_TOLERANCE_M
    )
    with state.active_goal_tasks_lock:
        current = state.active_goal_tasks.get(i)
        if current is not task:
            return  # replaced meanwhile
        if not mismatch:
            task.pop("autogoal_radius_mismatch_since", None)
            return
        since = task.setdefault("autogoal_radius_mismatch_since", now)
        if now - since < AUTOGOAL_RADIUS_MISMATCH_HOLD_S:
            return
        task["autogoal_radius_warned"] = True
    print(
        f"[autogoal] WARNING UAV {state.pos_array[i]}: loiter radius is now "
        f"{live:.0f} m, but its auto-goal layout was made with {float(frozen):.0f} m "
        "(read when Automate Goals was sent). Circles may overlap -- send "
        "Automate Goals again to re-space."
    )


def _circle_requested(task):
    """The command asked for a circle at the end (radius field > 0). It
    arrives as a string off the wire (e.g. "0"), so convert before testing."""
    try:
        return float(task.get("guided_circle_radius") or 0) > 0
    except (TypeError, ValueError):
        return False


def _start_guided_circle_task(i, task):
    """Transitions a completed goal task into a loitering circle around its
    final goal point. Mirrors the original (dead) foreground guided_circle
    block: 8 points around goal_latlon[-1] via generate_points(), converted
    to the local sim frame the same way.

    The command's guided_circle_radius only says WHETHER to circle: > 0
    circle, 0 fly through (a Guided Plan WAYPOINT step sends 0 and waits for
    the goal to complete). The GCS Goal button always sends the aircraft's
    own radius (the server reads it), so it always circles. The ring's
    radius and direction are the AIRCRAFT'S OWN WP_LOITER_RAD (what ArduPlane
    really orbits the goal at), never the number in the command. Auto-goal:
    the radius read from the aircraft when the command was given (its layout
    was spaced for it); the redraw in _drive_guided_circle_task follows a
    later live change.

    Radius not known yet: the task is still made -- the aircraft is sent the
    goal centre all the same -- with no ring drawn until the radius is
    known. Returns None (goal completes) when no circle was asked for."""
    goals = task.get("goals", [])
    if not goals or not _circle_requested(task):
        return None
    own_direction = loiter.direction(i)
    if own_direction is not None:
        direction = own_direction  # sign of WP_LOITER_RAD, as ArduPlane flies it
    else:
        try:
            direction = 1 if int(float(task.get("guided_circle_direction"))) >= 0 else -1
        except (TypeError, ValueError):
            direction = 1
    frozen_radius = task.get("autogoal_radius")
    radius = float(frozen_radius) if frozen_radius else _uav_loiter_radius_m(i)
    print(
        "guided_circle radius",
        "(read at Automate Goals)" if frozen_radius else "(aircraft WP_LOITER_RAD)",
        radius,
    )
    # goals[-1] is a local sim-frame (x, y) point (the /2-scaled output of
    # geoToCart in handle_concurrent_goal_command), not lat/lon --
    # _build_circle_points converts back to real coordinates for the geo math
    # and returns the ring in the sim frame.
    last_goal_x, last_goal_y = goals[-1][0], goals[-1][1]
    circle_points = []
    if radius:
        try:
            circle_points = _build_circle_points(
                (last_goal_x, last_goal_y), radius, direction
            )
        except Exception as e:
            print("[guided-circle] ring not drawn for UAV", state.pos_array[i], e)
            circle_points = []
    # Enter the ring at the arc nearest this bot, skipping points another bot
    # on the same ring is already tracking (see _ring_entry_index). This
    # replaces a stagger by circle_slot -- the bot's position in the selection
    # list -- which fanned the bots out evenly but ignored where they actually
    # were, so a bot could be assigned the far side and cross the whole circle
    # to take up station. circle_slot/circle_slot_count are still set by the
    # assign_* functions; nothing reads them now.
    center = (last_goal_x, last_goal_y)
    start_index = _ring_entry_index(i, circle_points, center)
    if circle_points:
        entry_distance_m = 2.0 * math.hypot(
            circle_points[start_index][0] - state.s.swarm[i].x,
            circle_points[start_index][1] - state.s.swarm[i].y,
        )
        print(
            "[guided-circle] starting for UAV",
            state.pos_array[i],
            "radius",
            radius,
            "direction",
            direction,
            "entry_index",
            start_index,
            f"({entry_distance_m:.0f} m away)",
        )
    else:
        print(
            "[guided-circle] starting for UAV",
            state.pos_array[i],
            "-- WP_LOITER_RAD not known yet: aircraft sent the goal centre, "
            "ring drawn once the radius is known",
        )
    ring = _assign_loiter_ring(i, center)
    circle_task = {
        "type": "guided_circle",
        # Own ring around this goal (slot/base/radius), None without rings.
        "ring": ring,
        "circle_points": circle_points,
        "circle_index": start_index,
        # The ring's centre (= the final goal point, sim frame). This is what
        # is actually commanded to the aircraft now: ArduPilot Plane in GUIDED
        # loiters around a position target at its own WP_LOITER_RAD, so the
        # autopilot flies a true constant-radius orbit instead of chasing the
        # synthesized ring. circle_points is kept for the plot overlay (and
        # for the pursuit path, if it is ever restored).
        "center": center,
        # What circle_points was drawn at, so _drive_guided_circle_task can
        # notice a mid-flight WP_LOITER_RAD change and redraw the ring.
        "radius": radius,
        "direction": direction,
        # Still part of the "Automate Goals" layout once circling.
        "autogoal": bool(task.get("autogoal")),
    }
    if frozen_radius:
        circle_task["autogoal_radius"] = float(frozen_radius)
        if task.get("autogoal_radius_warned"):
            circle_task["autogoal_radius_warned"] = True  # said once already
    return circle_task


def _drive_goal_task(i, b, task, completed):
    _warn_autogoal_radius_mismatch(i, task)  # auto-goal only; prints, never commands
    goals = task.get("goals", [])
    goal_index = task.get("goal_index", 0)
    if goal_index >= len(goals):
        completed.append(i)
        return
    goal_position = goals[goal_index]
    next_goal = goals[goal_index + 1] if goal_index + 1 < len(goals) else None
    if next_goal is None:
        # FINAL goal point. The bot does NOT have to reach the exact goal xy:
        # as soon as it comes within one loiter radius of the goal it stops
        # transiting and hands off to the guided circle. It is already standing
        # on the loiter ring at that moment, so there is nothing left to fly.
        #
        # The aircraft ends up on that same ring without being tested for it:
        # the loiter commands the CENTRE, and ArduPilot answers a GUIDED
        # position target by orbiting it at WP_LOITER_RAD -- so the aircraft
        # converges to exactly the loiter radius on its own. Testing the bot
        # rather than the aircraft is what lets both arrive together instead of
        # the bot parking on the goal while the aircraft is still inbound.
        #
        # This replaces a test on the real UAV's distance to the goal, which
        # needed a closest-approach latch and an extra margin on top of
        # WP_LOITER_RAD to be satisfiable at all: once the aircraft was
        # orbiting, its distance to the centre converged to the loiter radius
        # and could never drop below it, so "distance <= radius" tested the
        # boundary of what is physically achievable and failed by a couple of
        # metres forever (observed: dis pinned at 2162.4 m against a ~2160 m
        # radius, frozen tick after tick, bot parked 0.45 m from its goal).
        #
        # (uav_reached_waypoint's general bot_reached AND flyby-radius rule
        # still applies everywhere else -- intermediate points below, and
        # search/split via _drive_mission_task.)
        #
        # The circle's size is always the aircraft's own WP_LOITER_RAD, never
        # the number in the command (that only says whether to circle).
        # Sim units are half-scale, so double to compare in real metres.
        goal_distance = 2.0 * math.hypot(goal_position[0] - b.x, goal_position[1] - b.y)
        if _circle_requested(task):
            # Auto-goal: the radius read when the command was given (what its
            # layout was spaced for); plain goal: the live WP_LOITER_RAD.
            frozen_radius = task.get("autogoal_radius")
            radius = float(frozen_radius) if frozen_radius else _uav_loiter_radius_m(i)
            if radius is not None:
                reached_goal = goal_distance <= radius
            else:
                # Radius not known from the aircraft: hand off once the bot is
                # on the goal itself (the circle task then sends the goal centre).
                reached_goal = bot_at_waypoint(b, goal_position, 15)
            if reached_goal:
                print(
                    f"[goal-task] UAV {state.pos_array[i]} bot reached "
                    f"{goal_distance:.0f} m from goal (loiter radius "
                    + (f"{radius:.0f} m" if radius is not None else "not known")
                    + ") -- starting circle"
                )
        else:
            # Fly-through goal (Guided Plan WAYPOINT, radius 0): no circle, so
            # the UAV has to actually arrive before the task can complete.
            reached_goal, goal_distance = uav_reached_waypoint(
                i, b, goal_position, sim_radius=15, is_final=True
            )
    else:
        reached_goal, goal_distance = uav_reached_waypoint(
            i,
            b,
            goal_position,
            sim_radius=15,
            next_goal=next_goal,
            is_final=False,
        )
    if reached_goal:
        if config.BOT_SYNC_DEBUG:
            print(
                f"[waypoint-advance] label=goal bot={i} "
                f"index={goal_index}->{goal_index + 1} "
                f"bot=({b.x:.2f},{b.y:.2f}) goal=({goal_position[0]:.2f},{goal_position[1]:.2f})"
            )
        if goal_distance is not None:
            print(f"[uav-flyby] bot {i}: switching goal at {goal_distance:.1f} m")
        goal_index += 1
        if goal_index >= len(goals):
            frozen_radius = task.get("autogoal_radius")
            if not _circle_requested(task):
                circle_radius = 0
            elif frozen_radius:
                circle_radius = float(frozen_radius)
            else:
                circle_radius = _uav_loiter_radius_m(i)
            print(
                f"[goal-task] UAV {state.pos_array[i]} reached its final goal; "
                f"guided-circle radius = {circle_radius} m "
                + ("(read at Automate Goals)" if frozen_radius else "(aircraft WP_LOITER_RAD)")
            )
            circle_task = _start_guided_circle_task(i, task)
            # This goal task is over either way -- drop its closest-approach
            # latch so a later goal for this bot starts measuring afresh.
            state.goal_min_distance.pop(i, None)
            with state.active_goal_tasks_lock:
                if i in state.active_goal_tasks:
                    if circle_task is not None:
                        state.active_goal_tasks[i] = circle_task
                    else:
                        del state.active_goal_tasks[i]
            if circle_task is None:
                completed.append(i)
                print("[goal-task] completed UAV", state.pos_array[i])
            return
        with state.active_goal_tasks_lock:
            if i in state.active_goal_tasks:
                state.active_goal_tasks[i]["goal_index"] = goal_index
        goal_position = goals[goal_index]
    # Bot still advances via advance_bot_with_uav_pacing -- the UAV<->bot
    # distance-based slowdown/freeze inside it is what's commented out (see
    # the "DISABLED for testing" block in uav/guidance.py), not the call
    # itself, so 'goal' keeps moving at full pace regardless of that distance.
    advance_bot_with_uav_pacing(i, b, goal_position, label="goal")
    # The aircraft is sent the BOT'S OWN POSITION and nothing else. No
    # look-ahead projection, no avoidance offset, no distance term of any
    # kind is added on top -- the bot's cmd.exec (goal steering + bot
    # dispersion, paced at the aircraft's own ground speed) is the single
    # thing that decides where this UAV is told to go.
    #
    # This is what makes the end state correct by construction: when the bot
    # reaches its final goal it stops, so the commanded point stops with it,
    # ON the goal. The aircraft arrives and ArduPilot simply loiters there at
    # WP_LOITER_RAD -- native GUIDED behaviour, no synthesized ring needed to
    # get it. And because nothing is ever added to the bot's position, there
    # is no longer any way for the target to end up miles beyond the goal.
    #
    # (The previous pursuit target did exactly that: it projected 720 SIM
    # units = 1440 m along the bot's heading, so once the bot stalled on its
    # goal the aircraft was still being sent 1.4 km past it, flew out there,
    # loitered on that point, and receded from the goal it was meant to
    # capture. Restore pursuit_target_with_avoidance(i, b) here to go back.)
    # Real-UAV separation, layered on top: the aircraft still follows its own
    # bot, but the commanded point is nudged away from every OTHER aircraft's
    # live GPS position inside UAV_COLLISION_AVOID_RADIUS_M. Computed from
    # real telemetry, so it stays meaningful even when a bot and its aircraft
    # have drifted apart, and it is a no-op ((0, 0)) whenever there is no fix
    # or nothing is in range -- the follow-the-bot behaviour is unchanged then.
    # avoid_x, avoid_y = real_uav_avoidance_vector(i)
    _drive_vehicle_towards(i, b, pursuit_target_with_avoidance(i, b))


def _drive_guided_circle_task(i, b, task, completed):
    """Continuous loiter -- never adds to completed under normal operation;
    only stops via active_goal_tasks being overwritten by a new command or
    cleared by an explicit stop, matching the original design's intent
    (circle until told otherwise)."""
    circle_points = task.get("circle_points", [])
    center = task.get("center")
    if center is None:
        if not circle_points:
            completed.append(i)  # neither a centre nor a ring: nothing to circle
            return
        # Older/partial task dicts: fall back to the ring's centroid.
        center = (
            sum(p[0] for p in circle_points) / len(circle_points),
            sum(p[1] for p in circle_points) / len(circle_points),
        )
    _warn_autogoal_radius_mismatch(i, task)  # auto-goal only; prints, never commands

    # Keep the drawn ring honest when WP_LOITER_RAD changes mid-flight. The
    # aircraft's actual orbit follows the parameter immediately (the autopilot
    # is flying it), but circle_points was generated once at handoff -- so
    # without this the overlay keeps showing the OLD radius while the aircraft
    # flies the new one. That is the "plot not showing properly" after a live
    # radius change on a 'goal': autogoal escapes it only because a radius
    # change there rebuilds every task from scratch.
    # Also draws the ring of a circle started before the radius was known.
    live_radius = _uav_loiter_radius_m(i)
    built_radius = task.get("radius")
    if live_radius is not None and (
        not built_radius
        or not circle_points
        or abs(live_radius - built_radius) > config.CIRCLE_RADIUS_REDRAW_TOLERANCE_M
    ):
        own_direction = loiter.direction(i)
        direction = (
            own_direction if own_direction is not None else task.get("direction", 1)
        )
        try:
            circle_points = _build_circle_points(center, live_radius, direction)
            with state.active_goal_tasks_lock:
                if i in state.active_goal_tasks:
                    state.active_goal_tasks[i]["circle_points"] = circle_points
                    state.active_goal_tasks[i]["radius"] = live_radius
                    state.active_goal_tasks[i]["direction"] = direction
            print(
                f"[guided-circle] UAV {state.pos_array[i]} ring drawn at "
                f"{live_radius:.0f} m (aircraft WP_LOITER_RAD"
                + (f", was {built_radius:.0f} m)" if built_radius else ")")
            )
        except Exception as e:
            print("[guided-circle] ring redraw failed for UAV", state.pos_array[i], e)

    # Bot rides the real UAV's own GUIDED orbit: placed on the WP_LOITER_RAD
    # circle at the UAV's live angle round the goal (gap 0), moved through
    # cmd.exec. Only without a GPS fix does it fall back to lapping
    # circle_points below.
    # Collision avoidance while circling: the commanded centre is pushed away
    # from any other UAV inside UAV_COLLISION_AVOID_RADIUS_M (same push search
    # uses), which moves ArduPlane's whole circle away from it while close.
    avoid_x, avoid_y = real_uav_avoidance_vector(i)
    commanded_center = (center[0] + avoid_x, center[1] + avoid_y)
    if advance_bot_on_loiter_circle(i, b, center):
        _drive_vehicle_towards(i, b, commanded_center)
        return
    if not circle_points:
        # Radius not known yet, so no ring to lap: the bot holds, the aircraft
        # is still sent the goal centre (ArduPlane orbits it on its own).
        _drive_vehicle_towards(i, b, commanded_center)
        return

    circle_index = task.get("circle_index", 0) % len(circle_points)
    goal_position = circle_points[circle_index]
    # Wide dispersion term (matches the reference implementation's loiter
    # loop) keeps bots that start on/near the same ring point pushed apart
    # from each other throughout the circle, on top of the per-bot starting
    # stagger assigned in _start_guided_circle_task. advance_bot_with_uav_pacing
    # applies that same dispersion field internally, plus real-UAV-distance
    # pacing -- previously this called cmd.exec(b) with no step_size at
    # all, so the bot lapped the ring at full speed regardless of whether
    # the real aircraft (which can't match a tight ring's turn rate) was
    # anywhere close to keeping up, and the gap between them only grew.
    advance_bot_with_uav_pacing(i, b, goal_position, label="guided_circle", leash=False)
    dx = abs(goal_position[0] - b.x)
    dy = abs(goal_position[1] - b.y)
    if dx <= 5 and dy <= 5:
        circle_index = (circle_index + 1) % len(circle_points)
        with state.active_goal_tasks_lock:
            if i in state.active_goal_tasks:
                state.active_goal_tasks[i]["circle_index"] = circle_index

    # Loiter phase: command the GOAL POINT itself (the ring centre), never the
    # transit look-ahead. ArduPilot Plane in GUIDED orbits a position target at
    # its own LIVE WP_LOITER_RAD, so the surveillance circle is centred on the
    # goal and follows a mid-flight radius change by itself. The look-ahead is
    # for transit only: here it sits ahead of a bot lapping the ring, so the
    # aircraft would orbit that point instead of the goal. The bot keeps lapping
    # circle_points above purely for the plot overlay.
    _drive_vehicle_towards(i, b, commanded_center)


def _drive_mission_task(i, b, task, completed):
    line_index = task.get("line_index", 0)
    num_lines = task.get("num_lines", 0)
    label = task.get("label", "mission")
    if line_index >= num_lines:
        # Self-healing: before stopping, take over a lost drone's lane.
        outcome = _mission_takeover(i, b, task)
        if outcome == "wait":
            return  # hold here; another drone is nearer to the pending lane
        if outcome == "done":
            completed.append(i)
            print(f"[{label}-task] completed UAV", state.pos_array[i])
            return
        line_index = task["line_index"]
        num_lines = task["num_lines"]
    try:
        goal_lat_lon = read_specific_line(task["csv_path"], line_index)
    except Exception as e:
        print(f"[{label}-task] read failed", task.get("csv_path"), e)
        completed.append(i)
        return
    goal_position = (goal_lat_lon[0][0], goal_lat_lon[0][1])
    is_curve = str(goal_lat_lon[0][2]).strip().lower() == "true"
    is_last_point = line_index >= num_lines - 1
    sim_radius = (
        config.MISSION_FINAL_POINT_RADIUS
        if is_last_point
        else config.MISSION_POINT_SWITCH_RADIUS
    )
    next_goal = None
    if not is_last_point:
        try:
            next_row = read_specific_line(task["csv_path"], line_index + 1)
            next_goal = (next_row[0][0], next_row[0][1])
        except Exception as e:
            print(f"[{label}-task] next point read failed", e)
    # If the bot has already arrived at goal_position, pacing it toward
    # that same point again pulls with ~zero magnitude and it goes fully
    # static -- and a static bot means a static pursuit target
    # (compute_lookahead_target is anchored on the bot's own x/y/heading),
    # which risks the real aircraft closing in on a fixed point and
    # orbiting it while a lead-cap hold keeps line_index from advancing.
    # Pacing toward next_goal instead keeps the bot -- and therefore the
    # pursuit target -- moving, without touching line_index itself; that
    # still only advances once the lead cap below allows it.
    # Same box as the uav_reached_waypoint call below (tighter on curve
    # points): a wider one parks the bot short of a curve.
    already_at_goal = bot_at_waypoint(b, goal_position, sim_radius, is_curve)
    pacing_target = (
        next_goal if (already_at_goal and next_goal is not None) else goal_position
    )
    if pacing_target is goal_position and not is_curve:
        # Straight lane leg: steer along the lane line, not at its end
        pacing_target = lane_follow_target(
            b, previous_point(task["csv_path"], line_index), goal_position
        )
    dis, _step_size = advance_bot_with_uav_pacing(i, b, pacing_target, label="mission")
    reached_goal, goal_distance = uav_reached_waypoint(
        i,
        b,
        goal_position,
        sim_radius=sim_radius,
        next_goal=next_goal,
        is_curve=is_curve,
        is_final=is_last_point,
    )
    if reached_goal:
        if goal_distance is not None:
            print(
                f"[uav-flyby] bot {i}: switching {label} point at {goal_distance:.1f} m"
            )
        signed_lead = signed_uav_lead(i, b)
        uav_is_ahead = signed_lead is not None and signed_lead > 0
        if dis > config.UAV_MAX_VIRTUAL_LEAD_M and not uav_is_ahead:
            # Real aircraft is too far BEHIND to commit to a new point yet
            # -- hold line_index here (the bot still tracks this same
            # point; only advancing to the NEXT one is paused) so the lead
            # can't keep growing unbounded the way it did with pacing
            # alone. Never holds just because `dis` is large when the UAV
            # is actually ahead -- that's not lagging.
            if config.BOT_SYNC_DEBUG:
                print(
                    f"[lead-cap] bot={i} holding at current {label} point -- "
                    f"dis={dis:.1f}m exceeds "
                    f"UAV_MAX_VIRTUAL_LEAD_M={config.UAV_MAX_VIRTUAL_LEAD_M:.0f}m"
                )
        else:
            line_index += 1
            with state.active_goal_tasks_lock:
                if i in state.active_goal_tasks:
                    state.active_goal_tasks[i]["line_index"] = line_index
    # Pursuit point ahead of the bot's own heading, corrected for real
    # UAV-to-UAV separation -- same guidance goal/search/split all use now,
    # instead of the CSV-line-anchored curve/line look-ahead this used to
    # compute from the bot's own position alone.
    if (
        is_last_point
        and (already_at_goal or line_index >= num_lines)
        and state.master_flag
    ):
        # The bot sits on its LAST point waiting for the real UAV to fly
        # through it (uav_reached_waypoint). A point ahead of a parked bot
        # swings with its jittering heading and the UAV only orbits it, never
        # arriving -- so send the UAV to the point itself (plus avoidance).
        # The tick it finishes (line_index past the end) is the LAST command
        # this task ever sends, so it must not be rate-limited away: else the
        # UAV keeps orbiting the previous look-ahead point, ~500 m past the
        # last point (25 Dec 17:28, UAV 2 after its search).
        avoid_x, avoid_y = real_uav_avoidance_vector(i)
        _drive_vehicle_towards(
            i,
            b,
            (goal_position[0] + avoid_x, goal_position[1] + avoid_y),
            force=line_index >= num_lines,
        )
        return
    _drive_vehicle_towards(i, b, pursuit_target_with_avoidance(i, b))


def _goal_task_runner():
    """Background thread, independent of the main command-dispatch loop.
    Continuously drives whichever bot indexes have an active_goal_tasks
    entry (goal, search, or split), so any command assigned to a UAV
    subset keeps progressing regardless of what the rest of the swarm is
    doing. There is no foreground "current mission" for these three
    command types anymore -- check_for_new_command/MissionPreempted is
    only reached by whatever hasn't been generalized this way yet
    (navigate, home, etc.)."""
    from medur_swarm.tasks.altitude import _drive_altitude_task

    while True:
        time.sleep(config.SLEEP_TIMES.get(len(state.pos_array), 0.1))
        try:
            # Keep assignment/replacement and a complete drive tick mutually
            # exclusive. A selected-UAV command therefore takes effect at the
            # next tick at the latest, with no stale command after replacement.
            with state.active_goal_tasks_lock:
                # Before the empty check, so a stop still restores the radius.
                _restore_loiter_rings()
                tasks_snapshot = list(state.active_goal_tasks.items())
                if not tasks_snapshot:
                    continue
                completed = []
                for i, task in tasks_snapshot:
                    if state.active_goal_tasks.get(i) is not task:
                        continue
                    if i >= len(state.s.swarm) or i >= len(state.pos_array):
                        completed.append(i)
                        continue
                    if not link_monitor.ready(i):
                        continue  # link down: hold the bot and its task as they are
                    if not mode_gate.ready(i):
                        # Not in GUIDED: ArduPlane would reject every target.
                        # The bot rides its aircraft until GUIDED comes back.
                        continue
                    b = state.s.swarm[i]
                    task_type = task.get("type")
                    if task_type == "mission":
                        _drive_mission_task(i, b, task, completed)
                    elif task_type == "guided_circle":
                        _drive_guided_circle_task(i, b, task, completed)
                    elif task_type == "altitude":
                        _drive_altitude_task(i, b, task, completed)
                    else:
                        _drive_goal_task(i, b, task, completed)
                if completed:
                    for i in completed:
                        state.active_goal_tasks.pop(i, None)
            # NOTE: deliberately does not call gui.update() here.
            # matplotlib's default Tk backend is not thread-safe -- all GUI
            # calls must happen on the thread that created the figure
            # (the main thread, via a foreground search/split/navigate
            # loop's own gui.update() calls). Calling it from this
            # background thread throws "Calling Tcl from different
            # apartment"/"main thread is not in main loop" every cycle.
            # Consequence: a UAV running purely as a background concurrent
            # task, with nothing currently occupying a foreground loop,
            # won't visibly move on the plot until some foreground loop's
            # own gui.update() call happens to run again.
        except Exception as e:
            print("[goal-task] runner exception", e)
            # The runner retries every tick, so a persistent fault would repeat
            # this ~10x a second: report (with traceback) only when the error
            # changes or every ERROR_REPORT_INTERVAL_S while it persists.
            why = repr(e)[:120]
            now = time.monotonic()
            if why != _last_error[0] or now - _last_error[1] >= ERROR_REPORT_INTERVAL_S:
                _last_error[:] = [why, now]
                traceback.print_exc()
                lifecycle.report_task_error(why)


ERROR_REPORT_INTERVAL_S = 10.0
_last_error = [None, 0.0]  # [repr of the last reported error, monotonic time]


def start_goal_task_thread():
    goal_task_thread = threading.Thread(target=_goal_task_runner)
    goal_task_thread.daemon = True
    goal_task_thread.start()
    return goal_task_thread
