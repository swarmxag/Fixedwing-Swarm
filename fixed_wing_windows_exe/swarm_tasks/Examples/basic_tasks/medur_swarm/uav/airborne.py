"""Which UAVs may receive mission commands.

A UAV still on the ground (or climbing) must not be given a goal/search/split:
ArduPlane ignores a guided target outside GUIDED, so the task would sit there
and take the aircraft straight to that old target the moment it is switched to
GUIDED after takeoff.

Rule (is_airborne): armed AND (in GUIDED, or at/above its own takeoff height
minus config.TAKEOFF_REACHED_TOLERANCE_M). The takeoff heights come from the
server at takeoff ("takeoff_heights,{json}"). Without one for a UAV (e.g. the
swarm program restarted mid-flight) only GUIDED counts.

Two places use it:
  * utils.selected_swarm_indexes leaves non-airborne UAVs out of a command
    (selected ones, or "all" when nothing is selected);
  * every simple_goto checks may_command(i): the UAV was airborne when the
    current command was given (state.command_uavs) and is still armed. So a
    command that moves every bot (home, navigate, ...) never pulls in a UAV
    that took off after it started.
"""

import json

from medur_swarm import config, state


def _sys_id(i):
    try:
        return int(state.pos_array[i])
    except (IndexError, TypeError, ValueError):
        return None


def is_airborne(i):
    """True if UAV index i may be included in a new mission command."""
    if i >= len(state.vehicles) or _sys_id(i) is None:
        return False
    vehicle = state.vehicles[i]
    try:
        if not vehicle.armed:
            return False
        if vehicle.mode.name == "GUIDED":
            return True
        height = state.takeoff_heights.get(_sys_id(i))
        if height is None:
            return False
        alt = vehicle.location.global_relative_frame.alt
    except Exception:
        return False
    return alt is not None and alt >= float(height) - config.TAKEOFF_REACHED_TOLERANCE_M


def admit(indexes):
    """These UAV indexes were just given a command while airborne."""
    for i in indexes:
        sys_id = _sys_id(i)
        if sys_id is not None:
            state.command_uavs.add(sys_id)


def note_command_start():
    """Called once per dispatched command: record which UAVs are airborne now.
    Returns the sys_ids left out (printed for the operator)."""
    included, left_out = set(), []
    for i in range(len(state.pos_array)):
        sys_id = _sys_id(i)
        if sys_id is None:
            continue
        if is_airborne(i):
            included.add(sys_id)
        else:
            left_out.append(sys_id)
    state.command_uavs = included
    if left_out:
        names = ",".join(str(u) for u in sorted(left_out))
        print(f"[airborne] UAV {names} not airborne - not included in this command")
    return left_out


def may_command(i):
    """True if a guided target may be sent to UAV index i now."""
    if i >= len(state.vehicles) or _sys_id(i) not in state.command_uavs:
        return False
    try:
        return bool(state.vehicles[i].armed)
    except Exception:
        return False


def apply_takeoff_heights(payload):
    """`takeoff_heights,{"4": 150, ...}` from the server. Merged per UAV, so a
    later takeoff of other UAVs keeps the earlier ones. Returns True if the
    payload was this message."""
    if not payload.startswith(b"takeoff_heights,"):
        return False
    heights = json.loads(payload[len(b"takeoff_heights,"):].decode("utf-8"))
    for uav_id, height in heights.items():
        state.takeoff_heights[int(uav_id)] = float(height)
    print("[airborne] takeoff heights:", state.takeoff_heights)
    return True
