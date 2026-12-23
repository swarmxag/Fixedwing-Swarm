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
"""

import time

from medur_swarm import config, state
from medur_swarm.uav.telemetry import _resync_bot_position, reanchor

# sys_id -> {"mode": name, "since": monotonic time} while that UAV is held.
_held = {}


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


def ready(i):
    """True if bot i may be driven this tick. Call it from the thread that
    owns bot i's movement -- it may move the bot onto its aircraft."""
    if not config.MODE_GATE_ENABLED:
        return True
    sys_id = _sys_id(i)
    if sys_id is None:
        return True
    mode = _mode_name(i)
    if mode is None:
        # No telemetry to judge by: behave exactly as before this existed.
        return True
    if mode == "GUIDED":
        held = _held.pop(sys_id, None)
        if held is not None:
            reanchor(i, "back in GUIDED after %s" % held["mode"])
            print(
                "[mode-gate] UAV %s in GUIDED after %.0fs in %s -- mission resumes"
                % (sys_id, time.monotonic() - held["since"], held["mode"])
            )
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
