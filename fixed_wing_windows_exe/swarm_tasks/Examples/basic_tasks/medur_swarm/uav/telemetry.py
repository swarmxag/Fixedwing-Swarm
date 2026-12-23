"""Keeping the simulated swarm's (x, y) positions honest against each
aircraft's live GPS fix, and reporting the sim-vs-real mismatch."""

import time

import locatePosition

from medur_swarm import config, state
from math import isfinite, radians


def compass_to_math_rad(heading_deg):
    """
    Converts a compass heading (degrees, 0=N, clockwise)
    to a standard math angle (radians, 0=+x axis, counter-clockwise).
    """
    math_deg = (90 - heading_deg) % 360
    return radians(math_deg)


def uav_theta(i):
    """Vehicle i's live compass heading as a bot theta (sim frame: +x east,
    +y north, as geoToCart builds it), or None while the vehicle reports no
    heading -- the bot then keeps the theta it has."""
    try:
        heading = state.vehicles[i].heading
        if heading is None:
            return None
        heading = float(heading)
    except Exception:
        return None
    if not isfinite(heading):
        return None
    return compass_to_math_rad(heading)


def sync_bot_heading(i):
    """Point bot i along its UAV's live heading. Call it wherever the bot is
    put on its UAV's position, so it starts where the aircraft is pointing --
    the bot turns no faster than the aircraft (guidance.bank_limited_heading),
    so a stale heading would cost a needless turn of both."""
    if state.s is None or i >= len(state.s.swarm) or i >= len(state.vehicles):
        return
    theta = uav_theta(i)
    if theta is not None:
        state.s.swarm[i].theta = theta


def sync_bot_headings():
    """sync_bot_heading for every bot -- after the simulation is rebuilt from
    the UAVs' live GPS (new bots start at theta 0)."""
    if state.s is None:
        return
    for i in range(min(len(state.s.swarm), len(state.vehicles))):
        sync_bot_heading(i)


def _resync_bot_position(i, force=False):
    """Nudge s.swarm[i].x/y (and robots[i]) toward vehicle i's live GPS.

    Runs at most once every GPS_RESYNC_INTERVAL seconds per bot (unless
    force=True) so real telemetry only ever *corrects* the swarm simulation
    periodically -- the potential-field motion (Bot.step()/move(), driven
    every fast tick by _goal_task_runner) is what actually moves the bots
    according to swarm logic in between. Resyncing on every tick instead of
    periodically would overwrite that motion before it ever accumulates,
    which defeats the swarm logic entirely.

    Only ever call this for an index from the thread that currently owns
    that bot's position (either _goal_task_runner, for indices it is
    actively driving via active_goal_tasks, or the main dispatch loop, for
    everything else). Bot.step()/move() do an unsynchronized read-then-write
    of self.x/self.y, so writing to the same index from two threads at once
    races it -- whichever write lands last silently wins, which either
    discards the GPS correction or discards an in-flight simulated step.
    """
    if (
        state.origin is None
        or i >= len(state.vehicles)
        or i >= len(state.s.swarm)
        or i >= len(state.robots)
    ):
        return
    now = time.time()
    if (
        not force
        and (now - state.last_gps_resync.get(i, 0)) < config.GPS_RESYNC_INTERVAL
    ):
        return
    try:
        lat = state.vehicles[i].location.global_relative_frame.lat
        lon = state.vehicles[i].location.global_relative_frame.lon
        if lat is None or lon is None:
            return
        x, y = locatePosition.geoToCart(state.origin, config.END_DISTANCE, [lat, lon])
        state.s.swarm[i].x = x / 2
        state.s.swarm[i].y = y / 2
        sync_bot_heading(i)  # and its heading, not only x/y
        state.robots[i] = (x / 2, y / 2)
        state.last_gps_resync[i] = now
    except Exception as e:
        print("[position-sync] failed for vehicle", i, e)


def reanchor(i, why=""):
    """Move bot i onto its aircraft and drop everything derived from where
    the bot used to be, so a mission continues from the real position.

    The three dicts cleared here are all keyed on a bot position that no
    longer exists:
      * bot_step_last_time -- its dt would make the next groundspeed step
        cover the whole hold at once (see guidance._groundspeed_step_size);
      * uav_lookahead_points -- _drive_vehicle_towards falls back to this
        target when it cannot build a new one, which would re-send a point
        computed for the old position;
      * goal_min_distance -- the closest-approach latch measured against the
        old track.

    Same ownership rule as _resync_bot_position: only call this from the
    thread that owns bot i's position right now.
    """
    _resync_bot_position(i, force=True)  # position AND heading
    state.bot_step_last_time.pop(i, None)
    state.uav_lookahead_points.pop(i, None)
    state.goal_min_distance.pop(i, None)
    uav = state.pos_array[i] if i < len(state.pos_array) else i
    print(
        "[sync] UAV %s bot moved to the aircraft's position%s"
        % (uav, " (%s)" % why if why else "")
    )


def bot_gap_m(i):
    """Metres between bot i and its aircraft, or None when it cannot be
    measured (no origin, no fix, no simulation yet)."""
    if state.origin is None or state.s is None or i >= len(state.s.swarm):
        return None
    if i >= len(state.vehicles):
        return None
    gap = print_sim_vs_real_latlon_with_bot(state.s.swarm[i], i)
    if gap is None or not isfinite(gap):
        return None
    return gap


def sync_swarm_with_telemetry():
    """Put every bot back on its aircraft's live GPS when a command arrives.

    The potential-field collision avoidance in utils/robot.py only ever
    moves s.swarm[i].x/y by dead-reckoned steps (Bot.step()); it never reads
    real telemetry. Without this resync the simulated position drifts away
    from where the aircraft actually is, so collision checks stop reflecting
    reality. Called once per dispatched command (main.py) and once per
    concurrently handled command (communication/dispatch.py).

    Bots with an active_goal_tasks entry used to be skipped here, on the
    grounds that _goal_task_runner owned them -- but that runner never
    resynced them either, so a bot that drifted away from its aircraft (most
    of all one given a task while its aircraft was not in GUIDED, where every
    simple_goto is rejected and the bot walks off alone) was never corrected
    by anything. The aircraft was then sent to a target built around a bot
    hundreds of metres from it, and smooth_bot_avoidance -- which reads only
    s.swarm -- was separating phantom positions. Both are fixed by bringing
    the bots back to the truth whenever a command is given.

    A bot still holding the healthy UAV_BOT_GAP_M lead is already in sync, and
    snapping it back would throw away correct mission progress for a UAV this
    command may not even select, so only a bot further than
    config.COMMAND_RESYNC_TOLERANCE_M is moved (0 = move every bot).

    Thread safety: the whole pass holds active_goal_tasks_lock, which
    _goal_task_runner also holds across its entire drive tick -- that is what
    makes writing to a bot the runner is driving safe here, and is why the
    lock is held for the loop rather than just to read the task keys.
    """
    if state.origin is None or state.s is None:
        return
    tolerance = float(getattr(config, "COMMAND_RESYNC_TOLERANCE_M", 0.0))
    count = min(len(state.vehicles), len(state.s.swarm), len(state.robots))
    with state.active_goal_tasks_lock:
        busy = set(state.active_goal_tasks.keys())
        for i in range(count):
            if i not in busy:
                # Idle bots have no swarm-logic motion in progress to protect,
                # so always take the freshest GPS fix when a new command starts.
                _resync_bot_position(i, force=True)
                continue
            if tolerance <= 0:
                reanchor(i, "command")
                continue
            gap = bot_gap_m(i)
            if gap is not None and gap > tolerance:
                reanchor(i, "command, bot was %.0f m away" % gap)


def sync_idle_bots_with_telemetry():
    """Keep every idle bot on its UAV's live GPS, at most every
    GPS_RESYNC_INTERVAL seconds per bot.

    A UAV can move without any swarm command: after takeoff the server sends
    it to its first guided point and it circles there. Its bot used to stay at
    home until the next command, so the display was wrong and the other bots'
    avoidance steered around an empty home position instead of the real
    aircraft. Only called from main.py while it waits for a command (no
    foreground mission then); bots with a background task are skipped, the
    task runner owns and resyncs those."""
    if state.origin is None or state.s is None:
        return
    with state.active_goal_tasks_lock:
        busy = set(state.active_goal_tasks.keys())
    count = min(len(state.vehicles), len(state.s.swarm), len(state.robots))
    for i in range(count):
        if i not in busy:
            _resync_bot_position(i)


def live_gps_plot_points():
    """Read every vehicle's current GPS fix, fresh, purely for plotting.

    Unlike _resync_bot_position this is read-only (never touches
    s.swarm[i].x/y) and is not throttled by GPS_RESYNC_INTERVAL, so the GPS
    overlay on the sim plot moves in real time even between the periodic
    simulation-state corrections. Returns a list aligned with s.swarm, with
    None for any bot whose fix isn't available yet.
    """
    points = [None] * len(state.vehicles)
    if state.origin is None:
        return points
    for i in range(len(state.vehicles)):
        try:
            lat = state.vehicles[i].location.global_relative_frame.lat
            lon = state.vehicles[i].location.global_relative_frame.lon
            if lat is None or lon is None:
                continue
            x, y = locatePosition.geoToCart(
                state.origin, config.END_DISTANCE, [lat, lon]
            )
            points[i] = (x / 2, y / 2)
        except Exception:
            pass
    return points


def print_sim_vs_real_latlon(indexes, label=""):
    """For each bot index, print the simulated position converted to
    lat/lon, the vehicle's real dronekit lat/lon, and the difference
    between them -- so a mismatch between where the sim thinks a bot is and
    where the real aircraft actually is (the thing that can cause a real
    UAV to circle/orbit near a goal that the sim has already smoothly
    reached) is directly visible and quantified, not just visually implied
    by the plot overlay.
    """
    if state.origin is None:
        return
    for i in indexes:
        if i >= len(state.vehicles) or i >= len(state.s.swarm):
            continue
        try:
            sim_lat, sim_lon = locatePosition.cartToGeo(
                state.origin,
                config.END_DISTANCE,
                [state.s.swarm[i].x * 2, state.s.swarm[i].y * 2],
            )
            real_lat = state.vehicles[i].location.global_relative_frame.lat
            real_lon = state.vehicles[i].location.global_relative_frame.lon
            if real_lat is None or real_lon is None:
                continue
            distance = locatePosition.distance_bearing(
                real_lat, real_lon, sim_lat, sim_lon
            )
            # print(
            # 	f"[latlon-mismatch]{(' ' + label) if label else ''} UAV {pos_array[i]}: "
            # 	f"sim=({sim_lat:.7f},{sim_lon:.7f}) real=({real_lat:.7f},{real_lon:.7f}) "
            # 	f"diff=({distance:.2f} m)"
            # )
        except Exception as e:
            print("[latlon-mismatch] failed for vehicle", i, e)
    return distance


def print_sim_vs_real_latlon_with_bot(b, i, label=""):
    """For each bot index, print the simulated position converted to
    lat/lon, the vehicle's real dronekit lat/lon, and the difference
    between them -- so a mismatch between where the sim thinks a bot is and
    where the real aircraft actually is (the thing that can cause a real
    UAV to circle/orbit near a goal that the sim has already smoothly
    reached) is directly visible and quantified, not just visually implied
    by the plot overlay.
    """
    if state.origin is None:
        return 0
    try:
        sim_lat, sim_lon = locatePosition.cartToGeo(
            state.origin, config.END_DISTANCE, [b.x * 2, b.y * 2]
        )
        real_lat = state.vehicles[i].location.global_relative_frame.lat
        real_lon = state.vehicles[i].location.global_relative_frame.lon

        distance = locatePosition.distance_bearing(real_lat, real_lon, sim_lat, sim_lon)

    except Exception as e:
        print("[latlon-mismatch] failed for vehicle", i, e)
        return float("inf")
    return distance


def uav_distance_to_goal(i, goal):
    """Return live UAV-to-goal distance in metres, or None without telemetry."""
    if not state.master_flag or i >= len(state.vehicles) or state.origin is None:
        return None
    try:
        goal_lat, goal_lon = locatePosition.cartToGeo(
            state.origin, config.END_DISTANCE, [goal[0] * 2, goal[1] * 2]
        )
        frame = state.vehicles[i].location.global_relative_frame
        if frame.lat is None or frame.lon is None:
            return None
        return locatePosition.distance_bearing(frame.lat, frame.lon, goal_lat, goal_lon)
    except Exception as e:
        print("[uav-flyby] distance unavailable for vehicle", i, e)
        return None
