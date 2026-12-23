"""Periodic flight trace and close-approach warnings on the console.

The console already reports the one-off events well -- `[connect]` for every
dronekit link, `[cmd]` for every command and what became of it, `[different]`
for the heights the operator gave, `[link]`/`[airborne]`/`[fence]` for refused
or held commands. What it had no equivalent of was the *continuous* state a
post-flight question is actually answered from: what mode each aircraft is in,
what height it was told to fly, how far its bot has drifted from it, and how
close two aircraft came to each other. That lived only in
uav*_distance_*.csv, which means opening a spreadsheet to answer "what was it
doing at 14:32".

Nothing here prints on a timer by default. A steady stream of identical
`[trace]` blocks buried the lines that matter, so every line below is tied to
something happening:

  * `[trace]`     -- a snapshot when a command has been applied (hooked from
                     lifecycle.py, so it shows the tasks and heights that
                     command just produced): a line per UAV (mode, armed,
                     altitude, commanded height, UAV-to-bot distance, task)
                     and one with the height map. Setting
                     config.TRACE_INTERVAL_S > 0 adds the old periodic block.
  * `[gap]`       -- while any UAV has an active task, one line every
                     config.BOT_GAP_LOG_INTERVAL_S with the UAV-to-bot distance
                     of each UAV that has one. Silent while every bot is idle.
  * `[bot-distance]` -- a UAV whose bot is further than
                     config.UAV_BOT_WARN_M from it, printed when it crosses,
                     every _BOT_REPEAT_S while it stays over, and once when it
                     is back within. A healthy follow sits near
                     config.UAV_BOT_GAP_M, so the threshold flags the drift
                     seen when a bot is given a task while its UAV is not in
                     GUIDED.
  * `[mode]`      -- a UAV's flight mode changed (AUTO -> GUIDED), with how far
                     its bot was at that moment.
  * `[proximity]` -- when two aircraft are within
                     config.UAV_PROXIMITY_WARN_M of each other, and again
                     when that pair opens back up. Checked every
                     config.PROXIMITY_INTERVAL_S from live GPS, so it does
                     not depend on the simulated bots' separation.

This module never writes to a bot, a task or a vehicle: a trace that could
change the flight it is tracing would be worse than no trace. It only reads
telemetry and state, and every sample is wrapped so a fault here cannot stop
a flight.
"""

import math
import threading
import time

import locatePosition

from medur_swarm import config, heights, state

_started = False
# frozenset({sys_id, sys_id}) -> metres at the last warning for that pair, so a
# pair that stays close warns at the interval instead of every sample, and one
# that opens back up prints a single "clear" line.
_close_pairs = {}
_last_warned = {}
# sys_id -> monotonic time of the last [bot-distance] line while that UAV's bot
# is over the threshold; absent = within it.
_far = {}
_BOT_REPEAT_S = 30.0  # re-report a bot that stays over the threshold
_modes = {}  # sys_id -> last seen flight mode name


def _sys_id(i):
    try:
        return int(state.pos_array[i])
    except (IndexError, TypeError, ValueError):
        return None


def _fix(i):
    """(lat, lon, alt) of vehicle i, or None without a position."""
    try:
        frame = state.vehicles[i].location.global_relative_frame
        if frame.lat is None or frame.lon is None:
            return None
        return frame.lat, frame.lon, frame.alt
    except Exception:
        return None


def _bot_distance_m(i, lat, lon):
    """Metres between vehicle i's fix and its bot's simulated position, or
    None while the frame or the simulation is not up yet."""
    if state.origin is None or state.s is None or i >= len(state.s.swarm):
        return None
    try:
        bot = state.s.swarm[i]
        # Sim units are half-scale (see telemetry.py), so double them back.
        bot_lat, bot_lon = locatePosition.cartToGeo(
            state.origin, config.END_DISTANCE, [bot.x * 2, bot.y * 2]
        )
        return locatePosition.distance_bearing(lat, lon, bot_lat, bot_lon)
    except Exception:
        return None


def _task_of(i):
    """Short name of the background task driving bot i, or "idle".

    Read without active_goal_tasks_lock on purpose: a trace line must never
    block the task runner's tick, and a stale name costs nothing.
    """
    task = state.active_goal_tasks.get(i)
    if task is None:
        return "idle"
    kind = task.get("type", "goal")
    if kind == "goal":
        goals = task.get("goals", [])
        return "goal %d/%d" % (task.get("goal_index", 0) + 1, len(goals))
    return kind


def _height_line():
    """The heights the operator gave, and the ones being held for a UAV that
    was never given one (see heights.py)."""
    if state.same_alt_flag and state.same_height is not None:
        given = "same altitude %g m (all UAVs)" % float(state.same_height)
    else:
        given = heights.describe(state.uav_heights)
    held = heights.describe(state.held_heights)
    return "[trace] heights given: %s | holding own height: %s" % (given, held)


def _trace_once(reason=None):
    if reason:
        print("[trace] --- %s ---" % reason)
    for i in range(len(state.vehicles)):
        uav = _sys_id(i)
        if uav is None:
            continue
        try:
            vehicle = state.vehicles[i]
            mode = vehicle.mode.name
            armed = "armed" if vehicle.armed else "DISARMED"
        except Exception:
            mode, armed = "?", "?"
        fix = _fix(i)
        if fix is None:
            print("[trace] UAV %s %s %s alt=? (no position)" % (uav, mode, armed))
            continue
        lat, lon, alt = fix
        commanded = heights.commanded(i)
        bot_m = _bot_distance_m(i, lat, lon)
        print(
            "[trace] UAV %s %s %s alt=%s height=%s bot=%s task=%s"
            % (
                uav,
                mode,
                armed,
                "?" if alt is None else "%.0fm" % alt,
                "none" if commanded is None else "%.0fm" % commanded,
                "?" if bot_m is None else "%.0fm" % bot_m,
                _task_of(i),
            )
        )
    print(_height_line())


def _proximity_once(now):
    """Warn on every pair of aircraft closer than UAV_PROXIMITY_WARN_M.

    Horizontal separation from live GPS, exactly like
    distance_log._nearest_uav -- never from the bots, which can have drifted
    away from their aircraft.
    """
    fixes = {}
    for i in range(len(state.vehicles)):
        uav = _sys_id(i)
        fix = _fix(i)
        if uav is not None and fix is not None:
            fixes[uav] = fix
    ids = sorted(fixes)
    warn_m = float(config.UAV_PROXIMITY_WARN_M)
    seen = set()
    for a_index, a in enumerate(ids):
        for b in ids[a_index + 1:]:
            a_lat, a_lon, a_alt = fixes[a]
            b_lat, b_lon, b_alt = fixes[b]
            try:
                apart = locatePosition.distance_bearing(a_lat, a_lon, b_lat, b_lon)
            except Exception:
                continue
            if not math.isfinite(apart):
                continue
            pair = frozenset((a, b))
            if apart < warn_m:
                seen.add(pair)
                last = _last_warned.get(pair, 0.0)
                if now - last < config.PROXIMITY_WARN_INTERVAL_S:
                    continue
                _last_warned[pair] = now
                _close_pairs[pair] = apart
                if a_alt is None or b_alt is None:
                    vertical = "alt diff ?"
                else:
                    vertical = "alt diff %.0f m" % abs(a_alt - b_alt)
                print(
                    "[proximity] UAV %s <-> UAV %s: %.0f m apart (%s) -- under %.0f m"
                    % (a, b, apart, vertical, warn_m)
                )
    for pair in list(_close_pairs):
        if pair not in seen:
            a, b = sorted(pair)
            del _close_pairs[pair]
            _last_warned.pop(pair, None)
            print("[proximity] UAV %s <-> UAV %s: clear" % (a, b))


def _bot_and_task(i):
    """" bot 840 m away, task=goal 1/1" for a mode-change line, or ""."""
    fix = _fix(i)
    if fix is None:
        return ""
    bot_m = _bot_distance_m(i, fix[0], fix[1])
    if bot_m is None:
        return ""
    return " (bot %.0f m away, task=%s)" % (bot_m, _task_of(i))


def _mode_changes_once():
    """One `[mode]` line when a UAV's flight mode differs from last time. The
    first sighting of a UAV is recorded silently."""
    for i in range(len(state.vehicles)):
        uav = _sys_id(i)
        if uav is None:
            continue
        try:
            mode = state.vehicles[i].mode.name
        except Exception:
            continue
        previous = _modes.get(uav)
        _modes[uav] = mode
        if previous is not None and previous != mode:
            print("[mode] UAV %s %s -> %s%s" % (uav, previous, mode, _bot_and_task(i)))


def _bot_distance_once(now):
    """Report each UAV whose bot is further than config.UAV_BOT_WARN_M from it.

    A line when the distance crosses the threshold, one every _BOT_REPEAT_S
    while it stays over, and one when it is back within 80 % of it (so a
    distance hovering at the threshold does not flap).
    """
    warn_m = float(config.UAV_BOT_WARN_M)
    for i in range(len(state.vehicles)):
        uav = _sys_id(i)
        fix = _fix(i)
        if uav is None or fix is None:
            continue
        bot_m = _bot_distance_m(i, fix[0], fix[1])
        if bot_m is None or not math.isfinite(bot_m):
            continue
        last = _far.get(uav)
        if bot_m > warn_m:
            if last is None or now - last >= _BOT_REPEAT_S:
                _far[uav] = now
                try:
                    mode = state.vehicles[i].mode.name
                except Exception:
                    mode = "?"
                print(
                    "[bot-distance] UAV %s: bot is %.0f m from the aircraft "
                    "(over %.0f m) mode=%s task=%s"
                    % (uav, bot_m, warn_m, mode, _task_of(i))
                )
        elif last is not None and bot_m <= warn_m * 0.8:
            del _far[uav]
            print(
                "[bot-distance] UAV %s: bot back to %.0f m (within %.0f m)"
                % (uav, bot_m, warn_m)
            )


def _gap_line_once():
    """One `[gap]` line: the UAV-to-bot distance of every UAV that has an
    active task, e.g. `[gap] UAV 1=50m UAV 2=55m UAV 3=1112m(AUTO)`. A UAV not
    in GUIDED has its mode appended, since that is when the number means
    something different. Prints nothing when no UAV has a task."""
    parts = []
    for i in sorted(list(state.active_goal_tasks)):
        uav = _sys_id(i)
        fix = _fix(i) if i < len(state.vehicles) else None
        if uav is None or fix is None:
            continue
        bot_m = _bot_distance_m(i, fix[0], fix[1])
        if bot_m is None or not math.isfinite(bot_m):
            continue
        try:
            mode = state.vehicles[i].mode.name
        except Exception:
            mode = "?"
        parts.append(
            "UAV %s=%.0fm%s" % (uav, bot_m, "" if mode == "GUIDED" else "(%s)" % mode)
        )
    if parts:
        print("[gap] " + " ".join(parts))


def note_command(name, status):
    """Called by lifecycle.py once a command has been applied (`running` or
    `completed`): print the state that command left behind. Runs on the
    thread that applied the command, never raises, and does nothing before
    any UAV is connected (origin / geofence commands arrive first)."""
    if not config.TRACE_ENABLED or not state.vehicles:
        return
    try:
        _trace_once("after command '%s' (%s)" % (name, status))
    except Exception as e:
        print("[trace] snapshot skipped:", repr(e))


def _run():
    next_trace = 0.0
    next_gap = 0.0
    while True:
        now = time.monotonic()
        try:
            if config.BOT_GAP_LOG_INTERVAL_S and now >= next_gap:
                next_gap = now + config.BOT_GAP_LOG_INTERVAL_S
                _gap_line_once()
            _mode_changes_once()
            if config.UAV_BOT_WARN_M:
                _bot_distance_once(now)
            if config.UAV_PROXIMITY_WARN_M:
                _proximity_once(now)
            if config.TRACE_INTERVAL_S and now >= next_trace:
                next_trace = now + config.TRACE_INTERVAL_S
                _trace_once()
        except Exception as e:
            # Never let the trace take down a flight: report and keep going.
            print("[trace] sample skipped:", repr(e))
        time.sleep(config.PROXIMITY_INTERVAL_S)


def start():
    """Start the watcher thread, once. Does nothing when TRACE_ENABLED is off."""
    global _started
    if _started or not config.TRACE_ENABLED:
        return
    _started = True
    threading.Thread(target=_run, daemon=True, name="swarm-trace").start()
    print(
        "[trace] on commands; [gap] every %gs while tasks run; warns when a UAV "
        "is under %g m of another or its bot is over %g m away; mode changes "
        "reported"
        % (
            config.BOT_GAP_LOG_INTERVAL_S,
            config.UAV_PROXIMITY_WARN_M,
            config.UAV_BOT_WARN_M,
        )
    )
