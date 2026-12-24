"""Legacy formation flows that predate the background task runner:
'guided_circle' (a standalone loiter-formation command -- distinct from
the automatic post-goal loiter tasks/runner.py starts once a goal task
completes), 'same' altitude, and 'loiter_point'/circle_formation. None of
these are preemptable via check_for_new_command except guided_circle,
matching the original exactly."""

import time

import locatePosition
from dronekit import LocationGlobalRelative
import swarm_tasks.controllers.potential_field as potf
from swarm_tasks.modules.dispersion import disp_field
from swarm_tasks.simulation import simulation as sim
from swarm_tasks.tasks import area_coverage as cvg

from medur_swarm import config, heights, state
from medur_swarm.utils import generate_points
from medur_swarm.uav import airborne, loiter, mode_gate
from medur_swarm.uav.goto import send_goto
from medur_swarm.uav.guidance import (
    _drive_vehicle_towards,
    advance_bot_with_uav_pacing,
    pursuit_target_with_avoidance,
)
from medur_swarm.communication.dispatch import (
    apply_pending_topology_command,
    check_for_new_command,
)
from medur_swarm.uav import topology
from medur_swarm.uav.telemetry import sync_bot_headings


def run_guided_circle_command(data):
    """'guided_circle' standalone formation command. Reads
    state.goal_latlon/guided_circle_radius/guided_circle_direction, which
    are only ever set as a side effect of a 'goal' command (see
    tasks/goal.py) -- exactly the same implicit reliance on whatever the
    last 'goal' dispatch parsed that the original single-file script had
    via its shared flat scope. Sending 'guided_circle' with no prior
    'goal' in the same process raises, same as the original (there
    `goal_latlon` etc. would simply be undefined names)."""
    if not (state.guided_circle_flag or data == b"guided_circle"):
        return
    goal_latlon = state.goal_latlon
    guided_circle_direction = state.guided_circle_direction
    # The ring is the aircraft's own WP_LOITER_RAD (largest of the swarm, so
    # every aircraft's orbit fits it), not the radius typed in the GCS.
    guided_circle_radius = loiter.largest_radius_m(range(len(state.vehicles)))
    if guided_circle_radius is None:
        print(
            "[guided-circle formation] WP_LOITER_RAD not known for every UAV "
            "-- not started"
        )
        state.guided_circle_flag = False
        return
    multiple_goals_latlon = generate_points(
        float(goal_latlon[-1][0]),
        float(goal_latlon[-1][1]),
        16,
        int(guided_circle_radius),
        int(guided_circle_direction),
    )
    print("multiple_goals_latlon", multiple_goals_latlon)
    multiple_goals = []
    for m in multiple_goals_latlon:
        x, y = locatePosition.geoToCart(state.origin, config.END_DISTANCE, m)
        multiple_goals.append((x / 2, y / 2))
    print("multiple_goals", multiple_goals)
    # UAVs this formation started with (by sys_id): a UAV added meanwhile stays idle
    member_ids = topology.members()
    for b in state.s.swarm:
        ind = [0] * state.num_bots
        my_seq = state.last_seq
        # ind is indexed by swarm position: keep it on the same UAVs
        # while UAVs are added/removed.
        with topology.tracking((ind, 0)):
            while 1:
                if state.guided_circle_formation_flag:
                    state.guided_circle_formation_flag = False
                    state.guided_circle_flag = False
                    break
                time.sleep(config.SLEEP_TIMES.get(state.num_bots))
                check_for_new_command(my_seq)
                for i, b in enumerate(state.s.swarm):
                    if not topology.is_member(i, member_ids):
                        continue
                    if not mode_gate.ready(i):
                        continue  # not in GUIDED: bot rides the aircraft
                    current_position = [b.x, b.y]
                    goal = multiple_goals[ind[i]]
                    advance_bot_with_uav_pacing(
                        i, b, goal, label="guided_circle_formation"
                    )
                    dx = abs(goal[0] - current_position[0])
                    dy = abs(goal[1] - current_position[1])
                    state.circle_formation_table[i] = 1
                    # This is an intentional circular formation, not a finite
                    # fly-by route. Advance its virtual circle points locally.
                    if dx <= 5 and dy <= 5:
                        ind[i] += 1
                        print("inddddddd", ind)
                        if ind[i] == len(multiple_goals):
                            ind[i] = 0
                    # Pursuit point ahead of the bot's own heading, corrected
                    # for real UAV-to-UAV separation -- same guidance
                    # goal/search/split use, instead of the bot's raw position.
                    _drive_vehicle_towards(i, b, pursuit_target_with_avoidance(i, b))

                if state.index == b"stop":
                    state.guided_circle_formation_flag = True
                    break


def run_same_altitude_command(data):
    """'same' command: every UAV to one shared height -- height ONLY.

    Running commands already use state.same_height while same_alt_flag is set,
    so they carry on untouched; the altitude-only command is sent to every UAV
    (see tasks/altitude.py) so ArduPlane really flies it. No position is sent.

    (It used to send UAV 1 to its bot's position and then raise NameError on
    the next line -- `alt`/`alt_count` were never defined -- so the command
    never completed.) Returns True when it handled the command."""
    if not data.startswith(b"same"):
        return False
    print("msg", data)
    decoded_index = data.decode("utf-8")  # Assuming utf-8 encoding, adjust if needed
    data1, height = decoded_index.split(",")
    heights.set_same(int(height))
    print(f"[same] every UAV -> {state.same_height:g} m")
    if state.master_flag:
        from medur_swarm.tasks.altitude import request_altitude_change

        request_altitude_change(
            [(i, state.same_height) for i in range(len(state.vehicles))]
        )
    return True


def run_loiter_point_command(data):
    """'loiter_point'/circle_formation command. Not preemptable via
    check_for_new_command -- matches the original exactly (that
    mechanism was never wired into this block)."""
    if not (data.startswith(b"loiter_point") or state.circle_formation_flag):
        return
    decoded_index = data.decode("utf-8")  # Assuming utf-8 encoding, adjust if needed
    f, base_lat, base_lon, radius, circle_direction = decoded_index.split(",")
    print("f,loiter_radius ", f, base_lat, base_lon, radius, circle_direction)

    if state.master_flag:
        state.uav_home_pos = []
        state.index = "data"
        for vehicle in state.vehicles:
            lat = vehicle.location.global_relative_frame.lat
            lon = vehicle.location.global_relative_frame.lon
            x, y = locatePosition.geoToCart(
                state.origin, config.END_DISTANCE, [lat, lon]
            )
            state.uav_home_pos.append((x / 2, y / 2))
        print("uav_home_pos", state.uav_home_pos)
        state.s = sim.Simulation(
            state.uav_home_pos, num_bots=len(state.pos_array), env_name=state.file_name
        )
        sync_bot_headings()  # bots start along their UAV's heading

    state.index = "data"

    # Generate 8 points in a circular formation with the given radius
    # around the given point.
    multiple_goals_latlon = generate_points(
        float(base_lat), float(base_lon), 16, int(radius), int(circle_direction)
    )
    print("multiple_goals_latlon", multiple_goals_latlon)
    multiple_goals = []
    for m in multiple_goals_latlon:
        x, y = locatePosition.geoToCart(state.origin, config.END_DISTANCE, m)
        multiple_goals.append((x / 2, y / 2))
    print("multiple_goals", multiple_goals)
    member_ids = topology.members()  # same as guided_circle above
    for b in state.s.swarm:
        print("circle_formation_table", state.circle_formation_table)
        ind = [0] * state.num_bots
        step = 1
        with topology.tracking((ind, 0)):  # same as guided_circle above
            while 1:
                if state.start_flag:
                    break
                time.sleep(config.SLEEP_TIMES.get(state.num_bots))
                apply_pending_topology_command()
                for i, b in enumerate(state.s.swarm):
                    if not topology.is_member(i, member_ids):
                        continue
                    if not mode_gate.ready(i):
                        continue  # not in GUIDED: bot rides the aircraft
                    current_position = [b.x, b.y]
                    goal = multiple_goals[ind[i]]
                    if state.circle_formation_table[i] == 0:
                        lat = state.vehicles[i].location.global_relative_frame.lat
                        lon = state.vehicles[i].location.global_relative_frame.lon
                        x, y = locatePosition.geoToCart(
                            state.origin, config.END_DISTANCE, [lat, lon]
                        )
                        plane_points = [x / 2, y / 2]
                        advance_bot_with_uav_pacing(i, b, goal, label="loiter_point")
                        dx = abs(goal[0] - current_position[0])
                        dy = abs(goal[1] - current_position[1])
                        if state.master_flag:
                            current_position = [b.x * 2, b.y * 2]
                            lat, lon = locatePosition.cartToGeo(
                                state.origin, config.END_DISTANCE, current_position
                            )
                            if step <= len(state.vehicles):
                                step += 1
                                print("!!!!!!!!!!")
                                if airborne.may_command(i):  # see uav/airborne.py
                                    alt = heights.height_for(i)
                                    if alt is not None:
                                        point1 = LocationGlobalRelative(
                                            float(base_lat), float(base_lon), alt
                                        )
                                        # One-shot (not resent next tick), so
                                        # never rate-limited away: uav/goto.py.
                                        send_goto(state.vehicles[i], point1, force=True)
                            if step == 100:
                                if airborne.may_command(i):  # see uav/airborne.py
                                    alt = heights.height_for(i)
                                    if alt is not None:
                                        point1 = LocationGlobalRelative(
                                            float(base_lat), float(base_lon), alt
                                        )
                                        # One-shot (not resent next tick), so
                                        # never rate-limited away: uav/goto.py.
                                        send_goto(state.vehicles[i], point1, force=True)
                            target_alt = heights.commanded(i)
                            if step != 100 and target_alt is not None:
                                current_altitude = state.vehicles[
                                    i
                                ].location.global_relative_frame.alt
                                distance = locatePosition.distance_bearing(
                                    state.vehicles[
                                        i
                                    ].location.global_relative_frame.lat,
                                    state.vehicles[
                                        i
                                    ].location.global_relative_frame.lon,
                                    float(base_lat),
                                    float(base_lon),
                                )
                                if (
                                    target_alt - 5
                                ) <= current_altitude <= (
                                    target_alt + 5
                                ) and distance < 150:
                                    state.uav_home_pos = []
                                    step = 100
                                    for vehicle in state.vehicles:
                                        lat = vehicle.location.global_relative_frame.lat
                                        lon = vehicle.location.global_relative_frame.lon
                                        x, y = locatePosition.geoToCart(
                                            state.origin,
                                            config.END_DISTANCE,
                                            [lat, lon],
                                        )
                                        state.uav_home_pos.append((x / 2, y / 2))
                                    state.s = sim.Simulation(
                                        state.uav_home_pos,
                                        num_bots=len(state.pos_array),
                                        env_name=state.file_name,
                                    )
                                    sync_bot_headings()  # along their UAV's heading
                        if i < len(state.robots):
                            state.robots[i] = (x / 2, y / 2)
                        msg = ",".join(
                            [f"{robot[0]},{robot[1]}" for robot in state.robots]
                        )
                        if dx < 50 and dy < 50:
                            # Paced like search: bot held UAV_BOT_GAP_M ahead.
                            advance_bot_with_uav_pacing(i, b, goal, label="loiter_ring")
                            dx = abs(goal[0] - current_position[0])
                            dy = abs(goal[1] - current_position[1])
                            state.circle_formation_table[i] = 1
                            if dx <= 50 and dy <= 50:
                                ind[i] += 1
                                if ind[i] == len(multiple_goals):
                                    ind[i] = 0

                            # Pursuit point ahead of the bot's own heading,
                            # corrected for real UAV-to-UAV separation -- same
                            # guidance goal/search/split use, instead of the
                            # bot's raw position.
                            _drive_vehicle_towards(
                                i, b, pursuit_target_with_avoidance(i, b)
                            )

                        else:
                            continue

                    if state.circle_formation_table[i] == 1:
                        # Paced like search: bot held UAV_BOT_GAP_M ahead.
                        advance_bot_with_uav_pacing(i, b, goal, label="loiter_ring")
                        dx = abs(goal[0] - current_position[0])
                        dy = abs(goal[1] - current_position[1])
                        state.circle_formation_table[i] = 1
                        if dx <= 10 and dy <= 10:
                            ind[i] += 1
                            print("index", ind)
                            if ind[i] == len(multiple_goals):
                                ind[i] = 0

                        # Pursuit point ahead of the bot's own heading,
                        # corrected for real UAV-to-UAV separation -- same
                        # guidance goal/search/split use, instead of the
                        # bot's raw position.
                        _drive_vehicle_towards(
                            i, b, pursuit_target_with_avoidance(i, b)
                        )

                    else:
                        continue

                if state.index == b"stop":
                    state.start_flag = False
                    state.circle_formation_flag = False
                    break
