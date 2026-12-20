"""The loiter radius of each aircraft: its own WP_LOITER_RAD, nothing else.

Every loiter radius the swarm computer uses -- the goal / auto-goal circle, the
handoff to it, the look-ahead distance, the fence check, the final fly-by test,
the legacy circle formations -- comes from here.

The value is the aircraft's parameter as dronekit holds it: downloaded from the
aircraft at connect, and replaced by every PARAM_VALUE that aircraft sends
(ArduPilot answers every write -- the GCS radius setting, Mission Planner --
with one). own_link keeps another UAV's PARAM_VALUE out of it.

There is no default, no radius typed in the GCS and no radius remembered from an
earlier command. When the aircraft's value is not known the answer is None and
the caller does not guess: it sends nothing new, or refuses the command.
"""

import time

from medur_swarm import state

PARAM = "WP_LOITER_RAD"
WARN_INTERVAL_S = 10.0

_last_warn = {}  # UAV index -> monotonic time of the last "unknown" warning


def _warn_unknown(i):
    if not state.master_flag:
        return  # no aircraft on this computer: nothing to warn about
    now = time.monotonic()
    if now - _last_warn.get(i, -WARN_INTERVAL_S) < WARN_INTERVAL_S:
        return
    _last_warn[i] = now
    try:
        uav = state.pos_array[i]
    except (IndexError, TypeError):
        uav = f"index {i}"
    print(
        f"[loiter] UAV {uav}: {PARAM} not known from the aircraft -- "
        "nothing that needs the loiter radius is sent for it"
    )


def _read(params):
    """The cached value, without waiting: dronekit's parameters[...] blocks
    until the WHOLE parameter list has downloaded (up to 30 s, then raises),
    which would stall every bot on the runner thread. get(wait_ready=False)
    only looks at what has arrived. Plain dicts (tests) take the [] path."""
    try:
        return params.get(PARAM, wait_ready=False)
    except TypeError:
        return params[PARAM]


def signed_radius_m(i):
    """UAV index i's own WP_LOITER_RAD, signed (negative = anticlockwise), or
    None if the aircraft's value is not known (or is 0)."""
    try:
        value = float(_read(state.vehicles[i].parameters))
    except Exception:
        value = None
    if value is None or value != value or abs(value) < 1.0:
        _warn_unknown(i)
        return None
    return value


def radius_m(i):
    """|WP_LOITER_RAD| of UAV index i in metres, or None if not known."""
    value = signed_radius_m(i)
    return None if value is None else abs(value)


def direction(i):
    """1 (clockwise) / -1 (anticlockwise) from the sign of WP_LOITER_RAD, the
    way ArduPlane reads it, or None if not known."""
    value = signed_radius_m(i)
    if value is None:
        return None
    return 1 if value > 0 else -1


def largest_radius_m(indexes):
    """The largest loiter radius of these UAVs, or None if any one of them is
    not known (a check made with a smaller radius than one aircraft really
    flies is no check)."""
    radii = [radius_m(i) for i in indexes]
    if not radii or any(r is None for r in radii):
        return None
    return max(radii)
