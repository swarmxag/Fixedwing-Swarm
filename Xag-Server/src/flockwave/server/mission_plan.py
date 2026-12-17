"""Plan Mission panel (GCS) -> flight controller mission transfer.

Separate from the older `X-AUTO-MISSION` upload so nothing that uses that one
changes. This module only WRITES and READS the mission stored on the flight
controller; it never arms, changes mode or starts anything.

Plan item (from the GCS):
    {"command": "WAYPOINT", "lat": 26.92, "lon": 70.86, "alt": 100,
     "frame": "relative", "p1": 0, "p2": 0, "p3": 0, "p4": 0}

On the flight controller, item 0 is HOME (ArduPilot overwrites it), so the
plan's first item is uploaded as seq 1, like Mission Planner does.
"""

import math
from typing import Any, Dict, List, Optional

from trio import TooSlowError, fail_after

from .ext.mavlink.automission import AutoMissionManager
from .ext.mavlink.enums import MAVFrame, MAVMissionResult, MAVMissionType
from .ext.mavlink.types import spec

# MAV_CMD ids of the commands the panel offers.
COMMANDS = {
    "WAYPOINT": 16,
    "LOITER_UNLIM": 17,
    "LOITER_TURNS": 18,
    "LOITER_TIME": 19,
    "RETURN_TO_LAUNCH": 20,
    "LAND": 21,
    "TAKEOFF": 22,
    "LOITER_TO_ALT": 31,
    "VTOL_TAKEOFF": 84,
    "VTOL_LAND": 85,
    "DO_CHANGE_SPEED": 178,
    "DO_LAND_START": 189,
}
COMMAND_NAMES = {v: k for k, v in COMMANDS.items()}

# Commands without a position: lat/lon are sent as 0.
NO_POSITION = {"RETURN_TO_LAUNCH", "DO_CHANGE_SPEED"}
# Commands that put the aircraft somewhere (geofence / terrain checked).
NAV_WITH_POSITION = {
    "WAYPOINT", "LOITER_UNLIM", "LOITER_TURNS", "LOITER_TIME", "LAND",
    "TAKEOFF", "LOITER_TO_ALT", "VTOL_TAKEOFF", "VTOL_LAND",
}

FRAMES = {
    "relative": int(MAVFrame.GLOBAL_RELATIVE_ALT),  # 3
    "absolute": int(MAVFrame.GLOBAL),  # 0
    "terrain": 10,  # MAV_FRAME_GLOBAL_TERRAIN_ALT
}
FRAME_NAMES = {v: k for k, v in FRAMES.items()}
FRAME_NAMES.update({6: "relative", 5: "absolute", 11: "terrain"})  # *_INT variants

_MISSION = MAVMissionType.MISSION


class PlanError(ValueError):
    """The plan is invalid; the message is shown to the operator."""


def _num(item, key, default=0.0):
    value = item.get(key, default)
    try:
        value = float(value)
    except (TypeError, ValueError):
        raise PlanError("%s is not a number: %r" % (key, value)) from None
    if not math.isfinite(value):
        raise PlanError("%s is not a number: %r" % (key, value))
    return value


def build_items(plan: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Validate the GCS plan and turn it into MISSION_ITEM_INT fields,
    including the home placeholder at seq 0."""
    if not plan:
        raise PlanError("the plan is empty")
    items = []
    for index, raw in enumerate(plan, start=1):
        name = str(raw.get("command", "")).upper()
        if name not in COMMANDS:
            raise PlanError("item %d: unknown command %r" % (index, raw.get("command")))
        frame = str(raw.get("frame", "relative")).lower()
        if frame not in FRAMES:
            raise PlanError("item %d: unknown frame %r" % (index, raw.get("frame")))
        lat, lon = _num(raw, "lat"), _num(raw, "lon")
        if name in NO_POSITION:
            lat = lon = 0.0
        elif not (-90 <= lat <= 90 and -180 <= lon <= 180) or (lat == 0 and lon == 0):
            raise PlanError("item %d (%s): invalid position" % (index, name))
        items.append({
            "command": COMMANDS[name],
            "frame": FRAMES[frame],
            "param1": _num(raw, "p1"),
            "param2": _num(raw, "p2"),
            "param3": _num(raw, "p3"),
            "param4": _num(raw, "p4"),
            "x": int(round(lat * 1e7)),
            "y": int(round(lon * 1e7)),
            "z": _num(raw, "alt"),
        })
    first = next((i for i in items if i["x"] or i["y"]), items[0])
    home = {
        "command": COMMANDS["WAYPOINT"], "frame": FRAMES["absolute"],
        "param1": 0.0, "param2": 0.0, "param3": 0.0, "param4": 0.0,
        "x": first["x"], "y": first["y"], "z": 0.0,
    }
    return [home] + items


def item_to_plan(msg) -> Dict[str, Any]:
    """MISSION_ITEM_INT from the flight controller -> GCS plan item."""
    return {
        "command": COMMAND_NAMES.get(msg.command, "CMD_%d" % msg.command),
        "frame": FRAME_NAMES.get(msg.frame, "frame_%d" % msg.frame),
        "lat": msg.x / 1e7,
        "lon": msg.y / 1e7,
        "alt": float(msg.z),
        "p1": float(msg.param1),
        "p2": float(msg.param2),
        "p3": float(msg.param3),
        "p4": float(msg.param4),
    }


def _same(sent: Dict[str, Any], got: Dict[str, Any]) -> bool:
    """Read-back check of one item (seq >= 1). Float32 on the wire."""
    if COMMANDS.get(got["command"]) != sent["command"]:
        return False
    for i in range(1, 5):
        if abs(got["p%d" % i] - sent["param%d" % i]) > 0.05:
            return False
    # No position: the flight controller stores no frame/lat/lon/alt for these
    # and reads them back as absolute 0/0/0 (RTL flies at RTL_ALTITUDE).
    if COMMAND_NAMES[sent["command"]] in NO_POSITION:
        return True
    if FRAMES.get(got["frame"]) != sent["frame"]:
        return False
    if abs(got["lat"] * 1e7 - sent["x"]) > 1 or abs(got["lon"] * 1e7 - sent["y"]) > 1:
        return False
    return abs(got["alt"] - sent["z"]) <= 0.05


async def _exchange(sender, message, replies, timeout, retries):
    while True:
        try:
            with fail_after(timeout):
                return await sender(message, wait_for_one_of=replies)
        except TooSlowError:
            if retries <= 0:
                raise TooSlowError("the UAV did not answer the mission transfer") from None
            retries -= 1


async def upload(uav, items: List[Dict[str, Any]]) -> None:
    """Write the items (seq 0 = home) to the flight controller. The UAV asks
    for each item itself (MISSION_REQUEST or MISSION_REQUEST_INT); ends on
    its MISSION_ACK."""
    sender = AutoMissionManager.for_uav(uav)._sender
    replies = {
        "req": spec.mission_request(mission_type=_MISSION),
        "req_int": spec.mission_request_int(mission_type=_MISSION),
        "ack": spec.mission_ack(mission_type=_MISSION),
    }
    message = spec.mission_count(count=len(items), mission_type=_MISSION)
    first = True
    while True:
        # Re-send the count if lost; items are re-requested by the UAV itself.
        key, reply = await _exchange(sender, message, replies, 1.5 if first else 5, 5 if first else 0)
        first = False
        if key == "ack":
            if reply.type != MAVMissionResult.ACCEPTED:
                raise RuntimeError("the UAV refused the mission (MAV_MISSION_RESULT %s)" % reply.type)
            return
        seq = reply.seq
        if not 0 <= seq < len(items):
            raise RuntimeError("the UAV asked for item %d of %d" % (seq, len(items)))
        message = spec.mission_item_int(
            seq=seq, mission_type=_MISSION, current=0, autocontinue=1, **items[seq]
        )


async def download(uav) -> List[Dict[str, Any]]:
    """Read the mission stored on the flight controller (without home)."""
    sender = AutoMissionManager.for_uav(uav)._sender
    ack = {"ack": spec.mission_ack(mission_type=_MISSION)}
    key, reply = await _exchange(
        sender,
        spec.mission_request_list(mission_type=_MISSION),
        dict(ack, count=spec.mission_count(mission_type=_MISSION)),
        1.5, 5,
    )
    if key == "ack":
        raise RuntimeError("the UAV refused to send its mission (MAV_MISSION_RESULT %s)" % reply.type)
    out = []
    for seq in range(reply.count):
        key, item = await _exchange(
            sender,
            spec.mission_request_int(seq=seq, mission_type=_MISSION),
            dict(ack, item=spec.mission_item_int(seq=seq, mission_type=_MISSION)),
            0.5, 5,
        )
        if key == "ack":
            raise RuntimeError("mission download interrupted at item %d" % seq)
        if seq > 0:  # seq 0 is home
            out.append(item_to_plan(item))
    try:
        await sender(spec.mission_ack(type=MAVMissionResult.ACCEPTED, mission_type=_MISSION))
    except Exception:
        pass  # we already have everything
    return out


async def upload_and_verify(uav, plan: List[Dict[str, Any]]) -> Dict[str, Any]:
    items = build_items(plan)
    await upload(uav, items)
    got = await download(uav)
    sent = items[1:]
    if len(got) != len(sent):
        return {"ok": False, "reason": "verify_failed",
                "detail": "UAV holds %d items, %d were sent" % (len(got), len(sent))}
    for index, (s, g) in enumerate(zip(sent, got), start=1):
        if not _same(s, g):
            return {"ok": False, "reason": "verify_failed",
                    "detail": "item %d differs after upload: %s" % (index, g)}
    return {"ok": True, "items": len(sent)}


async def set_current(uav, seq: int, command: Optional[str] = None) -> Dict[str, Any]:
    """Mission Planner's "Set WP": make item `seq` (1 = first plan item) the
    current mission item. A UAV in AUTO flies to it now; in any other mode it
    is where AUTO starts / resumes. Never changes mode, speed or the mission.

    With `command`, the item is read back first and nothing is sent if the
    UAV holds a different command there (the table no longer matches the
    mission on the UAV). Succeeds only when the UAV reports MISSION_CURRENT
    with `seq`."""
    if isinstance(seq, bool) or not isinstance(seq, int) or seq < 1:
        return {"ok": False, "reason": "invalid", "detail": "item must be a whole number >= 1, got %r" % (seq,)}
    sender = AutoMissionManager.for_uav(uav)._sender

    if command:
        try:
            key, item = await _exchange(
                sender,
                spec.mission_request_int(seq=seq, mission_type=_MISSION),
                {"item": spec.mission_item_int(seq=seq, mission_type=_MISSION),
                 "ack": spec.mission_ack(mission_type=_MISSION)},
                0.5, 5,
            )
        except TooSlowError:
            return {"ok": False, "reason": "error", "detail": "the UAV did not send item %d" % seq}
        if key == "ack":  # refused: no such item
            return {"ok": False, "reason": "mismatch", "detail": "the UAV has no item %d" % seq}
        got = COMMAND_NAMES.get(item.command, "CMD_%d" % item.command)
        if got != str(command).upper():
            return {"ok": False, "reason": "mismatch",
                    "detail": "item %d on the UAV is %s, not %s" % (seq, got, command)}

    try:
        await _exchange(
            sender,
            spec.mission_set_current(seq=seq),
            {"current": spec.mission_current(seq=seq)},
            1.0, 2,
        )
    except TooSlowError:
        return {"ok": False, "reason": "error", "detail": "the UAV did not switch to item %d" % seq}
    return {"ok": True, "seq": seq}


# -- terrain check -----------------------------------------------------------

def _destination(lat, lon, bearing_deg, dist_m):
    r = 6371008.8
    b, d = math.radians(bearing_deg), dist_m / r
    p1, l1 = math.radians(lat), math.radians(lon)
    p2 = math.asin(math.sin(p1) * math.cos(d) + math.cos(p1) * math.sin(d) * math.cos(b))
    l2 = l1 + math.atan2(math.sin(b) * math.sin(d) * math.cos(p1), math.cos(d) - math.sin(p1) * math.sin(p2))
    return math.degrees(p2), math.degrees(l2)


def _haversine(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 2 * 6371008.8 * math.asin(min(1.0, math.sqrt(a)))


def _bearing(lat1, lon1, lat2, lon2):
    p1, p2, dl = math.radians(lat1), math.radians(lat2), math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return math.degrees(math.atan2(y, x)) % 360


def terrain_problems(plan, home, elevation, margin_m, step_m=50.0) -> List[str]:
    """Places where the plan flies closer than `margin_m` to the terrain.

    plan: GCS items; home: (lat, lon) the relative altitudes refer to;
    elevation(lat, lon) -> m AMSL or None. Legs between positioned items are
    sampled every `step_m` at the altitude linearly interpolated between
    them. Terrain-frame items are flown at that height above ground, so only
    a height below the margin is reported for them. Unknown terrain is
    reported too: no data is not "safe"."""
    home_elev = elevation(*home)
    if home_elev is None:
        return ["no terrain data at the home position %.6f, %.6f" % home]
    problems, prev = [], None
    for index, item in enumerate(plan, start=1):
        name = str(item.get("command", "")).upper()
        if name not in NAV_WITH_POSITION:
            continue
        lat, lon, alt = float(item["lat"]), float(item["lon"]), float(item.get("alt", 0))
        frame = str(item.get("frame", "relative")).lower()
        if frame == "terrain":
            if alt < margin_m:
                problems.append("item %d: %.0f m above terrain is below the %.0f m margin" % (index, alt, margin_m))
            prev = None  # leg AMSL unknown in advance
            continue
        amsl = alt + (home_elev if frame == "relative" else 0.0)
        points = [(lat, lon, amsl)]
        if prev is not None:
            dist = _haversine(prev[0], prev[1], lat, lon)
            brg = _bearing(prev[0], prev[1], lat, lon)
            n = int(dist // step_m)
            for k in range(1, n + 1):
                f = k * step_m / dist
                plat, plon = _destination(prev[0], prev[1], brg, k * step_m)
                points.append((plat, plon, prev[2] + f * (amsl - prev[2])))
        for plat, plon, pamsl in points:
            ground = elevation(plat, plon)
            if ground is None:
                problems.append("item %d: no terrain data near %.6f, %.6f" % (index, plat, plon))
                break
            if pamsl - ground < margin_m:
                problems.append(
                    "item %d: %.0f m above terrain near %.6f, %.6f (margin %.0f m)"
                    % (index, pamsl - ground, plat, plon, margin_m)
                )
                break
        prev = (lat, lon, amsl)
    return problems


async def check_terrain(uav, plan) -> Optional[List[str]]:
    """Terrain problems of `plan` for `uav`, or None if terrain checking is
    not available on this server. Home = the UAV's autopilot home, else the
    first positioned item."""
    from .ext import terrain
    from . import terrain_safety

    mgr = terrain._get_terrain_manager()
    status = getattr(uav, "status", None)
    home = None
    if status is not None and getattr(status, "homeLat", None) and getattr(status, "homeLon", None):
        home = (float(status.homeLat), float(status.homeLon))
    if home is None:
        first = next((i for i in plan if str(i.get("command", "")).upper() in NAV_WITH_POSITION), None)
        if first is None:
            return []
        home = (float(first["lat"]), float(first["lon"]))

    # Make sure every SRTM tile the plan touches is on disk (may download).
    positioned = [i for i in plan if str(i.get("command", "")).upper() in NAV_WITH_POSITION]
    for lat, lon in [home] + [(float(i["lat"]), float(i["lon"])) for i in positioned]:
        await terrain._ensure_tile_ready(mgr, lat, lon)

    margin = terrain_safety.tracker.safety_margin
    return terrain_problems(plan, home, mgr.get_cached_elevation, margin)
