"""'search' command: BezierCurveMultiple grid-search coverage, flown by
whichever UAV subset the operator selected (or the whole connected fleet)."""

import csv
import math
import os
import time

import locatePosition
from dronekit import LocationGlobalRelative
from bezier_curve_multiple import BezierCurveMultiple
from mission_paths import uav_path_csv
from swarm_tasks.simulation import simulation as sim
from swarm_tasks.simulation import visualizer as viz

import swarm_tasks

from medur_swarm import boundary, config, heights, state
from medur_swarm.utils import (
    allocate_drones,
    flying_ids_in_order,
    parse_selected_uav_ids,
    read_origin,
    read_specific_line,
    selected_swarm_indexes,
    split_flip_suffix,
)
from medur_swarm.uav.guidance import (
    advance_bot_with_uav_pacing,
    bot_at_waypoint,
    lane_follow_target,
    lookahead_distance_sim,
    previous_point,
    real_uav_avoidance_vector,
    signed_uav_lead,
    uav_reached_waypoint,
)
from medur_swarm.uav import airborne, link_monitor, mode_gate
from medur_swarm.uav.goto import send_goto
from medur_swarm.uav.telemetry import live_gps_plot_points, sync_bot_headings
from medur_swarm.uav.management import remove_vehicle
from medur_swarm.tasks.lane_entry import apply_lane_flips
from medur_swarm.tasks.runner import (
    assign_mission_tasks,
    keep_diverted_search_work,
    claim_nearest_leftover_area,
    takeover_in_progress,
    takeover_search_done,
    taking_over,
    start_deferred_redistribution_round,
    synchronize_mission_topology,
)
from medur_swarm.communication.dispatch import check_for_new_command


def lookahead_point(x, y, theta, distance=10):
    lx = x + distance * math.cos(theta)
    ly = y + distance * math.sin(theta)
    return (lx, ly)


def compute_lookahead_target(x, y, theta, rx, ry, distance, min_lead=None):
    """
    tx,ty = the point handed to the real vehicle: a fixed point on the
    bot's heading line, distance ahead of the bot, that the vehicle
    closes on -- never a point that runs away from it, and never one
    that falls behind it.

    x,y,theta -- bot pose (sim frame)
    rx,ry     -- vehicle's live position (sim frame, same units as x,y)
    distance  -- lookahead distance ahead of the BOT, sim units
    min_lead  -- once the vehicle has passed the bot-anchored target,
                 how far ahead of the vehicle to keep it instead.
                 Defaults to half distance.

    along is the vehicle's signed progress along the bot's heading:
    >0 means it has already passed the bot going that way. Anchoring
    the target to that progress (target_along = along + distance) is
    what misbehaves once the vehicle gets ahead -- the target then
    advances by exactly as much as the vehicle does, so the vehicle
    chases a carrot it can never reach and keeps building lead on the
    bot. Behind, the same formula is self-stabilising (the gap grows,
    giving a far target and a gentle straight-line pursuit), which is
    why only the "ahead" case shows the problem.

    So along is used here purely as a floor, not as the anchor: the
    target normally sits at a FIXED distance ahead of the bot, so a
    vehicle that is ahead actually closes on it and bleeds off its
    lead. Only when the vehicle has genuinely overflown that point
    does the target get pushed out, and then just by min_lead -- far
    enough to avoid commanding a reversal a fixed-wing can't fly.
    """
    if min_lead is None:
        min_lead = distance * 0.5

    # Signed distance of vehicle along the bot's current heading
    along = (rx - x) * math.cos(theta) + (ry - y) * math.sin(theta)

    target_along = max(distance, along + min_lead)

    return lookahead_point(x, y, theta, target_along)


def return_distance(loiter_radius):
    """Calculates the return distance based on the loiter radius."""
    return (loiter_radius / 2) + 100


def start_search_mission(decoded_index):
    """Parses a 'search,...' command and registers it as a background
    mission task for whichever UAV subset it targets, without touching
    the foreground dispatch loop. Only used for the concurrent-intercept
    path (search arriving while something else is already running) --
    a fresh top-level search dispatch still uses its own foreground loop,
    unchanged."""
    # UAVs the server starts from the east end (same as its GCS preview)
    decoded_index, flips = split_flip_suffix(decoded_index)
    msg_parts = decoded_index.split(",", 6)
    selected_uav_raw = msg_parts[6] if len(msg_parts) > 6 else None
    f, center_lat, center_lon, num_uavs, grid_space, coverage_area = msg_parts[:6]
    selected_uav_ids = parse_selected_uav_ids(selected_uav_raw)
    if not selected_uav_ids:
        return False
    selected_indexes = selected_swarm_indexes(selected_uav_ids)
    plan_backup = boundary.snapshot(selected_uav_ids)
    # Strips for the UAVs that fly it (command order kept), one each
    selected_uav_ids = flying_ids_in_order(selected_uav_ids, selected_indexes)
    effective_num_uavs = max(1, len(selected_indexes))
    curve = BezierCurveMultiple(
        state.origin,
        float(center_lat),
        float(center_lon),
        effective_num_uavs,
        int(grid_space),
        int(coverage_area),
        uav_ids=selected_uav_ids,
    )
    curve.GridFormation()
    curve.generate_bezier_curve()
    csv_paths_by_index = {}
    for bot_index in selected_indexes:
        # Each bot flies the strip generated for ITS OWN UAV id
        csv_paths_by_index[bot_index] = uav_path_csv(state.pos_array[bot_index])
    apply_lane_flips(selected_uav_ids, flips, "search")
    boundary.check_csv_paths(csv_paths_by_index.values(), "search", restore=plan_backup)
    assign_mission_tasks(csv_paths_by_index, "search")
    print(
        "[concurrent search] accepted during running mission",
        selected_uav_ids,
        selected_indexes,
    )
    return True


def handle_concurrent_search_command(command_data):
    if not command_data.startswith(b"search"):
        return False
    try:
        return start_search_mission(command_data.decode("utf-8"))
    except boundary.FenceViolation:
        raise
    except Exception as e:
        print("[concurrent search] failed", e)
        return False


def run_search_command(data):
    """The foreground 'search' dispatch-loop handler. Never signals an
    outer-loop abort -- its own inner while loop only exits via an
    internal `break` (on stop), then falls through exactly like the
    original inline block did."""
    if not (data.startswith(b"search") or state.search_flag):
        return
    print("data", data)
    decoded_index = data.decode("utf-8")  # Assuming utf-8 encoding, adjust if needed
    print("decoded_index", decoded_index)
    # UAVs the server starts from the east end (same as its GCS preview)
    decoded_index, flips = split_flip_suffix(decoded_index)
    msg_parts = decoded_index.split(",", 6)
    selected_uav_raw = msg_parts[6] if len(msg_parts) > 6 else None
    f, center_lat, center_lon, num_uavs, grid_space, coverage_area = msg_parts[:6]
    selected_uav_ids = parse_selected_uav_ids(selected_uav_raw)
    selected_indexes = selected_swarm_indexes(selected_uav_ids)
    selected_index_set = set(selected_indexes)
    plan_backup = boundary.snapshot(selected_uav_ids, selected_indexes)
    # A bot can still have an active_goal_tasks entry from an earlier
    # goal command (still en route, or already looping forever as a
    # guided_circle) -- without clearing it here, this fresh search
    # would see it below and mark the bot "diverted" before it's
    # ever given a single search waypoint, silently ceding control
    # to the stale task instead of actually starting the search.
    with state.active_goal_tasks_lock:
        for i in selected_indexes:
            state.active_goal_tasks.pop(i, None)
    effective_num_uavs = max(
        1, len(selected_indexes) if selected_uav_ids else int(num_uavs)
    )
    print(
        "[search] selected_uav_ids",
        selected_uav_ids,
        "selected_indexes",
        selected_indexes,
    )
    # Whole-swarm search (no explicit subset) targets every connected
    # UAV in pos_array order -- same order effective_num_uavs falls
    # back to num_uavs (== len(pos_array)) for, so the two line up.
    ids_for_curve = (
        flying_ids_in_order(selected_uav_ids, selected_indexes)
        if selected_uav_ids
        else state.pos_array[:effective_num_uavs]
    )
    curve = BezierCurveMultiple(
        state.origin,
        float(center_lat),
        float(center_lon),
        effective_num_uavs,
        int(grid_space),
        int(coverage_area),
        uav_ids=ids_for_curve,
    )
    val = curve.GridFormation()
    path = curve.generate_bezier_curve()
    apply_lane_flips(ids_for_curve, flips, "search")  # as the server decided
    # Refuse a plan that leaves the fence -- before the simulation is rebuilt or
    # any bot moves; the previous paths/tasks are put back as they were.
    boundary.check_csv_paths(
        [uav_path_csv(u) for u in ids_for_curve], "search", restore=plan_backup
    )
    state.search_step = 1
    gui = None
    if state.master_flag:
        state.index = "data"
        state.uav_home_pos = []
        for vehicle in state.vehicles:
            lat = vehicle.location.global_relative_frame.lat
            lon = vehicle.location.global_relative_frame.lon
            x, y = locatePosition.geoToCart(
                state.origin, config.END_DISTANCE, [lat, lon]
            )
            state.uav_home_pos.append((x / 2, y / 2))
        swarm_tasks.utils.robot.DEFAULT_SIZE = 0.4
        # Search-only bot speed bump (+0.5 over the global default set in
        # main.py) -- not applied to goal/split, only here.
        swarm_tasks.utils.robot.MAX_SPEED = 3.0
        state.s = sim.Simulation(
            state.uav_home_pos, num_bots=state.num_bots, env_name=state.file_name
        )
        sync_bot_headings()  # bots start along their UAV's heading
        gui = viz.Gui(state.s)

    print("Search Started")
    state.search_flag_val = 0
    f = ""
    num_lines = [0] * len(state.pos_array)
    goal_position = []
    cwd = os.getcwd()
    print("search_flag_val", state.search_flag_val)
    state.grid_path_array = [0] * len(state.pos_array)
    # A previous split/search may have left this module-level list at
    # a different fleet size. Start each mission in the current
    # topology, rather than waiting for the first removal to expose it.
    state.all_uav_csv_grid_array = [0] * len(state.pos_array)
    if state.search_flag_val == 0:
        state.search_flag_val += 1
        csv_file_paths = []
        # Same order as selected_indexes (the hand-out below pairs them by
        # position): each bot gets the strip generated for ITS OWN UAV id.
        # Was ids_for_curve order -- with a GCS selection like [1, 3, 2]
        # UAV 2 then flew UAV 3's strip and the GCS showed the wrong one.
        for bot_index in selected_indexes[:effective_num_uavs]:
            csv_file_paths.append(uav_path_csv(state.pos_array[bot_index]))
        print("csv_file_paths", csv_file_paths)
    state.removed_grid_path_array_index = 0
    print("grid_path_array", state.grid_path_array)
    current_goals = [None] * len(state.pos_array)
    planned_paths_by_bot = [None] * len(state.pos_array)
    my_seq = state.last_seq
    diverted_indexes = set()
    # Diverted UAVs whose unfinished lane is already kept for the others.
    diverted_preserved = set()
    # Removals queued before this mission were already applied to the
    # topology it was planned from; only removals from now on concern it.
    state.remove_bot_flag = False
    state.remove_bot_array = []
    # Tell apply_different_heights this loop owns these bots' movement, so a
    # concurrent 'different' only re-targets their altitude (picked up by the
    # simple_goto below next tick) instead of spawning an altitude task that
    # would divert them out of the search for good.
    state.foreground_mission_indexes = set(selected_indexes)
    state.origin = read_origin(config.RECTANGLES_PATH)
    while 1:
        if state.num_bots == 10:
            time.sleep(0.1)
        elif state.num_bots == 9:
            time.sleep(0.1)
        elif state.num_bots == 8:
            time.sleep(0.11)
        elif state.num_bots == 7:
            time.sleep(0.11)
        elif state.num_bots == 6:
            time.sleep(0.12)  # verified
        elif state.num_bots == 5:
            time.sleep(0.12)  # verified
        elif state.num_bots == 4:
            time.sleep(0.123)
        elif state.num_bots == 3:
            time.sleep(0.125)
        elif state.num_bots == 2:
            time.sleep(0.13)
        elif state.num_bots == 1:
            time.sleep(0.13)
        check_for_new_command(my_seq)
        if state.vehicle_lost_flag:
            state.vehicle_lost_flag = True
            x = remove_vehicle()
            print(x)
        # Also keeps each removed UAV's unfinished work for redistribution
        selected_indexes = synchronize_mission_topology(
            selected_indexes,
            csv_file_paths,
            state.all_uav_csv_grid_array,
            state.grid_path_array,
            num_lines,
            current_goals,
            planned_paths_by_bot,
            index_sets=(diverted_indexes, diverted_preserved),
        )
        # A UAV sent to a goal (or another task) leaves its lane unfinished:
        # keep that lane for the UAVs still searching, and leave the diverted
        # ones out of every "all finished" check and out of the hand-out.
        keep_diverted_search_work(
            selected_indexes,
            diverted_indexes,
            diverted_preserved,
            state.all_uav_csv_grid_array,
            state.grid_path_array,
        )
        active_indexes = [x for x in selected_indexes if x not in diverted_indexes]
        start_deferred_redistribution_round(active_indexes)
        selected_index_set = set(selected_indexes)
        # Keep the "this loop owns these bots" set aligned after any add/remove.
        state.foreground_mission_indexes = set(selected_indexes)

        if state.search_step == 1:
            for path_slot, bot_index in enumerate(selected_indexes):
                if path_slot >= len(csv_file_paths) or bot_index >= len(
                    state.all_uav_csv_grid_array
                ):
                    print(
                        "[search] skipped stale path assignment",
                        path_slot,
                        bot_index,
                    )
                    continue
                state.all_uav_csv_grid_array[bot_index] = csv_file_paths[path_slot]
                # Read once here (not every tick), per bot -- both the
                # line count used for THIS bot's own grid_path_array
                # bounds check below, and the whole planned route for
                # the show_planned_path() overlay. Per-bot matters: a
                # concurrent redirect (search re-targeting a UAV
                # subset while this mission is still running, see
                # start_search_mission()) overwrites just that
                # subset's csv files with a differently-sized grid --
                # a single num_lines shared across every bot (read
                # from whichever one file) would silently go wrong
                # for every OTHER, unrelated bot still reading its
                # own file, causing an out-of-range
                # read_specific_line() the moment that bot's
                # grid_path_array outpaces the now-wrong shared bound.
                try:
                    with open(state.all_uav_csv_grid_array[bot_index], "rt") as f:
                        rows = list(csv.reader(f))
                    num_lines[bot_index] = len(rows)
                    planned_paths_by_bot[bot_index] = [
                        (float(row[0]), float(row[1])) for row in rows
                    ]
                except Exception as e:
                    print("[planned-path] failed to read for bot", bot_index, e)
            print(
                "all_uav_csv_grid_array",
                state.all_uav_csv_grid_array,
                "num_lines",
                num_lines,
            )
            state.search_step += 1
        for i, b in enumerate(state.s.swarm):
            if i not in selected_index_set:
                continue
            if i in state.active_goal_tasks:
                diverted_indexes.add(i)
            if i in diverted_indexes:
                continue
            if not link_monitor.ready(i):
                continue  # link down: hold the bot at its lane point
            if not mode_gate.ready(i):
                continue  # not in GUIDED: hold the lane, bot rides the aircraft
            # Self-healing: a UAV that has finished its own lane (or an area
            # it took over) takes the nearest leftover area of a lost/diverted
            # UAV straight away -- the first to finish gets the nearest one.
            # Nothing left: it holds where it finished (as before).
            if state.grid_path_array[i] >= int(
                num_lines[i]
            ) and not takeover_in_progress(i):
                if not claim_nearest_leftover_area(
                    i, b, num_lines[i], active_indexes, state.grid_path_array, num_lines
                ):
                    state.checkall_removed_grid_path_array_start_val[i] = 1
                    if takeover_search_done(
                        active_indexes, state.grid_path_array, num_lines, num_lines[i]
                    ):
                        state.landing_flag = True
                    continue
            bot_taking_over = taking_over(i, state.grid_path_array, num_lines)
            if bot_taking_over:
                goal_lat_lon = read_specific_line(
                    state.removed_grid_filename[i],
                    state.removed_grid_path_array_start_val[i],
                )
            else:
                goal_lat_lon = read_specific_line(
                    state.all_uav_csv_grid_array[i], state.grid_path_array[i]
                )
            x, y, isCurve = (
                goal_lat_lon[0][0],
                goal_lat_lon[0][1],
                goal_lat_lon[0][2],
            )
            goal = (x, y)
            current_goals[i] = goal
            # print(f"CSV goal for bot {i}: {goal}, bot pos: {b.x:.1f}, {b.y:.1f}, ratio: {goal[0]/b.x:.2f}")
            is_curve = str(isCurve).strip().lower() == "true"
            next_goal = None
            is_final = False
            try:
                if bot_taking_over:
                    next_index = state.removed_grid_path_array_start_val[i] + 1
                    is_final = next_index >= state.removed_grid_path_array[i][1]
                    if not is_final:
                        next_row = read_specific_line(
                            state.removed_grid_filename[i], next_index
                        )
                        next_goal = (next_row[0][0], next_row[0][1])
                else:
                    next_index = state.grid_path_array[i] + 1
                    is_final = next_index >= int(num_lines[i])
                    if not is_final:
                        next_row = read_specific_line(
                            state.all_uav_csv_grid_array[i], next_index
                        )
                        next_goal = (next_row[0][0], next_row[0][1])
            except Exception as e:
                print("[search] next point read failed", i, e)
            # If the bot has already arrived at `goal`, pacing it toward
            # that same point again pulls with ~zero magnitude and it goes
            # fully static -- and a static bot means a static pursuit
            # target (compute_lookahead_target is anchored on the bot's
            # own x/y/heading), which risks the real aircraft closing in
            # on a fixed point and orbiting it while a lead-cap hold keeps
            # the CSV index from advancing (see the [lead-cap] flight log
            # that surfaced this). Pacing toward next_goal instead keeps
            # the bot -- and therefore the pursuit target -- moving,
            # without touching grid_path_array[i] itself; that still only
            # advances once uav_reached_waypoint/the lead cap below allow
            # it.
            # Same box as uav_reached_waypoint below (3 on curve points, not
            # 15): a wider one turned the bot for the next curve sample before
            # it reached this one, so it parked short of the curve forever.
            already_at_goal = bot_at_waypoint(b, goal, 15, is_curve)
            pacing_target = (
                next_goal if (already_at_goal and next_goal is not None) else goal
            )
            if pacing_target is goal and not is_curve:
                # Straight lane leg: steer along the lane line, not at its end
                if bot_taking_over:
                    pacing_target = lane_follow_target(
                        b,
                        previous_point(
                            state.removed_grid_filename[i],
                            state.removed_grid_path_array_start_val[i],
                        ),
                        goal,
                    )
                else:
                    pacing_target = lane_follow_target(
                        b,
                        previous_point(
                            state.all_uav_csv_grid_array[i], state.grid_path_array[i]
                        ),
                        goal,
                    )
            dis, step_size = advance_bot_with_uav_pacing(
                i, b, pacing_target, label="search"
            )
            current_position = [b.x, b.y]
            dx = abs(goal[0] - current_position[0])
            dy = abs(goal[1] - current_position[1])
            reached_search_waypoint, uav_goal_distance = uav_reached_waypoint(
                i,
                b,
                goal,
                sim_radius=15,
                next_goal=next_goal,
                is_curve=is_curve,
                is_final=is_final,
            )
            if reached_search_waypoint:
                if config.BOT_SYNC_DEBUG:
                    print(
                        f"[waypoint-advance] label=search bot={i} "
                        f"index={state.grid_path_array[i]}->{state.grid_path_array[i] + 1} "
                        f"bot=({b.x:.2f},{b.y:.2f}) goal=({goal[0]:.2f},{goal[1]:.2f})"
                    )
                if uav_goal_distance is not None:
                    print(
                        f"[uav-flyby] bot {i}: switching search point at "
                        f"{uav_goal_distance:.1f} m"
                    )
                if (
                    state.grid_path_array[i] >= int(num_lines[i])
                    and not bot_taking_over
                ):
                    continue
                signed_lead = signed_uav_lead(i, b)
                uav_is_ahead = signed_lead is not None and signed_lead > 0
                if dis > config.UAV_MAX_VIRTUAL_LEAD_M and not uav_is_ahead:
                    # Real aircraft is too far BEHIND to commit to a new
                    # point yet -- hold the index here (the bot still
                    # tracks this same point; only advancing to the NEXT
                    # one is paused) so the lead can't keep growing
                    # unbounded the way it did with pacing alone. Never
                    # holds just because `dis` is large when the UAV is
                    # actually ahead -- that's not lagging, and holding
                    # for it would only stall the mission's own progress
                    # bookkeeping while the aircraft has already moved on.
                    if config.BOT_SYNC_DEBUG:
                        print(
                            f"[lead-cap] bot={i} holding at current search point -- "
                            f"dis={dis:.1f}m exceeds "
                            f"UAV_MAX_VIRTUAL_LEAD_M={config.UAV_MAX_VIRTUAL_LEAD_M:.0f}m"
                        )
                elif (
                    state.grid_path_array[i] >= int(num_lines[i])
                    and bot_taking_over
                ):
                    state.removed_grid_path_array_start_val[i] += 1
                    print(
                        "removed_grid_path_array_start_val",
                        state.removed_grid_path_array_start_val,
                    )

                else:
                    state.grid_path_array[i] += 1
                    print("grid_path_array", state.grid_path_array)
            # This tick completed the UAV's last point (own path, or its
            # redistributed segment): it gets no more gotos after this one.
            if bot_taking_over:
                finished_search = (
                    state.removed_grid_path_array_start_val[i]
                    >= state.removed_grid_path_array[i][1]
                )
            else:
                finished_search = state.grid_path_array[i] >= int(num_lines[i])
            if state.master_flag and finished_search:
                # Loiter on the last search point itself, not on a lookahead
                # point projected one loiter radius past it.
                tx, ty = goal
                state.uav_lookahead_points[i] = (tx, ty)
            elif state.master_flag:
                # Pursuit point: a fixed distance ahead of the bot along its
                # own heading, that the real UAV closes on -- never a point
                # that runs away from it, and never one that falls behind
                # it (see compute_lookahead_target's docstring above). Only
                # once the UAV has actually overtaken that anchor does the
                # target get pushed further out, by min_lead.
                lat_v, lon_v = (
                    state.vehicles[i].location.global_relative_frame.lat,
                    state.vehicles[i].location.global_relative_frame.lon,
                )
                rx, ry = locatePosition.geoToCart(
                    state.origin, config.END_DISTANCE, [lat_v, lon_v]
                )
                if is_final and already_at_goal:
                    # The bot sits on its LAST point and waits for the real
                    # UAV to fly through it (uav_reached_waypoint). A point
                    # ahead of a parked bot swings with its jittering heading
                    # and the UAV only orbits it, never arriving -- so the
                    # lane never finishes. Send the UAV to the point itself.
                    tx, ty = goal
                else:
                    distance = lookahead_distance_sim(i)
                    if distance is None:
                        # Loiter radius not known from the aircraft
                        # (uav/loiter.py): no new target this tick, the
                        # aircraft keeps the last one it was sent.
                        continue
                    tx, ty = compute_lookahead_target(
                        b.x,
                        b.y,
                        b.theta,
                        rx / 2,
                        ry / 2,
                        distance=distance,
                    )
                # Collision avoidance: nudge the target away from every
                # OTHER real UAV's live GPS position within range. This is
                # computed straight from telemetry (real_uav_avoidance_vector),
                # not from the simulated bots' own separation, so it stays
                # meaningful even once each aircraft's target is being paced
                # individually and the bots and their real aircraft are no
                # longer necessarily close together.
                avoid_x, avoid_y = real_uav_avoidance_vector(i)
                tx += avoid_x
                ty += avoid_y
                state.uav_lookahead_points[i] = (tx, ty)
            if state.master_flag and airborne.may_command(i):
                lat, lon = locatePosition.cartToGeo(
                    state.origin, config.END_DISTANCE, [tx * 2, ty * 2]
                )
                alt = heights.height_for(i)  # operator's, else its own held height
                if alt is not None:  # None: no telemetry at all, send nothing
                    point1 = LocationGlobalRelative(lat, lon, alt)
                    # The finishing tick's last point is never resent (the
                    # finished UAV gets no more gotos): force it past the
                    # rate limit, or the UAV orbits the previous look-ahead.
                    send_goto(state.vehicles[i], point1, force=finished_search)

        state.s.time_elapsed += 1
        if state.master_flag and gui is not None:
            gps_pts = live_gps_plot_points()
            gui.show_goals(current_goals)
            gui.show_planned_path(planned_paths_by_bot)
            gui.show_gps_positions(gps_pts)
            gui.show_lookahead(
                [state.uav_lookahead_points.get(k) for k in range(len(state.s.swarm))],
                gps_pts,
            )
            gui.update()

        if state.index == b"stop":
            state.search_flag = False
            state.foreground_mission_indexes = set()
            if state.master_flag and gui is not None:
                gui.close()
            break
