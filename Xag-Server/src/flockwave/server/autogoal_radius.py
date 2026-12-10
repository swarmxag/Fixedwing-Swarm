"""'Automate Goals' loiter radii, read ONCE from the aircraft.

When the operator presses Automate Goals, the server reads WP_LOITER_RAD from
every target UAV, all at the same time, with a short retry budget (2 attempts,
0.7 s each). The swarm then lays out the circles with each UAV's real radius
and direction (the sign) instead of the radius typed in the GCS. If any target
cannot be read, or reads 0, the command is refused and nothing is sent.

The layouts sent are remembered here, so a radius change from the GCS settings
can be checked against the geofence BEFORE WP_LOITER_RAD is written (the swarm
re-spaces the group with the new radius). This memory is conservative: a UAV
stays in it until a new auto-goal or plain goal names it or a stop clears all,
even if another command took it off auto-goal in between -- at worst a radius
change is refused that would have been safe. A radius changed elsewhere
(Mission Planner) is not seen here; the operator re-sends Automate Goals.
"""

import copy
import json

from trio import move_on_after, open_nursery

from . import fence_guard

REFUSED = "loiter_radius_unread"
PARAM = "WP_LOITER_RAD"
READ_RETRIES = 1  # one resend: 2 attempts x 0.7 s = 1.4 s worst case
READ_CAP_S = 2.0  # hard stop for the whole parallel read, whatever happens

_layouts = []  # [{"coords": [[lon, lat]], "ids": [int], "radii": {int: signed},
#               "bearing": float, "margin": float}]


def refusal(text):
    return "%s|Command not sent: %s" % (REFUSED, text)


async def _read_one(uav):
    try:
        return await uav.get_parameter(PARAM, retries=READ_RETRIES)
    except TypeError:
        # A driver without the retries argument (e.g. virtual UAVs).
        return await uav.get_parameter(PARAM)


async def read_loiter_radii(uavs_by_id, ids):
    """Reads WP_LOITER_RAD of every UAV in `ids` in parallel.

    uavs_by_id: {int id: server UAV object}. Returns (radii, refusal):
    radii is {id: signed radius} (negative = anticlockwise) and refusal is
    None, or radii is None and refusal is the text for the GUI."""
    values = {}
    errors = {}

    async def read(uav_id, uav):
        try:
            values[uav_id] = float(await _read_one(uav))
        except Exception as e:  # TooSlowError, link down, bad reply
            errors[uav_id] = e

    missing = [u for u in ids if u not in uavs_by_id]
    if missing:
        return None, refusal(
            "UAV %s is not connected to the server -- its loiter radius could "
            "not be read" % ", ".join(str(u) for u in missing)
        )
    with move_on_after(READ_CAP_S):
        async with open_nursery() as nursery:
            for uav_id in ids:
                nursery.start_soon(read, uav_id, uavs_by_id[uav_id])
    unread = [u for u in ids if u not in values]
    if unread:
        for u in unread:
            print("[autogoal] %s of UAV %s not read: %r" % (PARAM, u, errors.get(u, "timeout")))
        return None, refusal(
            "Loiter radius of UAV %s could not be read. Check the link and "
            "send again." % ", ".join(str(u) for u in unread)
        )
    zero = [u for u in ids if values[u] != values[u] or abs(values[u]) < 1.0]
    if zero:
        return None, refusal(
            "Loiter radius of UAV %s is 0. Set a loiter radius first."
            % ", ".join(str(u) for u in zero)
        )
    print("[autogoal] %s read once:" % PARAM, {u: values[u] for u in ids})
    return {u: values[u] for u in ids}, None


def radius_table(radii, ids):
    """The radius field of the autogoal message: {"<id>": signed radius} in
    swarm slot order. No '_' in it, so the message fields are unchanged."""
    return json.dumps({str(u): radii[u] for u in ids}, separators=(",", ":"))


def radii_in_order(radii, ids):
    return [abs(radii[u]) for u in ids]


# --- remembered layouts (radius change from the GCS settings) -------------


def forget(ids=None):
    """Takes `ids` (ints) out of the remembered layouts; None forgets all."""
    global _layouts
    if ids is None:
        _layouts = []
        return
    taken = set(ids)
    for layout in _layouts:
        layout["ids"] = [u for u in layout["ids"] if u not in taken]
    _layouts = [l for l in _layouts if l["ids"]]


def remember(gui_coords, ids, radii, bearing, margin):
    """Called once the autogoal command was sent."""
    forget(ids)  # a UAV belongs to one group only, as on the swarm
    _layouts.append(
        {
            "coords": copy.deepcopy(gui_coords),
            "ids": list(ids),
            "radii": dict(radii),
            "bearing": bearing,
            "margin": margin,
        }
    )


def _with_change(layout, changed, signed_radius):
    radii = dict(layout["radii"])
    for u in layout["ids"]:
        if u in changed:
            radii[u] = float(signed_radius)
    return radii


def check_radius_change(ids, signed_radius):
    """None if setting `signed_radius` on `ids` keeps every remembered
    auto-goal layout they are on inside the geofence, else the refusal."""
    changed = set(ids)
    for layout in _layouts:
        if not changed & set(layout["ids"]):
            continue
        radii = _with_change(layout, changed, signed_radius)
        refused = fence_guard.check_autogoal(
            layout["coords"],
            len(layout["ids"]),
            radii_in_order(radii, layout["ids"]),
            layout["bearing"],
            layout["margin"],
        )
        if refused:
            return refused
    return None


def note_radius_change(ids, signed_radius):
    """WP_LOITER_RAD was written: keep the remembered radii in step."""
    changed = set(ids)
    for layout in _layouts:
        layout["radii"] = _with_change(layout, changed, signed_radius)
