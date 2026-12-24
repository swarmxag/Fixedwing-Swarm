"""Hold a bot on its aircraft while that aircraft is not in GUIDED.

ArduPlane accepts a guided position target only in GUIDED: every other mode
inherits `Mode::handle_guided_request`, which refuses it (only ModeGuided
overrides it), so a `simple_goto` sent in AUTO is rejected and nothing is
stored on the aircraft. Nothing in the swarm noticed. A task assigned while
the aircraft was still flying its AUTO leg therefore drove its bot away at the
aircraft's own groundspeed -- `advance_bot_with_uav_pacing` paces the bot from
live groundspeed whatever the mode -- while the aircraft flew its mission
elsewhere. Nothing ever corrected that: the idle resyncs skip a bot that has a
task, and tasks/runner.py never resynced at all. Switching to GUIDED then
handed the aircraft a target built around a bot hundreds of metres away, and
it set off to "catch up".

This module makes the mode a first-class hold, in the same shape as
link_monitor.ready():

  * ready(i) is False while the aircraft is not in GUIDED, so the drive tick
    is skipped and no target is sent. The task itself is untouched, so a
    goal's goal_index and a mission's CSV line index survive the hold.
  * while held, the bot is kept ON its aircraft (the throttled
    _resync_bot_position), so the simulated fleet stays true for
    smooth_bot_avoidance and the display, and there is nothing to catch up.
  * on the switch back to GUIDED the bot is re-anchored once
    (telemetry.reanchor -- position, heading, and the state derived from
    both) and the mission resumes from where the aircraft actually is.

A UAV with no mode to read (no telemetry) is never held: ready() returns True
and nothing here touches its bot.

Gap watchdog (config.BOT_RESYNC_GAP_M). While the aircraft IS in GUIDED,
ready() also checks how far the bot is from it, and a bot more than the limit
away is re-anchored on the aircraft, exactly as on the switch back to GUIDED.
ready() is called by every loop that drives a bot, so this covers every
command: goal / mission / guided circle (tasks/runner.py), navigate, search,
split, and the legacy formation / home / group-split / specific-bot-goal
loops. Healthy flight keeps the gap near 5-65 m, so the watchdog only fires on
real divergence -- most of all the loiter ring after RTL -> GUIDED, where the
bot steered onto the ring while the aircraft was still on its way back.

What the aircraft sees (ArduPlane 4.5.6): nothing at the resync itself. The
resync only moves the bot; guided targets keep their once-a-second limit
(uav/goto.py). On a leg, the next target is then the usual lookahead point,
built from the aircraft's own position along its nose -- with a 100 m limit
it moves by about atan(100/500) = 11 degrees at most, a small bank change.
On the loiter ring the aircraft is sent the circle centre, which the bot
never enters into, so nothing changes for it at all. A resync is skipped
while the aircraft is banked beyond BOT_RESYNC_MAX_ROLL_DEG, so it never
makes the aircraft roll out of a turn it is flying.
"""

import math
import time

from medur_swarm import config, state
from medur_swarm.uav.telemetry import _resync_bot_position, bot_gap_m, reanchor

# sys_id -> {"mode": name, "since": monotonic time} while that UAV is held.
_held = {}
# sys_id -> monotonic time of the last gap watchdog resync / gap measurement.
_last_gap_resync = {}
_last_gap_check = {}


def _sys_id(i):
    try:
        return int(state.pos_array[i])
    except (IndexError, TypeError, ValueError):
        return None


def _mode_name(i):
    """Vehicle i's flight mode, or None when there is nothing to read."""
    if i >= len(state.vehicles):
        return None
    try:
        name = state.vehicles[i].mode.name
    except Exception:
        return None
    return name or None


def _roll_deg(i):
    """Vehicle i's live roll in degrees (read from telemetry only), or None
    when it is not reported."""
    try:
        roll = state.vehicles[i].attitude.roll
        if roll is None:
            return None
        roll = math.degrees(float(roll))
    except Exception:
        return None
    return roll if math.isfinite(roll) else None


def _resync_if_far(i, sys_id):
    """Gap watchdog: re-anchor bot i on its aircraft (in GUIDED) when the gap
    is over config.BOT_RESYNC_GAP_M. Throttled per UAV; skipped while the
    aircraft is banked beyond BOT_RESYNC_MAX_ROLL_DEG. Sends nothing to the
    aircraft. Returns True when it re-anchored."""
    limit = config.BOT_RESYNC_GAP_M
    if not limit or limit <= 0:
        return False
    now = time.monotonic()
    if now - _last_gap_check.get(sys_id, -math.inf) < config.BOT_RESYNC_CHECK_S:
        return False
    _last_gap_check[sys_id] = now
    if now - _last_gap_resync.get(sys_id, -math.inf) < config.BOT_RESYNC_INTERVAL_S:
        return False
    gap = bot_gap_m(i)
    if gap is None or gap <= limit:
        return False
    max_roll = config.BOT_RESYNC_MAX_ROLL_DEG
    roll = _roll_deg(i)
    if max_roll is not None and roll is not None and abs(roll) > max_roll:
        return False  # mid-turn: caught again once the aircraft rolls out
    _last_gap_resync[sys_id] = now
    reanchor(i, "gap-resync: bot was %.0f m away, limit %.0f m" % (gap, limit))
    return True


def ready(i):
    """True if bot i may be driven this tick. Call it from the thread that
    owns bot i's movement -- it may move the bot onto its aircraft."""
    sys_id = _sys_id(i)
    if sys_id is None:
        return True
    mode = _mode_name(i)
    if not config.MODE_GATE_ENABLED:
        # No hold, but the gap watchdog still keeps a GUIDED bot on its UAV.
        if mode == "GUIDED":
            _resync_if_far(i, sys_id)
        return True
    if mode is None:
        # No telemetry to judge by: behave exactly as before this existed.
        return True
    if mode == "GUIDED":
        held = _held.pop(sys_id, None)
        if held is not None:
            reanchor(i, "back in GUIDED after %s" % held["mode"])
            # The re-entry resync counts as the watchdog's latest one.
            _last_gap_resync[sys_id] = time.monotonic()
            print(
                "[mode-gate] UAV %s in GUIDED after %.0fs in %s -- mission resumes"
                % (sys_id, time.monotonic() - held["since"], held["mode"])
            )
        else:
            _resync_if_far(i, sys_id)
        return True
    held = _held.get(sys_id)
    if held is None or held["mode"] != mode:
        _held[sys_id] = {"mode": mode, "since": time.monotonic()}
        print(
            "[mode-gate] UAV %s is in %s, not GUIDED -- its task is held and its "
            "bot kept on the aircraft" % (sys_id, mode)
        )
    # Live telemetry, so the bot rides the aircraft instead of freezing: the
    # switch to GUIDED then needs no catch-up at all. Throttled to
    # GPS_RESYNC_INTERVAL, like every other periodic correction.
    _resync_bot_position(i)
    # The hold is a gap in this bot's pacing clock; a dt measured across it
    # would move the bot by the whole hold in one step once it resumes.
    state.bot_step_last_time.pop(i, None)
    return False


def held_states():
    """{sys_id: "AUTO 23s"} for every UAV whose task is held (for the GCS)."""
    now = time.monotonic()
    return {
        int(sys_id): "%s %ds" % (entry["mode"], now - entry["since"])
        for sys_id, entry in _held.items()
    }


def forget(sys_id):
    """Drop any hold recorded for this UAV (it was removed or reconnected)."""
    _held.pop(int(sys_id), None)
    _last_gap_resync.pop(int(sys_id), None)
    _last_gap_check.pop(int(sys_id), None)
