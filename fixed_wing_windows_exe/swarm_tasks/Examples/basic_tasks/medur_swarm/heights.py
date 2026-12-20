"""Commanded height of every UAV, kept by UAV id -- there are no defaults.

A UAV has either a height the operator gave it ("different" = Change Altitude,
"same" = Same Altitude) or none. Heights are stored by UAV id, not by the UAV's
position in the connected list, so a UAV connecting, dropping out or being
re-added never moves another UAV's height.

A UAV with no height is never sent a made-up one. The first time the swarm has
to command it, its current height is captured and held until the operator
gives it one (or it disarms or is removed). The server refuses mission
commands for a UAV whose height was not given (height_guard), so holding only
covers what the swarm does on its own.

Height rule for "different": base + step * k, where k is the UAV's position
among the selected UAV ids sorted by id (nothing selected: every connected
UAV). The server computes the same rule (Xag-Server height_guard.ladder).

The operator's heights are saved to a file and loaded at start, so a swarm
restart does not lose them."""

import json
import os
import threading
import time

from medur_swarm import state

_lock = threading.RLock()
_path = None


def uav_id_at(i):
    try:
        return int(state.pos_array[i])
    except (IndexError, TypeError, ValueError):
        return None


def ladder(base, step, selected_ids, connected_ids):
    """{uav id: height} for a "different" command."""
    if selected_ids:
        targets = sorted({int(u) for u in selected_ids})
    else:
        targets = sorted({int(u) for u in connected_ids})
    return {u: float(base + step * k) for k, u in enumerate(targets)}


def describe(heights):
    if not heights:
        return "none"
    return ", ".join(f"UAV {u} -> {h:g} m" for u, h in sorted(heights.items()))


def operator_height(uav):
    """Height the operator gave this UAV id, or None."""
    with _lock:
        if state.same_alt_flag and state.same_height is not None:
            return float(state.same_height)
        h = state.uav_heights.get(int(uav))
        return None if h is None else float(h)


def commanded(i):
    """Height UAV index i flies: the operator's, else the one being held,
    else None. Never captures a new one."""
    uav = uav_id_at(i)
    if uav is None:
        return None
    h = operator_height(uav)
    if h is not None:
        return h
    with _lock:
        return state.held_heights.get(uav)


def height_for(i):
    """Height to send UAV index i. Like commanded(), but a UAV with no height
    at all gets its current height captured and held. None when even that is
    unknown (no telemetry): the caller then sends nothing."""
    uav = uav_id_at(i)
    if uav is None:
        return None
    try:
        vehicle = state.vehicles[i]
    except IndexError:
        vehicle = None
    h = operator_height(uav)
    if h is not None:
        return h
    with _lock:
        if vehicle is not None and not _armed(vehicle):
            # On the ground: nothing to hold, and a held height belongs to
            # one flight only.
            state.held_heights.pop(uav, None)
            return None
        held = state.held_heights.get(uav)
        if held is not None:
            return held
        alt = _current_alt(vehicle)
        if alt is None:
            return None
        state.held_heights[uav] = alt
    print(
        f"[height] UAV {uav}: no height set -- holding its current height "
        f"{alt:.0f} m. Send Change Altitude to set one."
    )
    return alt


def _armed(vehicle):
    try:
        return bool(vehicle.armed)
    except Exception:
        return True  # unknown: keep what is held


def _current_alt(vehicle):
    try:
        alt = vehicle.location.global_relative_frame.alt
    except Exception:
        return None
    return None if alt is None else round(float(alt), 1)


def set_heights(new):
    """Operator's "different": {uav id: height}. Leaving Same Altitude, every
    other UAV keeps the shared height it was flying, not an older one."""
    with _lock:
        if state.same_alt_flag:
            if state.same_height is not None:
                keep = set(state.uav_heights) | {
                    int(u) for u in state.pos_array if u is not None
                }
                for u in keep:
                    state.uav_heights[u] = float(state.same_height)
            state.same_alt_flag = False
        for u, h in new.items():
            state.uav_heights[int(u)] = float(h)
            state.held_heights.pop(int(u), None)
        _save()


def set_same(height):
    """Operator's "same": every UAV to one height."""
    with _lock:
        state.same_height = float(height)
        state.same_alt_flag = True
        state.held_heights.clear()
        _save()


def forget_held(uav):
    """A UAV left the swarm: a held height is not kept (an operator height is)."""
    with _lock:
        state.held_heights.pop(int(uav), None)


def snapshot():
    """For the replica / the server's height check."""
    with _lock:
        return {
            "heights": {str(u): h for u, h in sorted(state.uav_heights.items())},
            "same_height": state.same_height,
            "same_alt_flag": bool(state.same_alt_flag),
        }


# --- Saved across restarts --------------------------------------------------


def configure(path):
    global _path
    _path = path
    load()


def _save():
    if not _path:
        return
    data = dict(snapshot(), saved_at=time.time())
    try:
        os.makedirs(os.path.dirname(_path) or ".", exist_ok=True)
        tmp = _path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, _path)
    except OSError as e:
        print("[height] could not save the heights:", e)


def load():
    if not (_path and os.path.exists(_path)):
        return False
    try:
        with open(_path, encoding="utf-8") as f:
            data = json.load(f)
        loaded = {int(u): float(h) for u, h in (data.get("heights") or {}).items()}
        same_height = data.get("same_height")
        same_height = None if same_height is None else float(same_height)
        same = bool(data.get("same_alt_flag")) and same_height is not None
    except (OSError, ValueError, TypeError, AttributeError) as e:
        print("[height] saved heights unreadable, starting with none:", e)
        return False
    with _lock:
        state.uav_heights = loaded
        state.same_height = same_height
        state.same_alt_flag = same
    saved = time.strftime(
        "%Y-%m-%d %H:%M:%S", time.localtime(float(data.get("saved_at") or 0))
    )
    if same:
        print(f"[height] restored (saved {saved}): every UAV -> {same_height:g} m")
    else:
        print(f"[height] restored (saved {saved}): {describe(loaded)}")
    return True
