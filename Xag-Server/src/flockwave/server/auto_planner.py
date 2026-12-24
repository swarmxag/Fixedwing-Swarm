"""Auto planner for the Plan Mission panel ("Same plan for all UAVs").

Builds one 3-item AUTO mission per selected UAV and checks them together:

    1  VTOL_TAKEOFF   where the UAV is parked, climbing to its own height
    2  WAYPOINT       `wp_distance_m` out along the head direction
    3  LOITER_UNLIM   on a fan ahead of the group, radius `loiter_radius_m`

The geometry and the safety checks come from qp_core (the qp_planner module,
vendored unchanged next to this file): feasibility gate, loiter sizing,
bank-limited turns, exact track geometry, the 4D separation index and launch
scheduling. What differs from qp_core's own `plan`:

* Takeoff is where the UAVs are parked (often ~10 m apart), not on a pad line
  150 m+ apart. Departure separation therefore comes from launch delays.
* The aircraft flies exactly 3 items, so the path checked is the one
  ArduPlane flies for them: transition, cruise to the waypoint's acceptance
  radius, a bank-limited turn towards the loiter centre, straight in, and a
  turn onto the ring (no tangent-entry route points).
* The loiter centres are generated on a fan and pushed further out (50 m at a
  time, up to 4 km) until every check passes, instead of being nudged.
* Heights are base + step per UAV (natural UAV-id order) and the 4D check is
  layered: each pair, every second, must be far enough apart sideways OR
  vertically.

Pure planning: nothing here talks to a vehicle, reads or writes a parameter,
arms, changes mode or starts a mission. `plan_selected` takes snapshots and
returns plans; the GCS writes them only through its normal Write flow.
"""

from __future__ import annotations

import math
import re
import time
from typing import Any, Dict, List, Optional

import numpy as np

from . import qp_core as q

__all__ = ["plan_selected", "snapshot_uav", "DEFAULTS"]

DEFAULTS: Dict[str, Any] = {
    "heading_mode": "manual",  # "manual": heading_deg for all; "nose": each UAV's heading
    "heading_deg": 0.0,
    "wp_distance_m": 350.0,
    "wp_radius_m": 90.0,  # WAYPOINT acceptance radius (param 2)
    "loiter_radius_m": 300.0,
    "base_alt": 100.0,
    "height_step": 20.0,
    "va_cruise": 18.0,
    "roll_limit_deg": 30.0,
}

MAX_UAVS = 10
LOITER_BANK_DEG = 20.0  # qp_core's loiter bank limit (10 deg kept for gusts)
FAN_SPAN_DEG = 120.0  # loiter centres spread over +-60 deg of the heading
FAN_STEP_M = 50.0
FAN_MAX_M = 4000.0
RING_MARGIN_M = 20.0  # extra ring-to-ring spacing on top of Sh + 2e
MAX_4D_RUNS = 8  # 4D checks (the slow part) tried before giving up
TIME_BUDGET_S = 40.0
WIND_REPORT_MIN_MS = 0.2  # a WIND speed below this counts as "no report"
INTO_WIND_WARN_DEG = 45.0
INTO_WIND_WARN_MS = 3.0
NOSE_SPREAD_WARN_DEG = 60.0
DS = 5.0  # path sampling, m


class PlanFailed(Exception):
    """Planning stopped; the message is shown to the operator."""


# --- inputs ------------------------------------------------------------------


def snapshot_uav(uav_id, uav) -> Dict[str, Any]:
    """Telemetry the planner needs from one UAV object (read-only)."""
    status = uav.status
    pos = status.position
    return {
        "id": str(uav_id),
        "lat": float(pos.lat or 0.0),
        "lon": float(pos.lon or 0.0),
        "amsl": None if pos.amsl is None else float(pos.amsl),
        "heading": float(getattr(status, "heading", 0.0) or 0.0),
        "wind_speed": float(getattr(status, "wind_speed", 0.0) or 0.0),
        "wind_dir": float(getattr(status, "wind_direction", 0.0) or 0.0),
    }


def natural_key(value) -> list:
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", str(value))]


def _number(settings, key, lo, hi):
    try:
        value = float(settings[key])
    except (TypeError, ValueError):
        raise PlanFailed(f"{key} is not a number: {settings[key]!r}") from None
    if not math.isfinite(value) or not lo <= value <= hi:
        raise PlanFailed(f"{key} must be between {lo:g} and {hi:g} (got {value:g})")
    return value


def _settings(req: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    s = dict(DEFAULTS)
    s.update({k: v for k, v in (req or {}).items() if v is not None})
    mode = str(s["heading_mode"]).lower()
    if mode not in ("manual", "nose"):
        raise PlanFailed(f"heading_mode must be 'manual' or 'nose' (got {s['heading_mode']!r})")
    return {
        "heading_mode": mode,
        "heading_deg": _number(s, "heading_deg", -360, 720) % 360.0,
        "wp_distance_m": _number(s, "wp_distance_m", 100, 2000),
        "wp_radius_m": _number(s, "wp_radius_m", 0, 300),
        "loiter_radius_m": _number(s, "loiter_radius_m", 80, 1000),
        "base_alt": _number(s, "base_alt", 20, 2000),
        "height_step": _number(s, "height_step", 0, 500),
        "va_cruise": _number(s, "va_cruise", 8, 40),
        "roll_limit_deg": _number(s, "roll_limit_deg", 10, 60),
    }


def _circ_mean_deg(angles, weights=None) -> float:
    a = np.radians(np.asarray(angles, float))
    wts = np.ones(len(a)) if weights is None else np.asarray(weights, float)
    return math.degrees(math.atan2(float(np.sum(wts * np.sin(a))), float(np.sum(wts * np.cos(a))))) % 360.0


def _ang_diff_deg(a, b) -> float:
    return abs((a - b + 180.0) % 360.0 - 180.0)


def _unit(deg) -> np.ndarray:
    r = math.radians(deg)
    return np.array([math.sin(r), math.cos(r)])


def _wind(uavs, warnings):
    """Strongest reported wind speed, speed-weighted mean direction (FROM)."""
    reports = [(u["wind_speed"], u["wind_dir"]) for u in uavs if u["wind_speed"] > WIND_REPORT_MIN_MS]
    if not reports:
        warnings.append(
            "No UAV reports wind, so the plan assumes calm air. Check the wind before launch and "
            "generate again if it is not calm."
        )
        return q.Wind(0.0, 0.0, None), {"speed": 0.0, "from_deg": None, "reported_by": 0}
    speed = max(s for s, _ in reports)
    from_deg = _circ_mean_deg([d for _, d in reports], [s for s, _ in reports])
    return q.Wind(speed, from_deg, None), {
        "speed": round(speed, 1),
        "from_deg": round(from_deg),
        "reported_by": len(reports),
    }


# --- geometry ----------------------------------------------------------------


def _straight(a, b, ds=DS):
    a, b = np.asarray(a, float), np.asarray(b, float)
    n = max(2, int(math.ceil(np.linalg.norm(b - a) / ds)) + 1)
    return a + np.linspace(0.0, 1.0, n)[:, None] * (b - a)


def _capture_start_distance(R, r):
    """Distance from the loiter centre at which a 90 deg turn of radius r,
    started while heading straight at the centre, ends exactly on the ring."""
    return r + math.sqrt(R * R - r * r)


def _route(turn_start, psi, centre, R, direction, r):
    """Path ArduPlane flies for WAYPOINT -> LOITER_UNLIM: from the point where
    the waypoint counts as reached, a bank-limited turn towards the loiter
    centre, straight at it, then a 90 deg turn (right for a CCW loiter, left
    for CW) that ends on the ring. Returns (points, ring_entry) or None."""
    c = np.asarray(centre, float)
    seg, _ = q.cs_path(np.asarray(turn_start, float), psi, c, r, DS)
    if seg is None:
        return None
    d0 = _capture_start_distance(R, r)
    dist = np.linalg.norm(seg - c, axis=1)
    inside = np.nonzero(dist <= d0)[0]
    if len(inside) == 0 or inside[0] < 2:
        return None  # turn start already inside the capture distance
    k = int(inside[0])
    # exact point at distance d0 on the last segment
    a, b = seg[k - 1], seg[k]
    da, db = dist[k - 1], dist[k]
    t = (da - d0) / (da - db) if da != db else 0.0
    qc = a + t * (b - a)
    head = q.unit(c - qc)  # heading straight at the centre
    # direction: +1 CCW (qp convention) -> turn right; -1 CW -> turn left
    if direction == 1:
        normal = np.array([head[1], -head[0]])  # right of heading
        sweep = -math.pi / 2
    else:
        normal = np.array([-head[1], head[0]])  # left of heading
        sweep = math.pi / 2
    oc = qc + r * normal
    a0 = math.atan2(qc[1] - oc[1], qc[0] - oc[0])
    narc = max(3, int(math.ceil(abs(sweep) * r / DS)) + 1)
    ang = a0 + np.linspace(0.0, sweep, narc)
    arc = np.stack([oc[0] + r * np.cos(ang), oc[1] + r * np.sin(ang)], 1)
    pts = np.vstack([seg[:k], qc[None], arc[1:]])
    return pts, arc[-1]


def _lap(centre, R, entry, direction):
    a0 = math.atan2(entry[1] - centre[1], entry[0] - centre[0])
    ang = a0 + direction * np.linspace(0.0, 2 * math.pi, int(2 * math.pi * R / DS) + 1)
    return np.stack([centre[0] + R * np.cos(ang), centre[1] + R * np.sin(ang)], 1)


def _path_length(pts) -> float:
    return float(np.sum(np.linalg.norm(np.diff(pts, axis=0), axis=1)))


# --- planner -----------------------------------------------------------------


def plan_selected(uavs: List[Dict[str, Any]], req: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Plan every UAV in `uavs` (snapshots from `snapshot_uav`) together.

    Returns {"ok": True, "plans": {id: [3 items]}, "summary": {...},
    "warnings": [...], "reasons": []} or {"ok": False, "reasons": [...],
    "warnings": [...]} with no plans.
    """
    warnings: List[str] = []
    started = time.monotonic()
    try:
        result = _plan(uavs, _settings(req), warnings, started)
    except PlanFailed as e:
        return {"ok": False, "reasons": [str(e)], "warnings": warnings}
    result["warnings"] = warnings
    result["summary"]["planning_s"] = round(time.monotonic() - started, 1)
    return result


def _plan(uavs, s, warnings, started) -> Dict[str, Any]:
    n = len(uavs)
    if n < 1:
        raise PlanFailed("Select at least one UAV on the map.")
    if n > MAX_UAVS:
        raise PlanFailed(f"At most {MAX_UAVS} UAVs can be planned together (got {n}).")
    ids = [u["id"] for u in uavs]
    if len(set(ids)) != n:
        raise PlanFailed("The same UAV was selected twice.")
    for u in uavs:
        if not (-90 <= u["lat"] <= 90 and -180 <= u["lon"] <= 180) or (u["lat"] == 0 and u["lon"] == 0):
            raise PlanFailed(f"UAV {u['id']} has no position fix.")

    # Heights: base + step, natural UAV-id order (as the panel's height step).
    by_id = sorted(uavs, key=lambda u: natural_key(u["id"]))
    alt = {u["id"]: s["base_alt"] + k * s["height_step"] for k, u in enumerate(by_id)}

    amsl = [u["amsl"] for u in uavs if u["amsl"] is not None]
    R_cmd = s["loiter_radius_m"]
    p = q.Params(
        Va_cruise=s["va_cruise"],
        Va_loiter=s["va_cruise"],
        phi_nav_max_deg=s["roll_limit_deg"],
        phi_loiter_max_deg=min(LOITER_BANK_DEG, s["roll_limit_deg"]),
        R_nom=R_cmd,
        R_max=R_cmd,
        h_min=min(alt.values()),
        h_max=max(alt.values()),
        field_amsl=float(np.mean(amsl)) if amsl else None,
        no_crossing=False,  # layered: sideways OR vertical, every second
        n_max=MAX_UAVS,
    )
    w, wind_info = _wind(uavs, warnings)
    issues, _ = q.feasibility(q.Mission([(0.0, 0.0)] * n), p, w)
    if issues:
        raise PlanFailed(" ".join(issues))

    # Head direction(s).
    if s["heading_mode"] == "manual":
        head = {u["id"]: s["heading_deg"] for u in uavs}
        psi_ref = s["heading_deg"]
    else:
        head = {u["id"]: u["heading"] % 360.0 for u in uavs}
        psi_ref = _circ_mean_deg(list(head.values()))
        spread = max(_ang_diff_deg(h, psi_ref) for h in head.values())
        if spread > NOSE_SPREAD_WARN_DEG / 2:
            warnings.append(
                f"The UAVs' noses differ by up to {2 * spread:.0f} deg; their first legs are checked "
                "for crossings, but lining them up gives a cleaner departure."
            )
    if wind_info["from_deg"] is not None and w.speed > INTO_WIND_WARN_MS:
        off = _ang_diff_deg(psi_ref, wind_info["from_deg"])
        if off > INTO_WIND_WARN_DEG:
            warnings.append(
                f"The head direction is {off:.0f} deg off into-wind (wind {w.speed:.1f} m/s from "
                f"{wind_info['from_deg']:.0f} deg): the transition will have a cross- or tailwind."
            )

    # Local frame (exact WGS-84 ENU) around the parked UAVs.
    lat0 = float(np.mean([u["lat"] for u in uavs]))
    lon0 = float(np.mean([u["lon"] for u in uavs]))
    pad = {u["id"]: np.array(q.geodetic_to_enu(u["lat"], u["lon"], lat0, lon0)) for u in uavs}

    # Loiter size, buffers, turn radius at the worst gust.
    R, e = q.loiter_geometry(p, w)
    r_turn = (p.Va_cruise + w.g) ** 2 / (q.G * math.tan(math.radians(p.phi_nav_max_deg)))
    if r_turn >= 0.95 * R:
        raise PlanFailed(
            f"A {p.phi_nav_max_deg:.0f} deg turn at {p.Va_cruise + w.g:.0f} m/s needs {r_turn:.0f} m, "
            f"too close to the {R:.0f} m loiter radius to join the ring."
        )
    # A radial ring capture ends asin(r/R) off the tangent: the extra inward
    # excursion while it straightens out is added to the loiter half-width.
    e_l = e + r_turn * (1.0 - math.cos(math.asin(r_turn / R)))
    e_r = p.gnss_h + p.tse_nav
    u_tk = max(e_r, p.gnss_h + p.tse_vtol0 + p.tse_vtol_k * w.g + 10.0)

    # Per-UAV departure: transition end, waypoint, turn start.
    wv = w.vec()
    dep = {}
    for u in uavs:
        h = _unit(head[u["id"]])
        w_head = max(0.0, -float(wv @ h))
        _, sp = q.transition_profile(p, q.Wind(w_head, 0.0))
        s_end = float(sp[-1])
        turn_at = s["wp_distance_m"] - s["wp_radius_m"]
        if s_end + 10.0 > turn_at:
            raise PlanFailed(
                f"UAV {u['id']}: the transition needs about {s_end:.0f} m, but the waypoint counts as "
                f"reached {turn_at:.0f} m out ({s['wp_distance_m']:.0f} m minus the "
                f"{s['wp_radius_m']:.0f} m acceptance radius). Move the waypoint further out or "
                "reduce the acceptance radius."
            )
        dep[u["id"]] = {
            "h": h,
            "psi": math.radians(head[u["id"]]),
            "tp": pad[u["id"]] + s_end * h,  # transition end (qp_core trajectory scale = 1)
            "wp": pad[u["id"]] + s["wp_distance_m"] * h,
            "turn": pad[u["id"]] + turn_at * h,
        }

    # Fan: left -> right across the reference heading.
    h_ref = _unit(psi_ref)
    right = np.array([h_ref[1], -h_ref[0]])
    order = sorted(uavs, key=lambda u: (float(pad[u["id"]] @ right), natural_key(u["id"])))
    apex = np.mean([dep[u["id"]]["wp"] for u in uavs], axis=0)
    dth = math.radians(FAN_SPAN_DEG) / (n - 1) if n > 1 else 0.0
    angles = {u["id"]: (k - (n - 1) / 2) * dth for k, u in enumerate(order)}
    S = 2 * R + 2 * e_l + p.Sh + RING_MARGIN_M
    D = r_turn + R + e_l + 50.0
    if n > 1:
        D = max(D, S / (2 * math.sin(dth / 2)))

    runs_4d = 0
    last_reason = None
    while D <= FAN_MAX_M:
        if time.monotonic() - started > TIME_BUDGET_S:
            raise PlanFailed(f"Planning took longer than {TIME_BUDGET_S:.0f} s. {last_reason or ''}".strip())
        centres = {
            uid: apex + D * _unit(psi_ref + math.degrees(a)) for uid, a in angles.items()
        }
        U, why = _build(uavs, pad, dep, centres, alt, R, e_l, r_turn, p, u_tk)
        if why is None:
            why = _static_checks(U, p, u_tk)
        if why is None:
            runs_4d += 1
            t_launch, err = q.schedule_launches(U, p, w)
            if t_launch is None:
                # qp_core numbers the UAVs 1..n; name them by their real ids
                why = re.sub(
                    r"UAV (\d+)",
                    lambda m: f"UAV {U[int(m.group(1)) - 1].sid}" if 0 < int(m.group(1)) <= len(U) else m.group(0),
                    str(err),
                )
            else:
                _, trs, _, _, M = q.evaluate_4d(U, p, w, t_launch)
                worst = min((float(np.min(v[0])) for v in M.values()), default=None)
                if worst is not None and worst < 1.0:
                    why = f"4D check: worst separation index {worst:.2f} < 1"
                else:
                    return _result(U, trs, t_launch, worst, D, R_cmd, R, s, w, wind_info,
                                   psi_ref, lat0, lon0, alt)
            if runs_4d >= MAX_4D_RUNS:
                raise PlanFailed(f"No safe launch schedule found with the loiters up to {D:.0f} m out: {why}")
        last_reason = why
        D += FAN_STEP_M
    raise PlanFailed(
        f"No safe layout with the loiters up to {FAN_MAX_M:.0f} m out. Last problem: {last_reason}"
    )


def _build(uavs, pad, dep, centres, alt, R, e_l, r_turn, p, u_tk):
    """UAVPlans for one fan distance; per UAV the loiter direction (CW/CCW)
    with the shortest route that keeps clear of the other rings."""
    U = []
    for k, u in enumerate(uavs):
        uid = u["id"]
        d = dep[uid]
        c = centres[uid]
        others = [(centres[o["id"]], R + e_l + p.Sh + u_tk) for o in uavs if o["id"] != uid]
        best = None
        for direction in (-1, 1):  # -1 CW, +1 CCW (qp_core convention)
            res = _route(d["turn"], d["psi"], c, R, direction, r_turn)
            if res is None:
                continue
            pts, entry = res
            nav = np.vstack([_straight(d["tp"], d["turn"]), pts[1:]])
            track = np.vstack([pad[uid][None], nav])
            clr = min(
                (q.polyline_point_distance(track, oc) - need for oc, need in others), default=1e9
            )
            score = (clr >= 0, -_path_length(nav))
            if best is None or score > best[0]:
                best = (score, direction, nav, entry)
        if best is None:
            return None, f"UAV {uid}: no flyable entry into its loiter"
        _, direction, nav, entry = best
        U.append(
            q.UAVPlan(
                uid=k + 1, pad=pad[uid], tp=d["tp"], layer=k, alt=alt[uid], target_req=c, centre=c,
                R=R, e_loiter=e_l, direction=direction, waypoints=[d["wp"]], nav=nav,
                lap=_lap(c, R, entry, direction),
            )
        )
        U[-1].sid = uid
    return U, None


def _static_checks(U, p, u_tk):
    """Ring to ring, track to ring and crossings (the departure legs from
    pads ~10 m apart are kept apart by time, which the 4D check covers)."""
    for i, A in enumerate(U):
        for B in U[i + 1:]:
            gap = q.ring_ring_distance(A.centre, A.R, B.centre, B.R)
            need = p.Sh + A.e_loiter + B.e_loiter
            if gap < need:
                return f"loiters of UAV {A.sid} and UAV {B.sid} are {gap:.0f} m apart (< {need:.0f} m)"
    for A in U:
        tA = q.track_of(A)
        for B in U:
            if B is A:
                continue
            d = q.polyline_point_distance(tA, B.centre) - B.R
            need = p.Sh + u_tk + B.e_loiter
            if d < need:
                return f"UAV {A.sid}'s route passes {d:.0f} m from UAV {B.sid}'s loiter (< {need:.0f} m)"
    for i, A in enumerate(U):
        PA = np.vstack([q.track_of(A), A.lap])
        for B in U[i + 1:]:
            _, ncross, _ = q.polyline_distance(PA, np.vstack([q.track_of(B), B.lap]), 200.0)
            if ncross:
                return f"the tracks of UAV {A.sid} and UAV {B.sid} cross"
    return None


def _item(command, lat, lon, alt, p2=0.0, p3=0.0):
    return {
        "command": command, "lat": round(lat, 8), "lon": round(lon, 8), "alt": round(float(alt), 1),
        "frame": "relative", "p1": 0.0, "p2": float(p2), "p3": float(p3), "p4": 0.0,
    }


def _result(U, trs, t_launch, worst, D, R_cmd, R, s, w, wind_info, psi_ref, lat0, lon0, alt):
    plans, rows = {}, []
    for u, tr, tl in zip(U, trs, t_launch):
        pad_ll = q.enu_to_geodetic(*u.pad, lat0, lon0)
        wp_ll = q.enu_to_geodetic(*u.waypoints[0], lat0, lon0)
        c_ll = q.enu_to_geodetic(*u.centre, lat0, lon0)
        radius = R_cmd if u.direction == -1 else -R_cmd  # ArduPilot: + CW, - CCW
        plans[u.sid] = [
            _item("VTOL_TAKEOFF", *pad_ll, u.alt),
            _item("WAYPOINT", *wp_ll, u.alt, p2=s["wp_radius_m"]),
            _item("LOITER_UNLIM", *c_ll, u.alt, p3=radius),
        ]
        rows.append({
            "id": u.sid,
            "alt": float(u.alt),
            "direction": "CW" if u.direction == -1 else "CCW",
            "launch_s": float(tl),
            "loiter_entry_s": round(float(tl + tr["t_entry"])),
            "route_m": round(_path_length(np.vstack([q.track_of(u)]))),
            "loiter": {"lat": round(c_ll[0], 7), "lon": round(c_ll[1], 7)},
        })
    rows.sort(key=lambda r: (r["launch_s"], natural_key(r["id"])))
    gaps = [
        q.ring_ring_distance(A.centre, A.R, B.centre, B.R) for i, A in enumerate(U) for B in U[i + 1:]
    ]
    return {
        "ok": True,
        "reasons": [],
        "plans": plans,
        "summary": {
            "uavs": rows,
            "launch_order": [r["id"] for r in rows],
            "worst_index": None if worst is None else round(worst, 2),
            "fan_distance_m": round(D),
            "closest_ring_gap_m": round(min(gaps)) if gaps else None,
            "loiter_radius_m": R_cmd,
            "loiter_radius_flown_m": round(R, 1),
            "all_loitering_s": max(r["loiter_entry_s"] for r in rows),
            "wind": wind_info,
            "heading_mode": s["heading_mode"],
            "heading_deg": round(psi_ref),
            "wp_distance_m": s["wp_distance_m"],
        },
    }
