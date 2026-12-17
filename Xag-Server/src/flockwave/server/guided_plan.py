"""Guided plan (Plan Mission panel, "Guided mission"): a stored list of the
ordinary swarm commands, played one after another by the plan runner that
sits next to the swarm program (fixed_wing_windows_exe/.../medur_plan_runner).

This module is new and separate: it only CALLS existing code (the same
payload formats the GCS buttons send, fence_guard / height_guard checks, the
takeoff-height table, the driver's return-to-home), it changes none of it.

    GCS item                          runner step (payload = what the GCS sends today)
    TAKEOFF {lat,lon,alt,alt_diff}    server step: the GCS sends its normal arm +
                                      X-UAV-TAKEOFF, the server waits until every
                                      UAV reached its takeoff height
    WAYPOINT {lat,lon}                goal_[[lat,lon]]_1_0_[ids]          until completed
    LOITER_UNLIM {lat,lon,direction}  goal_[[lat,lon]]_<+-1>_<r>_[ids]    until Continue
    SEARCH {lat,lon,coverage,gridspacing}
                                      search,lat,lon,n,grid,cov,[ids]     until completed
    SPLIT {centers,coverage,gridspacing}
                                      split_[[lat,lon]..]_[ids]_grid_cov  until completed
    ALTITUDE {mode,alt,alt_diff}      same,alt | different,alt,diff,[ids] until completed
    RTL                               server step: return-to-home of the plan's UAVs

Where it runs: single-laptop mode -> the runner on this laptop (started here
if needed); onboard mode -> the runner of the active master computer (the plan
is loaded on every computer so a newly promoted master can resume it).
"""

import json
import math
import os
import socket
import subprocess
import threading
import time
import uuid
from typing import Any, Dict, List, Optional

PLAN_PORT = int(os.environ.get("PLAN_RUNNER_PORT", 12030))
AIRBORNE_TOLERANCE_M = 5.0
TAKEOFF_TIMEOUT_S = 300.0
STEP_TIMEOUT_S = {"goal": 1800, "search": 7200, "split": 7200, "altitude": 600}

FLYING = {"WAYPOINT", "LOITER_UNLIM", "SEARCH", "SPLIT"}
TYPES = FLYING | {"TAKEOFF", "ALTITUDE", "RTL"}


class PlanError(ValueError):
    """Shown to the operator; nothing was sent."""


def _f(item, key, index, positive=False):
    try:
        value = float(item[key])
    except (KeyError, TypeError, ValueError):
        raise PlanError("step %d: %s is missing or not a number" % (index, key)) from None
    if not math.isfinite(value) or (positive and value <= 0):
        raise PlanError("step %d: %s must be %s" % (index, key, "> 0" if positive else "a number"))
    return value


def _whole(item, key, index, positive=False):
    """A value the swarm program reads with int() (heights, height steps, grid,
    area): sent as "100" like the GCS buttons do, never "100.0"."""
    value = _f(item, key, index, positive)
    if not value.is_integer():
        raise PlanError("step %d: %s must be a whole number (m)" % (index, key))
    return int(value)


def _plain(value):
    """100.0 -> 100 (as the GCS sends it); 100.5 stays 100.5."""
    return int(value) if float(value).is_integer() else value


def _latlon(item, index):
    lat, lon = _f(item, "lat", index), _f(item, "lon", index)
    if not (-90 <= lat <= 90 and -180 <= lon <= 180) or (lat == 0 and lon == 0):
        raise PlanError("step %d: invalid position" % index)
    return [lat, lon]


def build(items: List[Dict[str, Any]], uav_ids: List[Any]) -> Dict[str, Any]:
    """Validate the GCS plan and build the runner plan. Raises PlanError."""
    if not items:
        raise PlanError("the plan is empty")
    try:
        gcs_ids = {int(u): str(u) for u in uav_ids}  # 1 -> "01" (GCS ids are padded)
        ids = sorted(gcs_ids)
    except (TypeError, ValueError):
        raise PlanError("invalid UAV ids %r" % (uav_ids,)) from None
    if not ids:
        raise PlanError("no UAVs for the plan")
    ids_json = json.dumps(ids)

    steps, takeoff = [], None
    seen_altitude = False
    for index, item in enumerate(items, start=1):
        kind = str(item.get("type", "")).upper()
        if kind not in TYPES:
            raise PlanError("step %d: unknown step %r" % (index, item.get("type")))
        if kind == "TAKEOFF" and index != 1:
            raise PlanError("TAKEOFF can only be the first step")
        if kind == "RTL" and index != len(items):
            raise PlanError("RTL can only be the last step")
        label = "%d %s" % (index, kind)

        if kind == "TAKEOFF":
            takeoff = {
                "coords": _latlon(item, index),
                "alt": _f(item, "alt", index, positive=True),
                "alt_diff": _f(item, "alt_diff", index),
            }
            if takeoff["alt_diff"] < 0:
                raise PlanError("step 1: height difference must be 0 or more")
            steps.append({"label": label, "kind": "server", "action": "takeoff"})
            continue
        if kind == "RTL":
            steps.append({"label": label, "kind": "server", "action": "rtl"})
            continue
        if kind in FLYING and takeoff is not None and not seen_altitude:
            # The swarm flies the heights the operator gave ("same"/"different");
            # after a takeoff the server's height gate wants them first too.
            raise PlanError("step %d: add an ALTITUDE step between TAKEOFF and the first %s" % (index, kind))

        if kind == "WAYPOINT":
            point = _latlon(item, index)
            payload = "goal_%s_1_0_%s" % (json.dumps([point]), ids_json)
            step = {"payload": payload, "wait": "completed", "timeout_s": STEP_TIMEOUT_S["goal"],
                    "check": {"points": [point]}}
        elif kind == "LOITER_UNLIM":
            point = _latlon(item, index)
            radius = _plain(_f(item, "radius", index, positive=True))
            direction = -1 if str(item.get("direction", "cw")).lower().startswith(("a", "ccw")) else 1
            payload = "goal_%s_%d_%s_%s" % (json.dumps([point]), direction, json.dumps(radius), ids_json)
            step = {"payload": payload, "wait": "continue", "check": {"loiter": [point], "radius": radius}}
        elif kind == "SEARCH":
            point = _latlon(item, index)
            coverage = _whole(item, "coverage", index, positive=True)
            grid = _whole(item, "gridspacing", index, positive=True)
            payload = "search,%s,%s,%d,%s,%s,%s" % (
                point[0], point[1], len(ids), json.dumps(grid), json.dumps(coverage), ids_json)
            step = {"payload": payload, "wait": "completed", "timeout_s": STEP_TIMEOUT_S["search"],
                    "check": {"areas": [point], "coverage": coverage}}
        elif kind == "SPLIT":
            centers = [_latlon({"lat": c[0], "lon": c[1]}, index) for c in item.get("centers") or []]
            if not centers:
                raise PlanError("step %d: SPLIT needs at least one centre" % index)
            coverage = _whole(item, "coverage", index, positive=True)
            grid = _whole(item, "gridspacing", index, positive=True)
            payload = "split_%s_%s_%s_%s" % (json.dumps(centers), ids_json, json.dumps(grid), json.dumps(coverage))
            step = {"payload": payload, "wait": "completed", "timeout_s": STEP_TIMEOUT_S["split"],
                    "check": {"areas": centers, "coverage": coverage}}
        else:  # ALTITUDE
            mode = str(item.get("mode", "different")).lower()
            alt = _whole(item, "alt", index, positive=True)
            if mode == "same":
                payload, guard = "same,%s" % json.dumps(alt), {"same": alt}
            else:
                diff = _whole(item, "alt_diff", index)
                payload = "different,%s,%s,%s" % (json.dumps(alt), json.dumps(diff), ids_json)
                guard = {"different": [alt, diff]}
            step = {"payload": payload, "wait": "completed", "timeout_s": STEP_TIMEOUT_S["altitude"],
                    "guard": guard}
            seen_altitude = True
        steps.append(dict(step, label=label, kind="swarm"))

    return {"plan_id": uuid.uuid4().hex[:12], "uav_ids": ids, "gcs_ids": gcs_ids,
            "takeoff": takeoff, "steps": steps}


def fence_refusal(plan) -> Optional[str]:
    """The existing server fence checks (fence_guard), for every step."""
    from . import fence_guard

    for step in plan["steps"]:
        c = step.get("check") or {}
        refused = None
        if "points" in c:
            refused = fence_guard.check_points(c["points"], step["label"])
        elif "loiter" in c:
            refused = fence_guard.check_points(c["loiter"], step["label"]) or \
                fence_guard.check_loiter(c["loiter"], c["radius"], step["label"])
        elif "areas" in c:
            refused = fence_guard.check_areas(c["areas"], c["coverage"], step["label"])
        if refused:
            return refused
    return None


# -- runner link ---------------------------------------------------------------

def request(ip, op, timeout=0.5, retries=4, **fields) -> Optional[Dict[str, Any]]:
    """One request to a plan runner; the same request id on every retry, so a
    retransmitted "continue" is applied once."""
    rid = uuid.uuid4().hex
    packet = json.dumps(dict(fields, op=op, rid=rid), separators=(",", ":")).encode("utf-8")
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(timeout)
    try:
        for _ in range(retries):
            try:
                sock.sendto(packet, (ip, PLAN_PORT))
                while True:
                    data, _ = sock.recvfrom(65535)
                    reply = json.loads(data.decode("utf-8"))
                    if isinstance(reply, dict) and reply.get("rid") == rid:
                        return reply
            except socket.timeout:
                continue
            except (OSError, ValueError):
                time.sleep(timeout)
        return None
    finally:
        sock.close()


def runner_targets():
    """(master runner ip or None, every runner ip) from the node table."""
    from .swarm_link import ROUTER

    if ROUTER.legacy:
        return "127.0.0.1", ["127.0.0.1"]
    nodes = ROUTER.nodes
    master = ROUTER.master
    return (nodes[master]["ip"] if master in nodes else None), [n["ip"] for n in nodes.values()]


def ensure_local_runner(wait_s=15.0) -> bool:
    """Single-laptop mode: start the plan runner on this laptop if it does
    not answer (next to the swarm program, like run_server_exe does)."""
    if request("127.0.0.1", "status", retries=1) is not None:
        return True
    from .swarm_autoscript import FIXED_WING_PYTHON, FIXED_WING_SCRIPT

    swarm_exe = os.environ.get("FIXED_WING_EXE")
    exe = os.environ.get("PLAN_RUNNER_EXE") or (
        os.path.join(os.path.dirname(swarm_exe), "medur_plan_runner.exe") if swarm_exe else None)
    if exe:
        cmd, cwd = [exe], os.path.dirname(exe)
    else:
        script = os.path.join(os.path.dirname(FIXED_WING_SCRIPT), "medur_plan_runner.py")
        cmd, cwd = [FIXED_WING_PYTHON, script], os.path.dirname(script)
    if not os.path.exists(cmd[-1]):
        print("[guided-plan] plan runner not found:", cmd[-1])
        return False
    print("[guided-plan] starting the plan runner:", cmd)
    subprocess.Popen(cmd, cwd=cwd, creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))
    end = time.time() + wait_s
    while time.time() < end:
        if request("127.0.0.1", "status", retries=1) is not None:
            return True
        time.sleep(0.5)
    return False


# -- the service ---------------------------------------------------------------

class GuidedPlanService:
    def __init__(self):
        self.plan = None
        self.status = None  # last runner status (+ server notes)
        self.note = ""  # what the server itself is doing (takeoff wait, RTL)
        self._monitor = False
        self._phase_started = {}  # step index -> time the server step began
        self._rtl_done = set()
        self._guard_noted = set()
        self._last_step = None  # last step the master reported for self.plan
        self._lock = threading.Lock()

    # Called from trio.to_thread (blocking network).
    def start(self, items, uav_ids, height_check):
        """Validate, load on every runner, start on the master's runner.
        `height_check(ids)` is app.py's existing height gate (None = ok)."""
        from .swarm import get_origin
        from .swarm_link import ROUTER

        if self.status and self.status.get("state") in ("running", "waiting_continue", "server_step"):
            return {"ok": False, "reason": "A plan is already running — abort it first"}
        plan = build(items, uav_ids)
        if get_origin() is None:
            return {"ok": False, "reason": "Set Origin / geofence first"}
        refused = fence_refusal(plan)
        if refused:
            return {"ok": False, "reason": refused.split("|", 1)[-1]}
        if plan["takeoff"] is None:
            refused = height_check(plan["uav_ids"])
            if refused:
                return {"ok": False, "reason": refused.split("|", 1)[-1]}
        if ROUTER.legacy and not ensure_local_runner():
            return {"ok": False, "reason": "The plan runner could not be started on this laptop"}
        master_ip, ips = runner_targets()
        if master_ip is None:
            return {"ok": False, "reason": "No swarm master selected"}
        runner_plan = {"plan_id": plan["plan_id"], "steps": plan["steps"]}
        loaded = {ip: request(ip, "load", plan=runner_plan) for ip in ips}
        if not (loaded.get(master_ip) or {}).get("ok"):
            why = (loaded.get(master_ip) or {}).get("reason", "plan runner not answering")
            return {"ok": False, "reason": "Master's plan runner: %s" % why}
        started = request(master_ip, "start", plan_id=plan["plan_id"], **{"from": 0})
        if not (started or {}).get("ok"):
            return {"ok": False, "reason": "Master's plan runner: %s" % (started or {}).get("reason", "not answering")}
        with self._lock:
            self.plan, self.note = plan, ""
            self._phase_started.clear()
            self._rtl_done.clear()
            self._guard_noted.clear()
            self._last_step = None
        not_loaded = [ip for ip, r in loaded.items() if not (r or {}).get("ok")]
        return {"ok": True, "plan_id": plan["plan_id"], "takeoff": plan["takeoff"],
                "uav_ids": plan["uav_ids"], "standbys_without_plan": not_loaded}

    def control(self, op):
        master_ip, _ = runner_targets()
        if master_ip is None:
            return {"ok": False, "reason": "No swarm master selected"}
        if op == "resume":
            got = request(master_ip, "resume")
            if (got or {}).get("reason") == "not_holding" and self.plan and self._last_step is not None:
                # A newly promoted master: its runner has the plan but never ran it.
                # Go on from the step the previous master was on, not from step 1.
                got = request(master_ip, "start", plan_id=self.plan["plan_id"],
                              **{"from": self._last_step})
            if (got or {}).get("ok") and self._last_step is not None:
                # A resumed server step starts fresh.
                with self._lock:
                    self._phase_started.pop(self._last_step, None)  # takeoff wait timer restarts
                    self._rtl_done.discard(self._last_step)  # RTL step is sent again
            return got or {"ok": False, "reason": "plan runner not answering"}
        got = request(master_ip, op)
        return got or {"ok": False, "reason": "plan runner not answering"}

    def poll(self):
        master_ip, _ = runner_targets()
        st = request(master_ip, "status", retries=2) if master_ip else None
        with self._lock:
            if st is None:
                self.status = dict(self.status or {}, reachable=False)
            else:
                self.status = dict(st, reachable=True)
                # Where to resume on a new master; its own "idle" step 0 must
                # never overwrite this.
                if (self.plan is not None and st.get("plan_id") == self.plan["plan_id"]
                        and st.get("state") in ("running", "waiting_continue", "server_step", "holding")):
                    self._last_step = int(st.get("step", 0))
            return self.status

    def snapshot(self):
        with self._lock:
            return {"plan": None if self.plan is None else {
                        "plan_id": self.plan["plan_id"], "uav_ids": self.plan["uav_ids"],
                        "takeoff": self.plan["takeoff"]},
                    "status": self.status, "note": self.note,
                    "resume_step": self._last_step}


SERVICE = GuidedPlanService()


async def monitor(app):
    """While a plan is active: follow the master's runner, do the server
    steps (takeoff wait, RTL) and tell the height gate what the plan's
    altitude steps set. One instance at a time."""
    import trio

    from . import height_guard
    from .socket.globalVariable import get_vtol_takeoff_height
    from .swarm_link import ROUTER

    if SERVICE._monitor:
        return
    SERVICE._monitor = True
    try:
        idle_polls = 0
        while True:
            st = await trio.to_thread.run_sync(SERVICE.poll)
            plan = SERVICE.plan
            state = (st or {}).get("state")
            if plan is None or (st or {}).get("plan_id") not in (None, plan["plan_id"]):
                break
            if state in ("finished", "aborted", "idle"):
                idle_polls += 1
                if idle_polls > 5:
                    break
            else:
                idle_polls = 0

            step_index = int((st or {}).get("step", 0))
            # Height gate: altitude steps that have completed.
            for i, step in enumerate(plan["steps"][:step_index]):
                guard = step.get("guard")
                if guard and i not in SERVICE._guard_noted:
                    SERVICE._guard_noted.add(i)
                    if "same" in guard:
                        height_guard.note_same(guard["same"])
                    else:
                        snap = await trio.to_thread.run_sync(ROUTER.master_snapshot)
                        height_guard.note_different(guard["different"][0], guard["different"][1],
                                                    plan["uav_ids"], snap)

            if state == "server_step":
                action = plan["steps"][step_index].get("action")
                began = SERVICE._phase_started.setdefault(step_index, time.time())
                if action == "takeoff":
                    await _takeoff_step(app, plan, step_index, began, get_vtol_takeoff_height)
                elif action == "rtl" and step_index not in SERVICE._rtl_done:
                    SERVICE._rtl_done.add(step_index)
                    await _rtl_step(app, plan, step_index)
            await trio.sleep(1.0)
    finally:
        SERVICE._monitor = False


async def _takeoff_step(app, plan, step_index, began, get_heights):
    import trio

    heights = get_heights() or {}
    waiting = []
    for uav_id in plan["uav_ids"]:
        target = heights.get(int(uav_id))
        uav = app.find_uav_by_id(plan["gcs_ids"].get(uav_id, str(uav_id)))
        ahl = getattr(getattr(getattr(uav, "status", None), "position", None), "ahl", None)
        if target is None or ahl is None or ahl < target - AIRBORNE_TOLERANCE_M:
            waiting.append("UAV %d %s/%s m" % (uav_id, "?" if ahl is None else round(ahl), target or "?"))
    master_ip, _ = runner_targets()
    if not waiting:
        SERVICE.note = "all UAVs at takeoff height"
        await trio.to_thread.run_sync(lambda: request(master_ip, "server_done", step=step_index))
    elif time.time() - began > TAKEOFF_TIMEOUT_S:
        SERVICE.note = "takeoff not finished: " + ", ".join(waiting)
        await trio.to_thread.run_sync(
            lambda: request(master_ip, "server_failed", why="takeoff not finished in %d s: %s"
                            % (TAKEOFF_TIMEOUT_S, ", ".join(waiting))))
    else:
        SERVICE.note = "waiting for takeoff: " + ", ".join(waiting)


async def _rtl_step(app, plan, step_index):
    import trio
    from inspect import isawaitable

    failed = []
    for uav_id in plan["uav_ids"]:
        uav = app.find_uav_by_id(plan["gcs_ids"].get(uav_id, str(uav_id)))
        if uav is None:
            failed.append("UAV %d not connected" % uav_id)
            continue
        try:
            for result in uav.driver.send_return_to_home_signal([uav]).values():
                if isawaitable(result):
                    await result
                elif isinstance(result, Exception):
                    raise result
        except Exception as e:
            failed.append("UAV %d: %s" % (uav_id, e))
    master_ip, _ = runner_targets()
    if failed and len(failed) == len(plan["uav_ids"]):
        SERVICE.note = "RTL failed: " + "; ".join(failed)
        await trio.to_thread.run_sync(lambda: request(master_ip, "server_failed", why=SERVICE.note))
    else:
        SERVICE.note = "RTL sent" + (" (not to: %s)" % "; ".join(failed) if failed else "")
        await trio.to_thread.run_sync(lambda: request(master_ip, "server_done", step=step_index))


async def abort_and_rtl(app):
    """Operator Abort: stop the plan on the runner, then RTL its UAVs."""
    import trio

    got = await trio.to_thread.run_sync(lambda: SERVICE.control("abort"))
    plan = SERVICE.plan
    if plan is not None:
        await _rtl_step(app, plan, -1)
    return got
