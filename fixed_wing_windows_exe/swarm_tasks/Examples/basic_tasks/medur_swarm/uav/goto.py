"""Rate-limited GUIDED position commands.

Every dronekit simple_goto() is a MISSION_ITEM (current=2), and ArduPlane
answers each one in set_guided_WP() by resetting its altitude target to the
aircraft's CURRENT altitude (Plane 4.5.6 commands.cpp:90). TECS, run at
10 Hz by update_alt(), reads that reset target before adjust_altitude_target()
puts the real one back, so a position resent on every ~0.1 s tick holds the
height demand at the present altitude and the climb stalls -- whether the
height came with the position or from MAV_CMD_GUIDED_CHANGE_ALTITUDE.

SITL, Plane 4.5.6, WP_LOITER_RAD 300, climb 100 -> 200 m with
MAV_CMD_GUIDED_CHANGE_ALTITUDE while circling one GUIDED point:
    no position resend         4.70 m/s
    resend every 0.1 s         3.8 m gained in 240 s
    resend every 1.0 s         4.49 m/s

So the per-tick loops send through here: at most one position per UAV every
config.GOTO_MIN_INTERVAL_S. A skipped target is not lost -- those loops call
again on their next tick with the latest one. A changed altitude is sent at
once, and one-shot callers (nothing would resend for them) pass force=True.
"""

import threading
import time
import weakref

from medur_swarm import config

_lock = threading.Lock()
# vehicle -> (monotonic time of the last send, altitude it carried). Weak, so
# a reconnected UAV (new Vehicle object) starts fresh and nothing leaks.
_last = weakref.WeakKeyDictionary()


def send_goto(vehicle, location, force=False):
    """vehicle.simple_goto(location), at most once per vehicle every
    config.GOTO_MIN_INTERVAL_S unless `force` or the altitude changed.
    Returns True when it was sent."""
    alt = getattr(location, "alt", None)
    now = time.monotonic()
    with _lock:
        last = _last.get(vehicle)
        if (
            not force
            and last is not None
            and now - last[0] < config.GOTO_MIN_INTERVAL_S
            and last[1] == alt
        ):
            return False
        _last[vehicle] = (now, alt)
    vehicle.simple_goto(location)
    return True
