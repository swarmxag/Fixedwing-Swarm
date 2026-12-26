"""Turning a bot's simulated position into a real fixed-wing GUIDED target:
virtual-leader pacing bounded by real UAV lead distance, forward look-ahead
along a Bezier curve or straight leg so the aircraft always has a line to
track, and the bot-reaches-waypoint/real-UAV-confirms-final-point handoff
rule that replaced the original "freeze until the real UAV arrives" design
(which a wide-turning fixed-wing could never satisfy).
"""

import math
import time

from dronekit import LocationGlobalRelative

import locatePosition
from swarm_tasks.controllers.command import Cmd
from swarm_tasks.modules.dispersion import disp_field
from swarm_tasks.tasks import area_coverage as cvg

from medur_swarm import config, heights, state
from medur_swarm.utils import read_specific_line
from medur_swarm.uav import airborne, loiter
from medur_swarm.uav.goto import send_goto
from medur_swarm.uav.telemetry import (
    live_gps_plot_points,
    print_sim_vs_real_latlon_with_bot,
    uav_distance_to_goal,
)


def lookahead_point(x, y, theta, distance=10):
    lx = x + distance * math.cos(theta)
    ly = y + distance * math.sin(theta)
    return (lx, ly)


def compute_lookahead_target(x, y, theta, rx, ry, distance, min_lead=None):
    """The point handed to the real vehicle: a fixed point on the bot's
    heading line, `distance` ahead of the bot, that the vehicle closes on
    -- never a point that runs away from it, and never one that falls
    behind it. Canonical pursuit-point guidance, shared by goal, search,
    and split (via tasks/runner.py and each mission module).

    x, y, theta -- bot pose (sim frame)
    rx, ry      -- vehicle's live position (sim frame, same units as x, y)
    distance    -- lookahead distance ahead of the BOT, sim units
    min_lead    -- once the vehicle has passed the bot-anchored target,
                   how far ahead of the vehicle to keep it instead.
                   Defaults to half distance.

    along is the vehicle's signed progress along the bot's heading: >0
    means it has already passed the bot going that way. Anchoring the
    target to that progress (target_along = along + distance) is what
    misbehaves once the vehicle gets ahead -- the target then advances by
    exactly as much as the vehicle does, so the vehicle chases a carrot it
    can never reach and keeps building lead on the bot. Behind, the same
    formula is self-stabilising (the gap grows, giving a far target and a
    gentle straight-line pursuit), which is why only the "ahead" case
    shows the problem.

    So along is used here purely as a floor, not as the anchor: the
    target normally sits at a FIXED distance ahead of the bot, so a
    vehicle that is ahead actually closes on it and bleeds off its lead.
    Only when the vehicle has genuinely overflown that point does the
    target get pushed out, and then just by min_lead -- far enough to
    avoid commanding a reversal a fixed-wing can't fly.
    """
    if min_lead is None:
        min_lead = distance * 0.5

    # Signed distance of vehicle along the bot's current heading
    along = (rx - x) * math.cos(theta) + (ry - y) * math.sin(theta)

    target_along = max(distance, along + min_lead)

    return lookahead_point(x, y, theta, target_along)


def lookahead_distance_m(i):
    """How far ahead of the BOT the UAV's waypoint sits, in metres:
    config.UAV_LOOKAHEAD_M, or this UAV's live WP_LOITER_RAD plus
    UAV_LOOKAHEAD_RADIUS_MARGIN_M when unset, so the target stays well outside
    the circle ArduPlane would orbit it at. None when unset and the aircraft's
    radius is not known (see uav/loiter.py): no target is made then."""
    if config.UAV_LOOKAHEAD_M:
        return config.UAV_LOOKAHEAD_M
    radius = _uav_loiter_radius_m(i)
    if radius is None:
        return None
    return radius + config.UAV_LOOKAHEAD_RADIUS_MARGIN_M


def lookahead_distance_sim(i):
    """lookahead_distance_m in sim units (half-scale), or None. Was passed the
    metres value state._loiter_radius directly, which put the waypoint twice as
    far ahead as intended -- and at the fleet-max radius read once at connect."""
    distance = lookahead_distance_m(i)
    return None if distance is None else distance / 2.0


def real_uav_avoidance_vector(i):
    """Push UAV i's guidance target away from every OTHER connected UAV's
    live GPS position within UAV_COLLISION_AVOID_RADIUS_M metres.

    Computed entirely from real telemetry (live_gps_plot_points), never
    from the simulated bots' own positions -- so it keeps meaning even
    after a bot and its real aircraft have drifted apart, and it reacts
    to where every other aircraft in the fleet *actually* is, not where
    its own bot's dead-reckoned twin thinks it is. Meant to be added
    directly onto a guidance target that is already in sim-frame (x, y)
    units, e.g. the point compute_lookahead_target/curve_guidance_position
    produces, before it's converted back to lat/lon for simple_goto.

    Returns (0.0, 0.0) if this UAV (or any given neighbor) has no live GPS
    fix yet, or if nothing is within range.
    """
    positions = live_gps_plot_points()
    if i >= len(positions) or positions[i] is None:
        return (0.0, 0.0)
    my_x, my_y = positions[i]
    push_x = push_y = 0.0
    for j, pos in enumerate(positions):
        if j == i or pos is None:
            continue
        dx = my_x - pos[0]
        dy = my_y - pos[1]
        dist_m = 2.0 * math.hypot(dx, dy)  # sim units are half-scale
        if dist_m <= 0 or dist_m >= config.UAV_COLLISION_AVOID_RADIUS_M:
            continue
        # Linear falloff: full push at zero separation, none at the radius.
        weight = (
            config.UAV_COLLISION_AVOID_RADIUS_M - dist_m
        ) / config.UAV_COLLISION_AVOID_RADIUS_M
        norm = math.hypot(dx, dy) or 1.0
        push_x += (dx / norm) * weight
        push_y += (dy / norm) * weight
    return (
        push_x * config.UAV_COLLISION_AVOID_GAIN,
        push_y * config.UAV_COLLISION_AVOID_GAIN,
    )


def pursuit_target_with_avoidance(i, b, distance=700):
    """Convenience wrapper combining compute_lookahead_target and
    real_uav_avoidance_vector: the pursuit point ahead of the bot's own
    heading (see compute_lookahead_target), corrected by every other real
    UAV's live separation (see real_uav_avoidance_vector). Returns a
    sim-frame (x, y) suitable to pass straight into
    _drive_vehicle_towards(i, b, guidance_position=...).

    Returns None (the caller then holds the last target it sent) if this UAV
    has no live GPS fix to pursuit-anchor against, or its loiter radius -- and
    so the look-ahead distance -- is not known.
    """
    if not state.master_flag or i >= len(state.vehicles):
        return None
    distance = lookahead_distance_sim(i)
    if distance is None:
        return None
    try:
        lat_v = state.vehicles[i].location.global_relative_frame.lat
        lon_v = state.vehicles[i].location.global_relative_frame.lon
        if lat_v is None or lon_v is None:
            return None
        rx, ry = locatePosition.geoToCart(
            state.origin, config.END_DISTANCE, [lat_v, lon_v]
        )
    except Exception as e:
        print("[pursuit-target] telemetry unavailable for vehicle", i, e)
        return None
    tx, ty = compute_lookahead_target(
        b.x, b.y, b.theta, rx / 2, ry / 2, distance=distance
    )
    # Same collision avoidance search and split add to their own targets.
    avoid_x, avoid_y = real_uav_avoidance_vector(i)
    return (tx + avoid_x, ty + avoid_y)


def signed_uav_lead(i, b):
    """Signed distance (metres) of the real UAV along the bot's own
    heading: positive means the UAV is already AHEAD of the bot, negative
    means it's behind.

    _pacing_step_size only sees the undirected `dis` -- how far apart they
    are, not which one is ahead -- so it slows the bot down whenever
    separation is large, whether the UAV is behind (correct: let the bot
    ease off so the aircraft can catch up) or ahead (wrong: slowing the
    bot down here just freezes its own CSV/waypoint progress while the
    real aircraft has already flown past, instead of letting the bot keep
    moving so the mission actually advances). This is what lets
    advance_bot_with_uav_pacing tell the two cases apart.

    Returns None if there's no live telemetry to compute it from --
    callers fall back to the undirected ramp in that case, exactly as
    before this existed.
    """
    if not state.master_flag or i >= len(state.vehicles):
        return None
    try:
        lat = state.vehicles[i].location.global_relative_frame.lat
        lon = state.vehicles[i].location.global_relative_frame.lon
        if lat is None or lon is None:
            return None
        rx, ry = locatePosition.geoToCart(state.origin, config.END_DISTANCE, [lat, lon])
    except Exception as e:
        print("[pacing] telemetry unavailable for vehicle", i, e)
        return None
    rx, ry = rx / 2, ry / 2  # sim units are half-scale
    # Project the UAV's sim-frame offset from the bot onto the bot's own
    # heading vector (cos theta, sin theta) -- this is the same signed
    # "along-heading" projection compute_lookahead_target uses, just
    # anchored on the bot instead of the lookahead target. >0 = UAV is
    # further along the bot's heading than the bot itself (ahead); <0 =
    # behind. Purely lateral separation (e.g. mid-turn) projects near zero
    # either way, which is what keeps a wide turn from being misread as lead.
    along_sim = (rx - b.x) * math.cos(b.theta) + (ry - b.y) * math.sin(b.theta)
    return 2.0 * along_sim  # sim units -> metres


def _pacing_step_size(dis):
    """Step size as a smooth ramp of UAV--bot separation, not a hard
    threshold. A single cutoff at UAV_FOLLOW_WINDOW_M chatters: ordinary
    noise in `dis` (GPS jitter, the bot's own speed feeding back into
    separation) straddling that one point flips step_size between
    UAV_MAX_VIRTUAL_STEP and UAV_MIN_VIRTUAL_STEP almost every tick --
    confirmed directly in flight logs. Ramping over UAV_FOLLOW_RAMP_M
    instead means a few metres of noise only nudges step_size by a
    proportional sliver, never a full swing.
    """
    # [lower, upper] is the ramp band, centred on UAV_FOLLOW_WINDOW_M and
    # UAV_FOLLOW_RAMP_M wide -- separation inside this band is what actually
    # interpolates; below/above it the step size is pinned to one extreme.
    half_ramp = config.UAV_FOLLOW_RAMP_M / 2
    lower = config.UAV_FOLLOW_WINDOW_M - half_ramp
    upper = config.UAV_FOLLOW_WINDOW_M + half_ramp
    if dis <= lower:
        return config.UAV_MAX_VIRTUAL_STEP  # normal: full pace, no lag
    if dis >= upper:
        return config.UAV_MIN_VIRTUAL_STEP  # over-lead: crawl, never freeze
    # Linear interpolation: t goes 0 -> 1 as dis crosses lower -> upper, so
    # step_size slides smoothly from the max pace down to the crawl floor
    # instead of snapping between the two (see docstring for why a snap
    # chatters in practice).
    t = (dis - lower) / (upper - lower)
    return config.UAV_MAX_VIRTUAL_STEP - t * (
        config.UAV_MAX_VIRTUAL_STEP - config.UAV_MIN_VIRTUAL_STEP
    )


def _groundspeed_step_size(i, b, cmd):
    """step_size that makes the bot cover exactly the ground the real
    aircraft covered since this bot's previous tick.

    bot.move() advances the bot by min(cmd.speed, bot.max_speed) * step_size
    sim units (utils/robot.py), so to travel `distance_sim` this tick:

        step_size = distance_sim / min(cmd.speed, bot.max_speed)

    with distance_sim = groundspeed * dt / 2 (metres -> half-scale sim units).

    The point is that the bot's speed becomes a physical quantity tied to the
    aircraft rather than a side effect of the runner loop's tick rate -- so
    the bot/UAV lead stays constant no matter how slow or fast the loop runs,
    which is what both the old distance brake (freezing) and its removal
    (overrun, aircraft loitering on a target the bot hadn't left yet) were
    failing to achieve.

    Returns None when it can't be computed -- no telemetry, no groundspeed,
    the bot's first tick (no dt yet), or a command with no magnitude to
    scale -- and the caller falls back to the fixed step.
    """
    if not config.GROUNDSPEED_PACING or not state.master_flag:
        return None
    if i >= len(state.vehicles):
        return None
    try:
        groundspeed = float(state.vehicles[i].groundspeed)
    except Exception as e:
        print("[pacing] groundspeed unavailable for vehicle", i, e)
        return None
    if groundspeed <= 0:
        return None

    now = time.monotonic()
    last = state.bot_step_last_time.get(i)
    state.bot_step_last_time[i] = now
    if last is None:
        return None  # first tick for this bot -- nothing to measure dt against
    dt = now - last
    if dt <= 0:
        return None
    # One stalled tick must not teleport the bot forward.
    dt = min(dt, config.BOT_STEP_MAX_DT_S)

    magnitude = min(cmd.speed, b.max_speed)
    if magnitude <= 1e-6:
        return None  # no field magnitude to scale; bot isn't going anywhere
    return (groundspeed * dt / 2.0) / magnitude


def smooth_bot_avoidance(i, b, goal):
    """Bot-to-bot avoidance that steers bots AROUND each other.

    disp_field (radial 150/r) pushes straight apart, while the goal pull is a
    constant ~15. Head-on, or with one bot in the other's path, the two cancel
    at ~10 sim units and both bots park against each other; the groundspeed
    step then moves a full step along whatever noise is left, so they jitter
    in place instead of passing.

    Here each neighbour inside BOT_AVOID_RADIUS adds
        weight * (BOT_AVOID_GAIN * away + BOT_AVOID_TANGENT_GAIN * sideways)
    with weight = 1 - d/R: zero at the edge and bounded at contact, so there
    is no 1/r blow-up to oscillate against. "sideways" is perpendicular to
    this bot's own goal direction, AWAY from the side the neighbour is on, so
    the bot slides past instead of being pushed back. With the neighbour dead
    ahead, the lower index steers right and the higher one left: head-on,
    both bots then pass on the same hand instead of mirroring each other.

    Returns an (x, y) vector in the same units as the Cmd fields it is added to.
    """
    gx, gy = goal[0] - b.x, goal[1] - b.y
    g_norm = math.hypot(gx, gy)
    if g_norm > 1e-9:
        gx, gy = gx / g_norm, gy / g_norm
    else:
        gx, gy = math.cos(b.theta), math.sin(b.theta)
    radius = config.BOT_AVOID_RADIUS
    vx = vy = 0.0
    for j, other in enumerate(state.s.swarm):
        if j == i:
            continue
        rx, ry = other.x - b.x, other.y - b.y
        d = math.hypot(rx, ry)
        if d >= radius:
            continue
        if d < 1e-9:
            # Exactly overlapping: no direction to push along, use the heading.
            rx, ry, d = -math.cos(b.theta), -math.sin(b.theta), 1e-9
        weight = 1.0 - d / radius
        away_x, away_y = -rx / max(d, 1e-9), -ry / max(d, 1e-9)
        # cross > 0: neighbour on this bot's LEFT (relative to its goal
        # direction) -> slide right, and vice versa.
        cross = gx * ry - gy * rx
        if abs(cross) < 1e-6 * max(d, 1.0):
            steer_right = i < j  # dead ahead: deterministic tie-break
        else:
            steer_right = cross > 0
        if steer_right:
            side_x, side_y = gy, -gx
        else:
            side_x, side_y = -gy, gx
        vx += weight * (
            config.BOT_AVOID_GAIN * away_x + config.BOT_AVOID_TANGENT_GAIN * side_x
        )
        vy += weight * (
            config.BOT_AVOID_GAIN * away_y + config.BOT_AVOID_TANGENT_GAIN * side_y
        )
    return vx, vy


# --- Give way early (config.BOT_GIVE_WAY) -----------------------------------
#
# smooth_bot_avoidance reacts inside 120 m -- too late for a bot that needs a
# 150 m arc to turn. Here each bot looks BOT_GIVE_WAY_HORIZON_S ahead. If its
# track and another aircraft's would pass closer than the separation, it
# gives way -- takes the heading nearest the one it wants whose
# arc-then-straight track keeps the separation -- when:
#   * the other aircraft cannot give way itself: circling its goal (the bot
#     there only rides ArduPlane's own orbit), idle or finished -- whatever
#     the UAV ids;
#   * both can: the higher UAV id gives way, the lower holds its course;
#   * the other found no way out on its own (then both look for one).
# A circling aircraft is predicted along its loiter circle, not straight on.

GIVE_WAY_DT_S = 0.5  # prediction sample step
GIVE_WAY_LIVE_BOT_S = 2.0  # a bot moved within this long is "being flown"
GIVE_WAY_FALLBACK_SPEED_MPS = 20.0
GIVE_WAY_FALLBACK_RADIUS_SIM = 75.0  # 150 m, the usual bot turn radius

# Bot index -> {"side": +1 left / -1 right, "other": UAV id}, while it gives way.
_give_way = {}
# Bot indexes that found no heading clearing the separation (last tick).
_give_way_no_escape = set()
_give_way_sim = [None]  # the simulation the state above belongs to
# Bot index -> monotonic time it last ran give_way_heading (it can give way).
_give_way_seen = {}


def _uav_id_of(i):
    pos_array = getattr(state, "pos_array", None) or []
    return int(pos_array[i]) if i < len(pos_array) else i


def _speed_sim(i):
    """UAV i's groundspeed in sim units per second (half-scale)."""
    try:
        speed = float(state.vehicles[i].groundspeed)
        if math.isfinite(speed) and speed > 1.0:
            return speed / 2.0
    except Exception:
        pass
    return GIVE_WAY_FALLBACK_SPEED_MPS / 2.0


def _live_pose(j):
    """UAV j's live (x, y, theta) in sim units, or None."""
    try:
        vehicle = state.vehicles[j]
        lat = vehicle.location.global_relative_frame.lat
        lon = vehicle.location.global_relative_frame.lon
        heading = float(vehicle.heading)
        if lat is None or lon is None or not math.isfinite(heading):
            return None
        x, y = locatePosition.geoToCart(state.origin, config.END_DISTANCE, [lat, lon])
    except Exception:
        return None
    return x / 2.0, y / 2.0, math.radians(90.0 - heading)


def _loiter_circle(j, x, y):
    """(cx, cy, radius, sign) of the goal circle UAV j is flying, sim units
    (sign +1 anticlockwise, -1 clockwise), or None if it is not circling."""
    tasks = getattr(state, "active_goal_tasks", None) or {}
    task = tasks.get(j)
    if not task or task.get("type") != "guided_circle" or not task.get("center"):
        return None
    cx, cy = task["center"]
    radius_m = loiter.radius_m(j) or task.get("radius")
    radius = radius_m / 2.0 if radius_m else math.hypot(x - cx, y - cy)
    if radius <= 1e-6:
        return None
    direction = loiter.direction(j) or task.get("direction") or 1
    return cx, cy, radius, (-1.0 if direction == 1 else 1.0)  # 1 = clockwise


def _straight_track(x, y, theta, speed, steps):
    step = speed * GIVE_WAY_DT_S
    ux, uy = math.cos(theta), math.sin(theta)
    return [(x + ux * step * k, y + uy * step * k) for k in range(1, steps + 1)]


def _circle_track(x, y, circle, speed, steps):
    """Positions every GIVE_WAY_DT_S along the loiter circle, from the
    aircraft's present angle round its centre."""
    cx, cy, radius, sign = circle
    start = math.atan2(y - cy, x - cx)
    rate = sign * speed / radius
    return [
        (
            cx + radius * math.cos(start + rate * GIVE_WAY_DT_S * k),
            cy + radius * math.sin(start + rate * GIVE_WAY_DT_S * k),
        )
        for k in range(1, steps + 1)
    ]


def _other_aircraft(i, steps):
    """Every other airborne aircraft as a dict: bot index j, start x/y, its
    predicted `points` (one per GIVE_WAY_DT_S), whether it `can_yield` itself,
    and `kind` (for the log).
      * circling its goal -> its live position, along its loiter circle;
      * its bot being flown -> the bot, straight on (where its UAV is about to
        go); it can give way only if that bot runs give_way_heading too;
      * otherwise -> the UAV's live position and heading, straight on."""
    now = time.monotonic()
    others = []
    for j, other in enumerate(state.s.swarm):
        if j == i or not airborne.is_airborne(j):
            continue
        speed = _speed_sim(j)
        seen = _give_way_seen.get(j)
        can_yield = seen is not None and now - seen < GIVE_WAY_LIVE_BOT_S
        live = None
        circle = None
        if not can_yield:
            live = _live_pose(j)
            if live is not None:
                circle = _loiter_circle(j, live[0], live[1])
        if circle is not None:
            x, y = live[0], live[1]
            points = _circle_track(x, y, circle, speed, steps)
            kind = "circling"
        else:
            last = state.bot_step_last_time.get(j)
            if last is not None and now - last < GIVE_WAY_LIVE_BOT_S:
                x, y, theta = other.x, other.y, other.theta
            else:
                live = live or _live_pose(j)
                if live is None:
                    continue
                x, y, theta = live
            points = _straight_track(x, y, theta, speed, steps)
            kind = "flying" if can_yield else "not giving way"
        others.append(
            {"j": j, "x": x, "y": y, "points": points, "can_yield": can_yield, "kind": kind}
        )
    return others


def _own_track(x, y, theta, heading, speed, radius, steps):
    """Bot positions every GIVE_WAY_DT_S: turning onto `heading` on an arc of
    `radius`, then straight -- how the bot (arc_limited_turn) would fly it."""
    points = []
    max_turn = speed * GIVE_WAY_DT_S / radius
    for _ in range(steps):
        turn = max(-max_turn, min(max_turn, _wrap_angle(heading - theta)))
        mid = theta + turn / 2.0
        x += speed * GIVE_WAY_DT_S * math.cos(mid)
        y += speed * GIVE_WAY_DT_S * math.sin(mid)
        theta += turn
        points.append((x, y))
    return points


def _closest(track, other):
    """(smallest distance, along) between a predicted own track and the other
    aircraft's predicted points, sample by sample in time, sim units. along:
    where the own bot is then, measured along the other's direction of travel
    from it -- negative = behind it."""
    best, along = float("inf"), 0.0
    px0, py0 = other["x"], other["y"]
    for (px, py), (ox, oy) in zip(track, other["points"]):
        dx, dy = px - ox, py - oy
        d = math.hypot(dx, dy)
        if d < best:
            mx, my = ox - px0, oy - py0
            norm = math.hypot(mx, my) or 1.0
            best, along = d, (dx * mx + dy * my) / norm
        px0, py0 = ox, oy
    return best, along


def _yield_reason(other, my_id, helping):
    """Why this bot must keep clear of `other`, or None if it need not."""
    j_id = _uav_id_of(other["j"])
    if not other["can_yield"]:
        return other["kind"]  # circling / not giving way: it cannot
    if j_id < my_id:
        return "lower id"
    if other["j"] in _give_way_no_escape:
        return "no way out"
    if j_id == helping:
        return "helping"  # keep helping until the pair is clear
    return None


def give_way_heading(i, b, wanted):
    """Heading bot i should turn towards: `wanted` (the heading it would fly
    anyway), or -- while giving way -- the free heading nearest to it.
    Returns (heading, giving_way)."""
    if not config.BOT_GIVE_WAY or state.s is None:
        return wanted, False
    _give_way_seen[i] = time.monotonic()
    if _give_way_sim[0] is not state.s:  # new mission simulation: start clean
        _give_way.clear()
        _give_way_no_escape.clear()
        _give_way_sim[0] = state.s
    separation = config.BOT_GIVE_WAY_SEPARATION_M / 2.0  # sim units
    clear = separation * config.BOT_GIVE_WAY_CLEAR_FACTOR
    steps = max(1, int(config.BOT_GIVE_WAY_HORIZON_S / GIVE_WAY_DT_S))
    speed = _speed_sim(i)
    radius = getattr(b, "turn_radius_sim", None) or GIVE_WAY_FALLBACK_RADIUS_SIM
    reach = config.BOT_GIVE_WAY_HORIZON_S
    my_id = _uav_id_of(i)
    active = _give_way.get(i)
    helping = active["other"] if active else None

    yield_to = []
    for other in _other_aircraft(i, steps):
        ospeed = _speed_sim(other["j"])
        if math.hypot(other["x"] - b.x, other["y"] - b.y) > (speed + ospeed) * reach + clear:
            continue  # cannot get near within the horizon
        reason = _yield_reason(other, my_id, helping)
        if reason is not None:
            other["reason"] = reason
            yield_to.append(other)
    if not yield_to:
        _give_way_end(i)
        return wanted, False

    def worst(heading):
        """(miss, along, other) against the aircraft it comes closest to."""
        track = _own_track(b.x, b.y, b.theta, heading, speed, radius, steps)
        return min(
            (_closest(track, o) + (o,) for o in yield_to), key=lambda r: r[0]
        )

    direct = worst(wanted)[0]
    if active is None and direct >= separation:
        _give_way_no_escape.discard(i)
        return wanted, False
    if active is not None and direct >= clear:
        _give_way_end(i)
        return wanted, False

    step = math.radians(config.BOT_GIVE_WAY_STEP_DEG)
    count = int(math.pi / step)
    sides = (active["side"],) if active else (-1.0, 1.0)
    best = None  # the best escape if no heading clears
    for k in range(1, count + 1):
        free = []
        for side in sides:
            heading = _wrap_angle(wanted + side * k * step)
            miss, along, other = worst(heading)
            option = (miss, along, other, heading, side)
            if miss >= clear:
                free.append(option)
            if best is None or miss > best[0]:
                best = option
        if free:
            # Smallest turn first; equally small both ways -> pass BEHIND
            # the other aircraft (its speeding up then only widens the gap).
            miss, along, other, heading, side = min(free, key=lambda o: o[1] >= 0)
            _give_way_no_escape.discard(i)
            if active is None:
                _give_way_start(i, side, other, direct, heading, miss, along)
            return heading, True
    # Nothing keeps the separation: fly the best escape and let the other
    # aircraft help (it gives way too from its next tick).
    miss, along, other, heading, side = best
    _give_way_no_escape.add(i)
    if active is None:
        _give_way_start(i, side, other, direct, heading, miss, along)
    return heading, True


def _give_way_start(i, side, other, direct, heading, miss, along):
    j = other["j"]
    _give_way[i] = {"side": side, "other": _uav_id_of(j)}
    print(
        f"[give-way] UAV {_uav_id_of(i)} gives way to UAV {_uav_id_of(j)} "
        f"({other.get('reason', '')}): "
        f"would pass {2.0 * direct:.0f} m -> heading "
        f"{(90.0 - math.degrees(heading)) % 360:.0f} deg "
        f"({'right' if side < 0 else 'left'}), passes "
        f"{'behind' if along < 0 else 'in front'} at {2.0 * miss:.0f} m"
    )


def _give_way_end(i):
    active = _give_way.pop(i, None)
    _give_way_no_escape.discard(i)
    if active is not None:
        print(f"[give-way] UAV {_uav_id_of(i)} clear of UAV {active['other']}")


GRAVITY_MPS2 = 9.80665


def _turn_speed_mps(i):
    """UAV i's speed for the turn rate: airspeed (what sets a banked turn),
    else groundspeed, floored at BOT_TURN_MIN_SPEED_MPS. None without
    telemetry -- the caller then leaves the turn uncapped, as before."""
    if not state.master_flag or i >= len(state.vehicles):
        return None
    vehicle = state.vehicles[i]
    for name in ("airspeed", "groundspeed"):
        try:
            speed = float(getattr(vehicle, name))
        except Exception:
            continue
        if math.isfinite(speed) and speed > 1.0:
            return max(speed, config.BOT_TURN_MIN_SPEED_MPS)
    return None


def _wrap_angle(angle):
    """angle folded into (-pi, pi]."""
    return math.atan2(math.sin(angle), math.cos(angle))


def bank_turn_radius_m(i):
    """The tightest turn UAV i can physically fly, metres: V^2/(g*tan(bank))
    at UAV_MAX_BANK_DEG. None without speed telemetry or a usable bank."""
    bank = math.radians(config.UAV_MAX_BANK_DEG)
    if not 0.0 < bank < math.pi / 2:
        return None
    speed = _turn_speed_mps(i)
    if speed is None:
        return None
    return speed * speed / (GRAVITY_MPS2 * math.tan(bank))


def bot_turn_radius_m(i):
    """Radius, metres, of the arc bot i turns on: its UAV's own
    |WP_LOITER_RAD| (read-only, live) -- the circle the aircraft turns and
    orbits on -- never tighter than the bank radius. The bank radius alone
    while the loiter radius is not known (or BOT_TURN_RADIUS_FROM_LOITER is
    off). None (instant turn, as before) when BOT_TURN_LIMIT is off or there
    is no speed telemetry."""
    if not config.BOT_TURN_LIMIT:
        return None
    radius = bank_turn_radius_m(i)
    if radius is None:
        return None
    source = f"bank {config.UAV_MAX_BANK_DEG:g} deg"
    if config.BOT_TURN_RADIUS_FROM_LOITER:
        loiter_radius = loiter.radius_m(i)
        scale = config.BOT_TURN_LOITER_SCALE
        if loiter_radius is not None and scale > 0 and loiter_radius * scale > radius:
            radius = loiter_radius * scale
            source = f"WP_LOITER_RAD {loiter_radius:g} m x {scale:g}"
    if radius <= 0:
        return None
    _log_turn_radius(i, radius, source)
    return radius


# Per bot index: (radius, source) last printed by _log_turn_radius.
_turn_radius_logged = {}


def _log_turn_radius(i, radius, source):
    """Print the bot's turn radius when its source changes or it moves by 5 m
    or more -- not every tick (the bank radius follows the airspeed)."""
    last = _turn_radius_logged.get(i)
    if last is not None and last[1] == source and abs(last[0] - radius) < 5.0:
        return
    _turn_radius_logged[i] = (radius, source)
    pos_array = getattr(state, "pos_array", None) or []
    uav = pos_array[i] if i < len(pos_array) else i
    print(
        f"[bot-turn] UAV {uav}: bot turn radius {radius:.0f} m "
        f"({radius / 2.0:.0f} plot units) from {source}"
    )


def _inside_turn_circle(b, point, side):
    """True if `point` lies inside bot b's turn circle on `side` (+1 left /
    counter-clockwise, -1 right). Needs b.turn_radius_sim."""
    radius = getattr(b, "turn_radius_sim", None)
    if not radius:
        return False
    centre_x = b.x - side * radius * math.sin(b.theta)
    centre_y = b.y + side * radius * math.cos(b.theta)
    return math.hypot(point[0] - centre_x, point[1] - centre_y) < radius


def arc_limited_turn(i, b, goal, desired, step_sim, check_goal=True):
    """Signed heading change (radians) bot i makes this tick towards
    `desired`, so that it flies a circular arc of radius bot_turn_radius_m(i)
    -- the same wide turn its aircraft flies -- whatever its speed.

    The cap is distance-based, not time-based: turning by step/R while moving
    `step` is an arc of radius exactly R, so a leash-slowed bot (step x 0.15)
    still draws the 300 m arc instead of a 13 m one.

    `goal` inside the turn circle on the side the bot would turn to can't be
    reached by turning now (it would orbit it for ever): the bot flies
    straight until the goal falls onto that circle, then turns onto it.
    Intermediate points like that already count as reached (bot_at_waypoint).

    check_goal=False skips that rule: while giving way (give_way_heading)
    `desired` is a heading away from the goal, not the bearing to it.

    Stores the radius on the bot (b.turn_radius_sim, sim units) for
    bot_at_waypoint. None -- the caller then turns instantly, as before --
    when bot_turn_radius_m gives none.
    """
    radius_m = bot_turn_radius_m(i)
    b.turn_radius_sim = None if radius_m is None else radius_m / 2.0  # half-scale
    if radius_m is None:
        return None
    error = _wrap_angle(desired - b.theta)
    side = 1.0 if error >= 0 else -1.0
    if check_goal and _inside_turn_circle(b, goal, side):
        return 0.0
    max_turn = max(step_sim, 0.0) / b.turn_radius_sim
    return max(-max_turn, min(max_turn, error))


def _arc_move(b, turn, speed, step_size):
    """Move bot b one step along a circular arc turning by `turn`: heading
    half-way through the turn for the step (the arc's chord), the full turn
    after it. move() is given theta itself, so it adds no turn of its own."""
    start = b.theta
    b.theta = _wrap_angle(start + turn / 2.0)
    b.move(b.theta, speed, step_size=step_size)
    b.theta = _wrap_angle(start + turn)


def _leash_factor(i, dis, signed_lead):
    """Multiplier on the bot's groundspeed step that keeps the bot
    config.UAV_BOT_GAP_M AHEAD of its real UAV -- the bot and the drone
    move according to each other instead of the bot running on alone.

    gap is the bot's lead over the UAV in metres: +dis while the UAV is behind
    the bot (signed_lead <= 0), -dis once it has passed it. Using dis for the
    magnitude (not the along-heading projection) keeps a UAV sitting off to the
    side mid-turn counted as distance still to close.

        gap > UAV_BOT_GAP_M -> bot too far ahead: slow down (to
                               LEASH_MIN_FACTOR, never 0 -- a frozen bot
                               freezes the waypoint and the fixed-wing
                               loiters on it)
        gap = UAV_BOT_GAP_M -> 1.0: bot moves at the UAV's own speed
        gap < UAV_BOT_GAP_M -> UAV catching up / passed: speed up (to
                               LEASH_MAX_FACTOR) to restore the lead

    1.0 (no correction) without telemetry to measure it.
    """
    if not config.LEASH_PACING or signed_lead is None:
        return 1.0
    if dis is None or not math.isfinite(dis):
        return 1.0
    gap = dis if signed_lead <= 0 else -dis
    error = gap - config.UAV_BOT_GAP_M
    factor = 1.0 - error / config.LEASH_RAMP_M
    return max(config.LEASH_MIN_FACTOR, min(config.LEASH_MAX_FACTOR, factor))


STALL_REPORT_INTERVAL_S = 10.0
_last_stall_report = {}  # bot index -> monotonic time of its last [bot-stall]


def _stall_due(i):
    """True at most once every STALL_REPORT_INTERVAL_S per bot."""
    now = time.monotonic()
    if now - _last_stall_report.get(i, 0.0) < STALL_REPORT_INTERVAL_S:
        return False
    _last_stall_report[i] = now
    return True


def _stall_reason(b, probe=1.0):
    """Why Bot.step() refused to move bot b (see utils/robot.py): its next
    step crosses a wall of the world, or the spot is taken (another bot or
    an obstacle). Re-checks a short step along the bot's heading."""
    sim = getattr(b, "sim", None)
    if sim is None:
        return "no simulation"
    x_ = b.x + probe * math.cos(b.theta)
    y_ = b.y + probe * math.sin(b.theta)
    try:
        if sim.path_crosses_obstacle(b.x, b.y, x_, y_):
            return "wall"
        if not sim.check_free(x_, y_, b.size + 0.01, ignore=b):
            return "occupied"
    except Exception as e:
        return f"unknown ({e})"
    return "no field (zero command)"


def advance_bot_with_uav_pacing(i, b, goal, label="", leash=True):
    """Advance the virtual leader at full pace, with a bounded lead.

    A large UAV--bot separation can be lateral (for example, while a
    fixed-wing UAV follows a 200 m turn), not evidence that the virtual bot
    is ahead, so separation must never be allowed to freeze the moving
    GUIDED target -- that reproduces the original loiter-on-arrival bug.
    But it also must not be unbounded: past UAV_FOLLOW_WINDOW_M the leader
    is consuming intermediate points faster than the aircraft can reach
    them, so it drops to a nonzero floor (UAV_MIN_VIRTUAL_STEP, never 0)
    until the aircraft closes back up. See _pacing_step_size for why this
    is a ramp rather than a single cutoff, and signed_uav_lead for why a
    large separation only slows the bot down when the UAV is BEHIND it --
    never when the UAV is already ahead.
    """
    # dis: undirected UAV<->bot separation in metres (sim-vs-real lat/lon
    # distance). signed_lead: same pair, but signed along the bot's own
    # heading -- >0 once the real UAV has actually passed the bot, <0 while
    # it's still behind. The two together are what let this function tell
    # "UAV lagging, ease the bot off" apart from "UAV already ahead, keep
    # the bot moving" even though both can produce a large `dis`.
    #
    # `dis` itself is still needed below (debug print + the return value,
    # which runner.py's mission lead-cap also reads), so it stays live.
    dis = print_sim_vs_real_latlon_with_bot(b, i, label=label)
    signed_lead = signed_uav_lead(i, b)

    before_x, before_y = b.x, b.y
    # goal_area_cvg is the bot's own steering command toward `goal`;
    # disp_field layers a separation force from nearby bots on top so two
    # bots converging on the same area don't collapse onto each other.
    # Built BEFORE step_size because groundspeed pacing scales against this
    # command's own magnitude (see _groundspeed_step_size).
    cmd = cvg.goal_area_cvg(i, b, goal)
    if config.BOT_SMOOTH_AVOIDANCE:
        cmd += Cmd(list(smooth_bot_avoidance(i, b, goal)))
    else:
        cmd += disp_field(b, neighbourhood_radius=100)

    # Bot advances at the real aircraft's ground speed, so the two stay
    # locked together regardless of how fast this loop happens to tick.
    # Falls back to the fixed full-pace step with no telemetry to derive it.
    step_size = _groundspeed_step_size(i, b, cmd)
    if step_size is None:
        step_size = config.UAV_MAX_VIRTUAL_STEP

    # Leash: scale that pace by where the UAV actually is relative to the bot,
    # so the bot waits for a lagging UAV and pulls ahead of one catching up.
    # leash=False for the loiter ring, where the bot only draws the overlay
    # and the UAV orbits the goal centre instead of following the bot.
    leash_factor = _leash_factor(i, dis, signed_lead) if leash else 1.0
    step_size *= leash_factor

    # --- UAV<->bot DISTANCE BRAKE, still disabled ---------------------
    # This slowed the bot down as a function of UAV<->bot separation, which
    # froze the bot (and so froze the GUIDED target) whenever the aircraft
    # lagged. Groundspeed pacing above addresses the same problem at its
    # source -- the lead can't run away if the bot moves at the aircraft's
    # own speed -- so this stays off. Restore it (and drop the groundspeed
    # call) to go back to the old behavior.
    # if signed_lead is not None and signed_lead > 0:
    #     # UAV is already ahead of the bot along its own heading -- never
    #     # slow the bot down for this; it would only freeze the bot's own
    #     # CSV/waypoint progress while the real aircraft has already flown
    #     # past, instead of letting the mission keep advancing.
    #     step_size = config.UAV_MAX_VIRTUAL_STEP
    # else:
    #     # UAV is behind (or signed_lead is unknown -- no live telemetry to
    #     # tell ahead from behind) -- fall back to the undirected ramp, which
    #     # eases the bot off the further behind the real aircraft falls.
    #     step_size = _pacing_step_size(dis)
    # --------------------------------------------------------------------

    # step_size scales how far THIS tick's exec advances the bot along the
    # combined field built above -- the single point where pacing (now the
    # aircraft's own ground speed) turns into the bot's motion.
    # The bot turns on its aircraft's loiter-radius arc (arc_limited_turn);
    # not on the loiter ring (leash=False), where the bot only draws the
    # overlay. step_sim is the distance this tick's move covers (leash in).
    # Give way early to another aircraft (give_way_heading): only the heading
    # the bot turns towards changes, never the arc, pace or leash.
    turn = None
    giving_way = False
    if leash:
        desired, giving_way = give_way_heading(i, b, cmd.dir)
        step_sim = min(cmd.speed, b.max_speed) * step_size
        turn = arc_limited_turn(
            i, b, goal, desired, step_sim, check_goal=not giving_way
        )
    if turn is None:
        if giving_way:
            b.move(desired, cmd.speed, step_size=step_size)
        else:
            cmd.exec(b, step_size=step_size)
    else:
        _arc_move(b, turn, cmd.speed, step_size)
    moved_m = 2.0 * math.hypot(b.x - before_x, b.y - before_y)
    # Only the AHEAD case is logged: printed every tick for every bot it
    # buried the received-command lines in the console.
    if config.BOT_SYNC_DEBUG and signed_lead is not None and signed_lead > 0:
        goal_distance_m = 2.0 * math.hypot(goal[0] - b.x, goal[1] - b.y)
        # `dis` is undirected -- it cannot tell a lagging aircraft from one
        # that has already overflown the bot, nor from one sitting off to the
        # side mid-turn. signed_lead resolves that: +ve AHEAD, -ve BEHIND,
        # ~0 means lateral (no real lead either way).
        lead_text = f"{signed_lead:+.1f}m (AHEAD)"
        print(
            f"[bot-sync] label={label} bot={i} "
            f"dis={dis:.1f}m lead={lead_text} "
            f"leash={leash_factor:.2f} "
            f"step={step_size:.2f} cmd_speed={cmd.speed:.3f} "
            f"moved={moved_m:.2f}m goal_dist={goal_distance_m:.2f}m "
            f"pos=({b.x:.2f},{b.y:.2f}) goal=({goal[0]:.2f},{goal[1]:.2f})"
        )
    if moved_m < 1e-6 and _stall_due(i):
        # A constant step cannot move a bot when the combined field has no
        # magnitude or Bot.step() rejects its proposed position as occupied.
        # Log only the stalled case so a live search is not flooded -- and a
        # bot that stays stalled reports every STALL_REPORT_INTERVAL_S, not on
        # all ~10 ticks a second for as long as it is stuck.
        print(
            f"[bot-stall] bot={i} label={label} cmd_speed={cmd.speed:.3f} "
            f"step={step_size:.2f} pos=({before_x:.2f},{before_y:.2f}) "
            f"goal=({goal[0]:.2f},{goal[1]:.2f}) reason={_stall_reason(b)}"
        )

    return dis, step_size


def _uav_loiter_radius_m(i):
    """The aircraft's own loiter radius |WP_LOITER_RAD| in metres, read live
    so a mid-flight change tracks, or None if it is not known. No default
    (there used to be a config fallback of 400 m): see uav/loiter.py."""
    return loiter.radius_m(i)


def advance_bot_on_loiter_circle(i, b, center):
    """Goal loiter: move bot i along the WP_LOITER_RAD circle around `center`
    to the angle its real UAV is at right now, so the bot rides on ArduPlane's
    own GUIDED orbit (gap 0) instead of lapping generated ring points.

    Moves through cmd.exec(b); per-tick travel is capped at
    GUIDED_CIRCLE_BOT_CATCHUP x the UAV's ground speed so the bot glides onto
    the circle rather than jumping. Read-only towards the aircraft: nothing is
    commanded here. Returns False (caller keeps the ring-point fallback) when
    the UAV has no GPS fix or its loiter radius is not known.
    """
    positions = live_gps_plot_points()
    if i >= len(positions) or positions[i] is None:
        return False
    radius = _uav_loiter_radius_m(i)
    if radius is None:
        return False
    ux, uy = positions[i]
    cx, cy = center
    radius_sim = radius / 2.0  # sim units are half-scale
    angle = math.atan2(uy - cy, ux - cx)
    tx = cx + radius_sim * math.cos(angle)
    ty = cy + radius_sim * math.sin(angle)

    now = time.monotonic()
    last = state.bot_step_last_time.get(i)
    state.bot_step_last_time[i] = now
    dt = min(now - last, config.BOT_STEP_MAX_DT_S) if last is not None else 0.0
    try:
        groundspeed = float(state.vehicles[i].groundspeed or 0.0)
    except Exception:
        groundspeed = 0.0
    if groundspeed <= 0:
        groundspeed = config.GUIDED_CIRCLE_BOT_FALLBACK_SPEED_MS
    max_step_sim = config.GUIDED_CIRCLE_BOT_CATCHUP * groundspeed * dt / 2.0

    if config.BOT_TURN_LIMIT:
        bank_radius = bank_turn_radius_m(i)
        if bank_radius is not None:
            _fly_loiter_circle(
                i,
                b,
                center,
                radius_sim,
                angle,
                groundspeed * dt / 2.0,
                bank_radius / 2.0,
            )
            return True

    dx, dy = tx - b.x, ty - b.y
    dist = math.hypot(dx, dy)
    if dist < 1e-6 or max_step_sim <= 0:
        return True
    cmd = Cmd([dx / dist, dy / dist])  # unit vector toward the UAV's spot
    cmd.exec(b, step_size=min(dist, max_step_sim) / min(cmd.speed, b.max_speed))
    return True


def _fly_loiter_circle(
    i, b, center, radius_sim, uav_angle, uav_step_sim, bank_radius_sim
):
    """Fly bot b round the loiter circle like the aircraft does, no snapping.

    Heading: the circle's tangent in the aircraft's own loiter direction
    (loiter.direction: +1 clockwise, i.e. decreasing math angle here), bent
    inwards/outwards by atan(2 * radial error / radius) so it closes onto the
    circle. Turned on an arc no tighter than the bank radius -- ArduPlane
    turns tighter than WP_LOITER_RAD while it captures its circle, and a bot
    limited to the circle's own radius could never join it.

    Speed: the UAV's own step times a factor that keeps the bot at its UAV's
    angle on the circle: 1 when level, up to GUIDED_CIRCLE_BOT_CATCHUP when
    behind, down to 0 (waits) when ahead -- it never moves backwards.
    """
    cx, cy = center
    direction = loiter.direction(i) or 1
    bot_angle = math.atan2(b.y - cy, b.x - cx)
    radial_error = (math.hypot(b.x - cx, b.y - cy) - radius_sim) / radius_sim
    desired = bot_angle - direction * (math.pi / 2.0 + math.atan(2.0 * radial_error))

    # Bot's lead over its UAV along the orbit, metres (+ ahead, - behind).
    lead_m = 2.0 * radius_sim * _wrap_angle(direction * (uav_angle - bot_angle))
    factor = 1.0 - lead_m / config.LEASH_RAMP_M
    factor = max(0.0, min(config.GUIDED_CIRCLE_BOT_CATCHUP, factor))
    step_sim = factor * uav_step_sim
    if step_sim <= 0.0:
        return
    error = _wrap_angle(desired - b.theta)
    max_turn = step_sim / bank_radius_sim
    turn = max(-max_turn, min(max_turn, error))
    speed = b.max_speed
    _arc_move(b, turn, speed, step_sim / speed)


def waypoint_flyby_radius(i, goal, next_goal=None, is_final=False):
    """Return a fly-by radius that cannot consume the following short leg.
    None for a final point whose UAV's loiter radius is not known: it is then
    not confirmed (the caller keeps waiting) rather than tested with a guess."""
    if is_final:
        loiter_radius = _uav_loiter_radius_m(i)
        if loiter_radius is None:
            return None
        radius = loiter_radius + config.UAV_FINAL_WAYPOINT_RADIUS_MARGIN_M
    else:
        radius = config.SEARCH_UAV_FLYBY_RADIUS_M
    if next_goal is not None:
        # Sim coordinates are half-scale; convert their separation to metres.
        next_leg_m = 2.0 * math.hypot(next_goal[0] - goal[0], next_goal[1] - goal[1])
        if next_leg_m > 0:
            radius = min(radius, 0.4 * next_leg_m)
    return radius


def _lookahead_along_points(curve_points, bot_position):
    """Project bot_position onto the polyline curve_points, then walk
    UAV_CURVE_LOOKAHEAD_M forward from that projection. Shared by both the
    CSV-driven curve case and the plain two-point straight-leg case below --
    the projection/lookahead math doesn't care whether the polyline came
    from consecutive Bezier samples or a single [current, next] pair.
    """
    if len(curve_points) < 2:
        return None

    bot_x, bot_y = bot_position
    closest_distance_sq = float("inf")
    progress_segment = 0
    progress_point = curve_points[0]
    for segment_index in range(len(curve_points) - 1):
        start = curve_points[segment_index]
        end = curve_points[segment_index + 1]
        segment_x = end[0] - start[0]
        segment_y = end[1] - start[1]
        segment_length_sq = segment_x * segment_x + segment_y * segment_y
        if segment_length_sq == 0:
            continue
        projection = (
            (bot_x - start[0]) * segment_x + (bot_y - start[1]) * segment_y
        ) / segment_length_sq
        projection = max(0.0, min(1.0, projection))
        projected_point = (
            start[0] + projection * segment_x,
            start[1] + projection * segment_y,
        )
        distance_sq = (bot_x - projected_point[0]) ** 2 + (
            bot_y - projected_point[1]
        ) ** 2
        if distance_sq < closest_distance_sq:
            closest_distance_sq = distance_sq
            progress_segment = segment_index
            progress_point = projected_point

    remaining_m = config.UAV_CURVE_LOOKAHEAD_M
    current_point = progress_point
    for segment_index in range(progress_segment, len(curve_points) - 1):
        end = curve_points[segment_index + 1]
        segment_m = 2.0 * math.hypot(
            end[0] - current_point[0], end[1] - current_point[1]
        )
        if segment_m > 0 and segment_m >= remaining_m:
            fraction = remaining_m / segment_m
            lookahead_point = (
                current_point[0] + fraction * (end[0] - current_point[0]),
                current_point[1] + fraction * (end[1] - current_point[1]),
            )
            return progress_point, lookahead_point
        remaining_m -= segment_m
        current_point = end

        # The remaining curve/leg is shorter than the configured look-ahead.
    return progress_point, curve_points[-1]


def curve_lookahead_goal(csv_path, line_index, num_lines, current_goal, bot_position):
    """Return continuous curve progress and a target ahead of that progress.

    The CSV's Bezier samples form a polyline. Rather than using the current
    CSV index as progress, project the bot's live virtual position onto that
    polyline every control cycle, then walk UAV_CURVE_LOOKAHEAD_M forward.
    This removes target jumps caused by discrete sample/index changes.
    """
    curve_points = [current_goal]
    for next_index in range(line_index + 1, num_lines):
        try:
            row = read_specific_line(csv_path, next_index)[0]
        except Exception as e:
            print("[curve-guidance] next point read failed", e)
            break
        if str(row[2]).strip().lower() != "true":
            break
        curve_points.append((row[0], row[1]))

    return _lookahead_along_points(curve_points, bot_position)


def line_lookahead_goal(current_goal, next_goal, bot_position):
    """Same forward-lead guidance as curve_lookahead_goal, for a plain
    straight leg. Without this, a straight-leg target sat directly on the
    bot's own (often near-static, pacing-capped) position -- giving the
    fixed-wing's guided controller no line direction to track and letting
    it drift/curve away from the intended leg instead of flying it. Returns
    None on the final leg (no next_goal to derive a direction from), same
    as the curve path falling back to the bot's raw position.
    """
    if next_goal is None:
        return None
    return _lookahead_along_points([current_goal, next_goal], bot_position)


def curve_guidance_position(b, curve_guidance):
    """Apply the curve-forward vector while preserving bot dispersion."""
    if curve_guidance is None:
        return None
    curve_progress, curve_lookahead = curve_guidance
    return (
        b.x + curve_lookahead[0] - curve_progress[0],
        b.y + curve_lookahead[1] - curve_progress[1],
    )


def log_curve_guidance(i, line_index, is_curve, curve_guidance):
    """Log curve parsing once per point, without flooding every control tick."""
    state_key = (line_index, is_curve, curve_guidance is not None)
    if state.last_curve_guidance_log.get(i) == state_key:
        return
    state.last_curve_guidance_log[i] = state_key
    if is_curve:
        print(
            f"[curve-guidance] UAV {state.pos_array[i]} index {line_index}: "
            f"{'look-ahead active' if curve_guidance else 'last curve sample; no forward point'}"
        )


def previous_point(csv_path, index):
    """(x, y) of the row before `index` in a path file, or None for the first
    row or an unreadable one -- the start of the leg that ends at `index`."""
    if not config.LANE_FOLLOW or index is None or int(index) < 1:
        return None
    try:
        row = read_specific_line(csv_path, int(index) - 1)
        return (row[0][0], row[0][1])
    except Exception:
        return None


def lane_follow_target(b, prev_point, goal):
    """Where bot b steers on the straight leg prev_point -> goal: the point
    L further along the leg than the bot's own projection onto it, never past
    the goal. A bot that is off the lane (after a turn, an avoidance push or a
    GPS resync) then curves back onto the lane line instead of flying a
    diagonal straight at the goal; within L of the goal this is the goal
    itself, as before. L = LANE_FOLLOW_LOOKAHEAD_SCALE x the bot's turn
    radius (LANE_FOLLOW_MIN_LOOKAHEAD_SIM while that is not known).

    Returns `goal` unchanged with LANE_FOLLOW off or no usable prev_point.
    """
    if not config.LANE_FOLLOW or prev_point is None:
        return goal
    px, py = float(prev_point[0]), float(prev_point[1])
    gx, gy = float(goal[0]), float(goal[1])
    dx, dy = gx - px, gy - py
    length = math.hypot(dx, dy)
    if length < 1e-6:
        return goal
    ux, uy = dx / length, dy / length
    radius = getattr(b, "turn_radius_sim", None)
    lookahead = (
        config.LANE_FOLLOW_LOOKAHEAD_SCALE * radius
        if radius
        else config.LANE_FOLLOW_MIN_LOOKAHEAD_SIM
    )
    along = (b.x - px) * ux + (b.y - py) * uy
    target_along = max(0.0, along) + lookahead
    if target_along >= length:
        return goal
    return (px + ux * target_along, py + uy * target_along)


def bot_at_waypoint(b, goal, sim_radius, is_curve=False):
    """The bot-side "has arrived" box, identical to uav_reached_waypoint's.

    Callers use this to decide when to start pacing toward the NEXT point. It
    must be the same box the reach test uses: with a wider one (search used
    15 against the curve test's 3), the bot turns for the next curve sample
    while still outside the current point's box, cuts the corner, never
    "reaches" it, and parks on the next sample -- the index never advances.
    """
    radius = config.UAV_CURVE_POINT_SWITCH_RADIUS if is_curve else sim_radius
    if abs(goal[0] - b.x) <= radius and abs(goal[1] - b.y) <= radius:
        return True
    # A point inside either of the bot's turn circles (b.turn_radius_sim, set
    # by arc_limited_turn) can't be flown to on the aircraft's turn radius
    # without a loop: it counts as passed, so the bot takes the next point
    # while still on its arc instead of orbiting this one. A point straight
    # ahead or behind is outside both circles.
    return _inside_turn_circle(b, goal, 1.0) or _inside_turn_circle(b, goal, -1.0)


def uav_reached_waypoint(
    i, b, goal, sim_radius=15.0, next_goal=None, is_curve=False, is_final=False
):
    """Advance every in-route point virtually; confirm only mission end by GPS.

    Holding the virtual leader at an intermediate grid point until a
    fixed-wing UAV flies into its acceptance radius freezes the GUIDED target.
    A wide-turn aircraft then keeps orbiting/cutting past that frozen point
    and cannot receive the next target. The bot's own reach test is the
    correct hand-off condition for all in-route points; real-UAV confirmation
    is needed only before declaring the final mission point complete.
    """
    bot_reached = bot_at_waypoint(b, goal, sim_radius, is_curve)
    if not is_final:
        return bot_reached, None

    distance = uav_distance_to_goal(i, goal)
    if distance is not None:
        flyby = waypoint_flyby_radius(i, goal, next_goal, is_final)
        return (bot_reached and flyby is not None and distance <= flyby), distance
    if not state.master_flag:
        return bot_reached, None
        # Live missions must not falsely complete a leg during a telemetry gap.
    return False, None


def _drive_vehicle_towards(i, b, guidance_position=None, force=False):
    # Not airborne when this command was given (or disarmed since): send it
    # nothing -- see uav/airborne.py. force=True for a one-shot target nothing
    # will resend (a mission's last point on the tick it finishes): the
    # 1-per-second rate limit in uav/goto.py would otherwise drop it and the
    # aircraft keeps orbiting the previous look-ahead point.
    if state.master_flag and i < len(state.vehicles) and airborne.may_command(i):
        position = guidance_position
        if position is None:
            # No pursuit target this tick (telemetry hiccup -- lat/lon None or
            # an exception in pursuit_target_with_avoidance). This used to fall
            # back to the bot's RAW position, which is actively dangerous once
            # the aircraft has overrun the bot: that point is then BEHIND the
            # aircraft, and ArduPilot answers a target it has already passed by
            # circling it. Hold the last good target instead, and if there
            # isn't one yet, command nothing at all this tick.
            position = state.uav_lookahead_points.get(i)
            if position is None:
                return
        state.uav_lookahead_points[i] = position
        current_position = (position[0] * 2, position[1] * 2)
        lat, lon = locatePosition.cartToGeo(
            state.origin, config.END_DISTANCE, current_position
        )
        alt = heights.height_for(i)  # operator's, else its own held height
        if alt is None:
            return  # no height known at all (no telemetry): send nothing
        point1 = LocationGlobalRelative(lat, lon, alt)
        send_goto(state.vehicles[i], point1, force=force)  # rate-limited: uav/goto.py
