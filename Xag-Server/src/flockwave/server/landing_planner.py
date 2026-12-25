"""Landing planner for the Plan Mission panel ("Same plan for all UAVs").

Appends a waypoint landing to each UAV of an auto plan (auto_planner.py),
after its LOITER_UNLIM:

    4  DO_LAND_START  marker at the land point; the GCS "Land" button jumps here
    5  WAYPOINT A     circuit entry (upwind end of the downwind leg), own height
    6  WAYPOINT B     downwind / base corner, stepped down
    7  WAYPOINT C     base / final corner, at `final_alt`
    8  VTOL_LAND      the land point

One rectangular circuit ("lane") per UAV, nested `lane spacing` apart. The
lowest UAV gets the inner, shortest lane and lands first. All finals are
parallel and point into the wind (or a typed heading), and the land points
lie on one line across the final heading, one lane spacing apart.

What ArduPlane 4.5 does with these items (Plane-4.5 source): VTOL_LAND is
flown as a plane at the previous waypoint's height along the line from it,
airbrakes, stops in VTOL about 1.5 x v^2 / (2 Q_TRANS_DECEL) out, hovers
within 2 m of the point and descends vertically. VTOL_LAND's altitude is
ignored for the approach (it is kept at 0: in the descent it is the ground
reference). LAND is never used: with Q_OPTIONS bit 2 set it would be a
fixed-wing landing.

Checks, all of them done for every UAV:

* geometry: flyable bank-limited turns, a straight final long enough to
  stop, gradients <= MAX_GRAD, land points >= LAND_SEP_MIN_M apart;
* separation, every second (qp_core.pair_margin, layered: far enough apart
  sideways OR vertically, with GNSS / tracking / hover buffers and a timing
  window for when the operator presses "Land"), for each landing UAV against:
  - every UAV landing before it (its whole landing, from any exit point on
    its ring), and
  - every UAV still loitering (its whole ring).
  The exit point on the ring is unknown (it depends on when "Land" is
  pressed), so the join leg is checked from EXIT_SAMPLES points around it.
* The landing order is lowest first; the planner finds the smallest delay
  between presses that passes, and tries both pattern sides (downwind leg
  left / right of the final) and keeps the quicker one that passes.

Pure planning, as auto_planner: nothing here talks to a vehicle, reads or
writes a parameter, arms, changes mode or starts a mission.
"""

from __future__ import annotations

import itertools
import math
import time
from typing import Any, Dict, List, Optional

import numpy as np
from scipy.spatial import cKDTree

from . import qp_core as q
from .auto_planner import PlanFailed, _item, _wind, natural_key

__all__ = ["plan_landing", "DEFAULTS"]

DEFAULTS: Dict[str, Any] = {
    "heading_mode": "wind",  # "wind": final into the reported wind; "manual": heading_deg
    "heading_deg": 0.0,
    "fallback_heading_deg": None,  # used when "wind" mode finds no wind (the takeoff heading)
    "final_alt": 40.0,  # m, relative: height of the whole final
    "final_len_m": 400.0,  # m, straight final from corner C to the land point
    "lane_spacing_m": 0.0,  # m, 0 = automatic (the separation minimum with buffers)
    "land_offset_m": 0.0,  # m, land line moved along the final heading (+ = upwind)
    "wp_radius_m": 90.0,  # WAYPOINT acceptance radius (param 2)
    "va_cruise": 18.0,
    "roll_limit_deg": 30.0,
    # ArduPlane values the timing model assumes (read them on the UAV; never written)
    "trans_decel": 2.0,  # Q_TRANS_DECEL, m/s^2
    "descent_rate": 1.5,  # Q_WP_SPEED_DN, m/s
    "land_final_alt": 6.0,  # Q_LAND_FINAL_ALT, m
    "land_final_spd": 0.5,  # Q_LAND_FINAL_SPD, m/s
}

MAX_UAVS = 10
MIN_FINAL_M = 350.0
ENTRY_EXT_M = 200.0  # A lies this far upwind of the land line
BASE_MIN_M = 300.0  # base leg of the inner lane
MAX_GRAD = 0.10  # descent gradient limit along the circuit
LAND_SEP_MIN_M = 50.0
EXIT_SAMPLES = 16  # exit points around each ring for the join leg
MIN_SAFE_WINDOWS = 2  # safe arc must span at least 2 sample gaps (45 deg)
PRESS_TOL_S = 5.0  # how late / early the operator may press "Land"
MIN_GAP_S = 20.0  # least time between two "Land" presses
DELAY_STEP_S = 5.0
MAX_DELAY_S = 600.0
HOVER_POS_S = 8.0  # stop -> hover within 2 m of the point
LAND_DETECT_S = 5.0
STOP_SETTLE_M = 60.0  # straight final needed beyond the stopping distance
WIND_FOR_HEADING_MS = 1.0
TIME_BUDGET_S = 40.0
DS = 5.0


# --- inputs ------------------------------------------------------------------


def _number(s, key, lo, hi):
    try:
        value = float(s[key])
    except (TypeError, ValueError):
        raise PlanFailed(f"{key} is not a number: {s[key]!r}") from None
    if not math.isfinite(value) or not lo <= value <= hi:
        raise PlanFailed(f"{key} must be between {lo:g} and {hi:g} (got {value:g})")
    return value


def _settings(req: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    s = dict(DEFAULTS)
    s.update({k: v for k, v in (req or {}).items() if v is not None})
    mode = str(s["heading_mode"]).lower()
    if mode not in ("wind", "manual"):
        raise PlanFailed(f"heading_mode must be 'wind' or 'manual' (got {s['heading_mode']!r})")
    out = {
        "heading_mode": mode,
        "heading_deg": _number(s, "heading_deg", -360, 720) % 360.0,
        "fallback_heading_deg": None,
        "final_alt": _number(s, "final_alt", 20, 300),
        "final_len_m": _number(s, "final_len_m", MIN_FINAL_M, 2000),
        "lane_spacing_m": _number(s, "lane_spacing_m", 0, 1000),
        "land_offset_m": _number(s, "land_offset_m", -2000, 2000),
        "wp_radius_m": _number(s, "wp_radius_m", 10, 300),
        "va_cruise": _number(s, "va_cruise", 8, 40),
        "roll_limit_deg": _number(s, "roll_limit_deg", 10, 60),
        "trans_decel": _number(s, "trans_decel", 0.2, 5),
        "descent_rate": _number(s, "descent_rate", 0.3, 5),
        "land_final_alt": _number(s, "land_final_alt", 0.5, 50),
        "land_final_spd": _number(s, "land_final_spd", 0.2, 3),
    }
    if s.get("fallback_heading_deg") is not None:
        out["fallback_heading_deg"] = _number(s, "fallback_heading_deg", -360, 720) % 360.0
    return out


def _unit(deg) -> np.ndarray:
    r = math.radians(deg)
    return np.array([math.sin(r), math.cos(r)])


def _ll(d, what, uid):
    try:
        lat, lon = float(d["lat"]), float(d["lon"])
    except (TypeError, KeyError, ValueError):
        raise PlanFailed(f"UAV {uid}: no {what} position") from None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180) or (lat == 0 and lon == 0):
        raise PlanFailed(f"UAV {uid}: no {what} position")
    return lat, lon


# --- paths -------------------------------------------------------------------


def _truncate(pts, target, radius):
    """Points of `pts` up to where they first come within `radius` of
    `target` (the waypoint counts as reached there), plus that exact point."""
    d = np.linalg.norm(pts - target, axis=1)
    inside = np.nonzero(d <= radius)[0]
    if len(inside) == 0:
        return pts
    k = int(inside[0])
    if k == 0:
        return pts[:1]
    a, b = pts[k - 1], pts[k]
    da, db = d[k - 1], d[k]
    t = (da - radius) / (da - db) if da != db else 0.0
    return np.vstack([pts[:k], (a + t * (b - a))[None]])


def _heading(a, b) -> float:
    v = np.asarray(b, float) - np.asarray(a, float)
    return math.atan2(v[0], v[1])  # compass, radians


def _fly(start, psi, targets, wpr, r):
    """Ground path ArduPlane flies from `start` (heading `psi`, radians)
    through `targets`: at each waypoint but the last, a bank-limited turn
    towards the next one starts where it counts as reached (within `wpr`).
    Returns (points, reach_index per target) or (None, reason)."""
    pts = [np.asarray(start, float)[None]]
    reach = []
    pos, hd = np.asarray(start, float), psi
    for k, tgt in enumerate(targets):
        seg, _ = q.cs_path(pos, hd, np.asarray(tgt, float), r, DS)
        if seg is None:
            return None, "a waypoint lies inside the turn circle"
        if k < len(targets) - 1:
            seg = _truncate(seg, np.asarray(tgt, float), wpr)
        if len(seg) >= 2:
            hd = _heading(seg[-2], seg[-1])
        pts.append(seg[1:])
        pos = seg[-1]
        reach.append(sum(len(p) for p in pts) - 1)
    return np.vstack(pts), reach


def _cum(pts):
    return np.concatenate([[0.0], np.cumsum(np.linalg.norm(np.diff(pts, axis=0), axis=1))])


def _groundspeed(pts, va, wv):
    """Groundspeed along each segment: the along-track wind plus the
    crabbed airspeed component."""
    d = np.diff(pts, axis=0)
    n = np.linalg.norm(d, axis=1)
    u = d / np.where(n > 0, n, 1.0)[:, None]
    along = u @ wv
    cross = u[:, 0] * wv[1] - u[:, 1] * wv[0]
    return np.maximum(along + np.sqrt(np.maximum(va * va - cross * cross, 1.0)), 1.0)


# --- planner -----------------------------------------------------------------


def plan_landing(
    uavs: List[Dict[str, Any]],
    snapshots: Optional[List[Dict[str, Any]]] = None,
    req: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Plan the landing of every UAV of an auto plan together.

    `uavs`: one dict per UAV of the auto plan:
        {"id", "pad": {"lat", "lon"}, "loiter": {"lat", "lon", "radius", "alt"},
         "radius_flown": optional m}
    `snapshots`: auto_planner.snapshot_uav() of the UAVs that are connected
    (only their wind is used).

    Returns {"ok": True, "plans": {id: [5 items]}, "summary": {...},
    "warnings": [...], "reasons": []} or {"ok": False, "reasons": [...],
    "warnings": [...]} with no plans.
    """
    warnings: List[str] = []
    started = time.monotonic()
    try:
        result = _plan(uavs, snapshots or [], _settings(req), warnings, started)
    except PlanFailed as e:
        return {"ok": False, "reasons": [str(e)], "warnings": warnings}
    result["warnings"] = warnings
    result["summary"]["planning_s"] = round(time.monotonic() - started, 1)
    return result


def _plan(uavs, snapshots, s, warnings, started):
    n = len(uavs)
    if n < 1:
        raise PlanFailed("There is no UAV to land: generate the auto plan first.")
    if n > MAX_UAVS:
        raise PlanFailed(f"At most {MAX_UAVS} UAVs can be planned together (got {n}).")
    ids = [str(u.get("id")) for u in uavs]
    if len(set(ids)) != n:
        raise PlanFailed("The same UAV appears twice.")

    # Wind from the connected UAVs (none: plan calm, with a warning).
    w, wind_info = _wind(snapshots, warnings) if snapshots else _wind([], warnings)
    p = q.Params(
        Va_cruise=s["va_cruise"],
        Va_loiter=s["va_cruise"],
        phi_nav_max_deg=s["roll_limit_deg"],
        phi_loiter_max_deg=min(20.0, s["roll_limit_deg"]),
        no_crossing=False,
        n_max=MAX_UAVS,
    )
    if w.speed > p.vtol_wind_max:
        raise PlanFailed(
            f"Wind {w.speed:.1f} m/s is above the {p.vtol_wind_max:.0f} m/s VTOL limit: "
            "a VTOL landing is not safe now."
        )

    # Final heading (the direction the UAVs fly on final).
    if s["heading_mode"] == "manual":
        psi = s["heading_deg"]
    elif wind_info["from_deg"] is not None and w.speed >= WIND_FOR_HEADING_MS:
        psi = float(wind_info["from_deg"])  # into the wind
    else:
        psi = s["fallback_heading_deg"] if s["fallback_heading_deg"] is not None else 0.0
        warnings.append(
            f"No usable wind to land into, so the finals point {psi:.0f} deg (the takeoff heading). "
            "Generate again once the wind is known if it picks up."
        )
    if s["heading_mode"] == "manual" and wind_info["from_deg"] is not None and w.speed > 3.0:
        off = abs((psi - wind_info["from_deg"] + 180.0) % 360.0 - 180.0)
        if off > 45.0:
            warnings.append(
                f"The finals are {off:.0f} deg off into-wind (wind {w.speed:.1f} m/s from "
                f"{wind_info['from_deg']:.0f} deg): the VTOL stop will have a cross- or tailwind."
            )

    # Local frame around the pads.
    rows = []
    for u, uid in zip(uavs, ids):
        pad = _ll(u.get("pad") or {}, "takeoff", uid)
        lo = u.get("loiter") or {}
        c = _ll(lo, "loiter", uid)
        try:
            radius = float(lo["radius"])
            alt = float(lo["alt"])
        except (TypeError, KeyError, ValueError):
            raise PlanFailed(f"UAV {uid}: the loiter has no radius / altitude") from None
        if radius == 0:
            raise PlanFailed(f"UAV {uid}: the loiter radius is 0")
        if alt < s["final_alt"]:
            raise PlanFailed(
                f"UAV {uid} loiters at {alt:.0f} m, below the {s['final_alt']:.0f} m final altitude "
                f"(a landing circuit only descends). Raise its LOITER_UNLIM to at least "
                f"{s['final_alt']:.0f} m (Edit plan of UAV {uid}, or Auto plan again with a higher "
                f"base altitude), or set Final alt to {alt:.0f} m or less."
            )
        rows.append({"id": uid, "pad": pad, "centre": c, "radius": radius, "alt": alt,
                     "R": max(abs(radius), float(u.get("radius_flown") or 0.0))})
    lat0 = float(np.mean([r["pad"][0] for r in rows]))
    lon0 = float(np.mean([r["pad"][1] for r in rows]))
    for r in rows:
        r["c"] = np.array(q.geodetic_to_enu(*r["centre"], lat0, lon0))
        # ArduPilot: + radius = clockwise
        r["cw"] = r["radius"] > 0

    # Landing order: lowest first (natural id breaks a tie).
    rows.sort(key=lambda r: (r["alt"], natural_key(r["id"])))

    R_max = max(r["R"] for r in rows)
    p.R_nom = p.R_max = R_max
    _, e_l = q.loiter_geometry(p, w)
    uh_nav = p.gnss_h + p.tse_nav
    S_min = p.Sh + 2 * uh_nav
    S = max(s["lane_spacing_m"], S_min) if s["lane_spacing_m"] > 0 else S_min
    if s["lane_spacing_m"] and s["lane_spacing_m"] < S_min:
        warnings.append(
            f"Lane spacing raised from {s['lane_spacing_m']:.0f} m to {S_min:.0f} m "
            f"({p.Sh:.0f} m minimum + GPS and tracking buffers)."
        )
    r_turn = (p.Va_cruise + w.g) ** 2 / (q.G * math.tan(math.radians(p.phi_nav_max_deg)))
    W0 = max(BASE_MIN_M, 2 * r_turn + 60.0)
    v_fin_max = p.Va_cruise + (w.speed if s["heading_mode"] == "manual" else 0.0)
    stop = 1.5 * v_fin_max ** 2 / (2 * s["trans_decel"])
    if stop + STOP_SETTLE_M + r_turn > s["final_len_m"]:
        raise PlanFailed(
            f"The final needs at least {stop + STOP_SETTLE_M + r_turn:.0f} m (VTOL stop {stop:.0f} m, "
            f"turn {r_turn:.0f} m, settle {STOP_SETTLE_M:.0f} m); raise the final length."
        )

    best = None
    reasons = []
    for hand in (1, -1):  # downwind leg right / left of the final
        if time.monotonic() - started > TIME_BUDGET_S:
            break
        try:
            cand = _layout(rows, s, p, w, psi, hand, S, W0, r_turn, e_l, lat0, lon0, started)
        except PlanFailed as e:
            reasons.append(f"{'right' if hand == 1 else 'left'}-hand pattern: {e}")
            continue
        if best is None or cand["total_s"] < best["total_s"]:
            best = cand
    if best is None:
        raise PlanFailed(" / ".join(reasons) or "No safe landing found.")
    return _result(best, rows, s, psi, S, wind_info, lat0, lon0)


def _layout(rows, s, p, w, psi, hand, S, W0, r_turn, e_l, lat0, lon0, started):
    n = len(rows)
    h = _unit(psi)
    v = np.array([h[1], -h[0]]) * hand  # towards the downwind leg
    sh = (n - 1) * S / 2.0  # centre the land points on the pads
    off = s["land_offset_m"] * h
    F, fa = s["final_len_m"], s["final_alt"]
    to_enu = lambda x, y: off + x * v + y * h  # noqa: E731

    lanes = []
    for k, r in enumerate(rows):
        Lb = W0 + 2 * k * S  # base leg
        Ld0 = F + k * S  # downwind leg up to the land line
        drop = r["alt"] - fa
        E = ENTRY_EXT_M
        if drop > 0 and drop / (Ld0 + E + Lb) > MAX_GRAD:
            E = drop / MAX_GRAD - Ld0 - Lb
        Ld = Ld0 + E
        grad = drop / (Ld + Lb) if drop > 0 else 0.0
        # lane k: final at x = sh - k S, downwind leg W0 + 2 k S further out
        x_fin = sh - k * S
        x_dw = x_fin + W0 + 2 * k * S
        A = to_enu(x_dw, E)
        B = to_enu(x_dw, -(F + k * S))
        C = to_enu(x_fin, -(F + k * S))
        L = to_enu(x_fin, 0.0)
        lanes.append({
            "A": A, "B": B, "C": C, "L": L, "alt_A": r["alt"], "alt_B": r["alt"] - grad * Ld,
            "alt_C": fa, "grad": grad, "Ld": Ld, "Lb": Lb,
        })

    # land points apart (they are S apart by construction)
    for i, j in itertools.combinations(range(n), 2):
        d = float(np.linalg.norm(lanes[i]["L"] - lanes[j]["L"]))
        if d < LAND_SEP_MIN_M:
            raise PlanFailed(f"land points of UAV {rows[i]['id']} and UAV {rows[j]['id']} are {d:.0f} m apart")

    wv = w.vec()
    wpr = s["wp_radius_m"]
    need_v = p.Sv + 2 * p.uz
    thetas = np.linspace(0.0, 2 * math.pi, EXIT_SAMPLES, endpoint=False)
    trajs, arcs = [], []
    for k, r in enumerate(rows):
        ln = lanes[k]
        options = []
        for th in thetas:
            ex = r["c"] + r["R"] * np.array([math.cos(th), math.sin(th)])
            tang = np.array([math.sin(th), -math.cos(th)]) if r["cw"] else np.array([-math.sin(th), math.cos(th)])
            pts, reach = _fly(ex, math.atan2(tang[0], tang[1]), [ln["A"], ln["B"], ln["C"], ln["L"]], wpr, r_turn)
            if pts is None:
                raise PlanFailed(f"UAV {r['id']}: {reach}")
            o = _timeline(pts, reach, ln, s, p, wv)
            o.update(_samples(o, ln["L"], s, p))
            o["theta"] = float(th)
            options.append(o)
        for o in options:
            stop = 1.5 * o["v_final"] ** 2 / (2 * s["trans_decel"])
            if o["final_straight"] < stop + STOP_SETTLE_M:
                raise PlanFailed(
                    f"UAV {r['id']}: only {o['final_straight']:.0f} m of straight final, the VTOL stop "
                    f"needs {stop + STOP_SETTLE_M:.0f} m; raise the final length"
                )
        # Exit points from which the whole landing keeps clear of every ring
        # still in use (the UAVs that land later loiter until then).
        safe, why = [], None
        for o in options:
            bad = _ring_conflict(o, rows[k + 1:], p, e_l, need_v)
            safe.append(bad is None)
            why = why or bad
        windows = [i for i in range(EXIT_SAMPLES) if safe[i] and safe[(i + 1) % EXIT_SAMPLES]]
        if len(windows) < MIN_SAFE_WINDOWS:
            raise PlanFailed(
                f"UAV {r['id']}: from most of its ring the landing would pass too close to another loiter "
                f"({why or 'no safe exit'})"
            )
        trajs.append([o for o, ok in zip(options, safe) if ok])
        arcs.append({"safe": safe, "windows": windows})

    # Press gaps, lowest first: UAV k may start only once every UAV before it
    # has left every place k's landing comes near (or never comes near it).
    gaps, sep = [], []
    for k in range(n):
        if k == 0:
            gaps.append(0.0)
            sep.append(None)
            continue
        if time.monotonic() - started > TIME_BUDGET_S:
            raise PlanFailed(f"planning took longer than {TIME_BUDGET_S:.0f} s")
        need, how = MIN_GAP_S, "distance"
        for i in range(k):
            g = _time_gap(trajs[i], trajs[k], p)
            if g is None:
                continue
            already = sum(gaps[i + 1:k])  # presses between i and k
            if how == "distance":
                how = f"time after UAV {rows[i]['id']}"
            if g - already > need:
                need, how = g - already, f"time after UAV {rows[i]['id']}"
        if need > MAX_DELAY_S:
            raise PlanFailed(f"UAV {rows[k]['id']} would have to wait {need:.0f} s after the UAV before it")
        gaps.append(math.ceil(need / DELAY_STEP_S) * DELAY_STEP_S)
        sep.append(how)
    starts = [float(v) for v in np.cumsum(gaps)]
    total = max(st + max(o["t_end"] for o in trajs[k]) for k, st in enumerate(starts))
    return {"hand": hand, "lanes": lanes, "starts": starts, "gaps": gaps, "sep": sep, "trajs": trajs,
            "arcs": arcs, "total_s": total}


def _timeline(pts, reach, ln, s, p, wv):
    """Time-tagged path after "Land" for one exit point (DS-spaced samples):
    join, circuit, final, airbrake and VTOL stop over the land point."""
    cum = _cum(pts)
    gs = _groundspeed(pts, p.Va_cruise, wv)
    iA, iB, iC = reach[0], reach[1], reach[2]
    z = np.interp(cum, [0.0, cum[iA], cum[iB], cum[iC], cum[-1]],
                  [ln["alt_A"], ln["alt_A"], ln["alt_B"], ln["alt_C"], ln["alt_C"]])
    # straight final: the run of segments, ending at the land point, that keep
    # the direction of the last one (it must point along the final, +-15 deg)
    seg = np.diff(pts, axis=0)
    seg_n = np.linalg.norm(seg, axis=1)
    last = seg[-1] / max(seg_n[-1], 1e-9)
    aligned = (seg @ last) >= 0.9995 * seg_n
    k0 = len(aligned)
    while k0 > 0 and aligned[k0 - 1]:
        k0 -= 1
    fin_dir = (ln["L"] - ln["C"]) / np.linalg.norm(ln["L"] - ln["C"])
    final_straight = float(cum[-1] - cum[k0]) if float(last @ fin_dir) > math.cos(math.radians(15)) else 0.0
    v_final = float(gs[-1])
    t = np.concatenate([[0.0], np.cumsum(np.diff(cum) / gs)])
    # airbrake + VTOL stop: 2 s at speed, then Q_TRANS_DECEL down to a hover
    a = s["trans_decel"]
    d_to_L = cum[-1] - cum
    d_stop = v_final * v_final / (2 * a) + 2 * v_final
    phase = np.full(len(t), 2)
    brake = d_to_L <= d_stop
    if brake.any():
        kb = int(np.argmax(brake))
        tb, db = t[kb], d_to_L[kb]
        for i in range(kb, len(t)):
            gone = db - d_to_L[i]
            if gone <= 2 * v_final:
                t[i] = tb + gone / v_final
            else:
                x = gone - 2 * v_final
                vv = math.sqrt(max(v_final * v_final - 2 * a * x, 0.0))
                t[i] = tb + 2.0 + (v_final - vv) / a
        phase[brake] = 1
    t_hover = t[-1] + HOVER_POS_S
    fa = ln["alt_C"]
    t_desc = (max(fa - s["land_final_alt"], 0.0) / s["descent_rate"]
              + min(fa, s["land_final_alt"]) / s["land_final_spd"])
    return {"pts": pts, "t": t, "z": z, "ph": phase, "t_hover": t_hover,
            "t_end": t_hover + t_desc + LAND_DETECT_S, "fa": fa,
            "final_straight": final_straight, "v_final": v_final, "length": float(cum[-1])}


def _samples(o, L, s, p):
    """The path every second from "Land" to touchdown: x, y, z, phase
    (2 nav, 1 stop, 0 hover / descent) and the horizontal buffer."""
    tg = np.arange(0.0, o["t_end"] + p.dt, p.dt)
    x = np.interp(tg, o["t"], o["pts"][:, 0])
    y = np.interp(tg, o["t"], o["pts"][:, 1])
    z = np.interp(tg, o["t"], o["z"])
    ph = np.interp(tg, o["t"], o["ph"]).round()
    hov = tg > o["t"][-1]
    x = np.where(hov, L[0], x)
    y = np.where(hov, L[1], y)
    fa = o["fa"]
    hi = max(fa - s["land_final_alt"], 0.0)
    t_hi = hi / s["descent_rate"]
    desc = np.clip(tg - o["t_hover"], 0.0, None)
    z_desc = np.where(desc <= t_hi, fa - desc * s["descent_rate"],
                      np.maximum(fa - hi - (desc - t_hi) * s["land_final_spd"], 0.0))
    z = np.where(hov, z_desc, z)
    ph = np.where(hov, 0, ph)
    tse_vtol = p.tse_vtol0
    uh = np.select([ph == 2, ph == 1, ph == 0],
                   [p.gnss_h + p.tse_nav, p.gnss_h + tse_vtol + 10.0, p.gnss_h + tse_vtol], 0.0)
    uz = np.where(ph == 0, p.uz + 2.0, p.uz)
    return {"tg": tg, "xy": np.stack([x, y], 1), "zs": z, "phs": ph, "uh": uh, "uz": uz}


def _ring_conflict(o, waiting, p, e_l, need_v):
    """First loiter (of a UAV still waiting) that this landing comes too
    close to: sideways AND vertically, at any second. None if clear."""
    for r in waiting:
        dh = np.abs(np.linalg.norm(o["xy"] - r["c"], axis=1) - r["R"])
        need_h = p.Sh + o["uh"] + e_l
        dz = np.abs(o["zs"] - r["alt"])
        close = (dh < need_h) & (dz < need_v)
        if close.any():
            i = int(np.argmax(close))
            return f"{dh[i]:.0f} m from UAV {r['id']}'s loiter, {dz[i]:.0f} m below it"
    return None


def _stack(opts):
    """All exit options of one UAV as one cloud of samples."""
    return {key: np.concatenate([o[key] for o in opts]) for key in ("xy", "zs", "uh", "uz", "tg")}


def _time_gap(opts_i, opts_k, p):
    """Least time between the "Land" presses of UAV i (earlier) and UAV k
    so that, at every place k's landing comes near i's, i has already gone:
    max(t_i - t_k) + margin over every close pair of samples, from every exit
    point of either. None if the two landings never come near each other.

    Samples are 1 s apart, so "near" includes one second of flight (Va x dt)
    on top of the separation minimum and both buffers."""
    a, b = _stack(opts_k), _stack(opts_i)
    pad = p.Va_cruise * p.dt
    rmax = p.Sh + float(a["uh"].max()) + float(b["uh"].max()) + pad
    pairs = cKDTree(a["xy"]).sparse_distance_matrix(cKDTree(b["xy"]), rmax, output_type="ndarray")
    if len(pairs) == 0:
        return None
    ka, ib, d = pairs["i"], pairs["j"], pairs["v"]
    close = (d < p.Sh + a["uh"][ka] + b["uh"][ib] + pad) & (
        np.abs(a["zs"][ka] - b["zs"][ib]) < p.Sv + a["uz"][ka] + b["uz"][ib]
    )
    if not close.any():
        return None
    ti, tk = b["tg"][ib][close], a["tg"][ka][close]
    margin = 2 * PRESS_TOL_S + np.minimum(p.wind_err / p.Va_cruise * ti, p.timing_cap)
    return float(np.max(ti - tk + margin))


def _arcs(windows):
    """Safe sample gaps (math-angle indices) -> merged compass arcs
    [{"from": deg, "to": deg}], each clockwise from -> to."""
    step = 360.0 / EXIT_SAMPLES
    if len(windows) == EXIT_SAMPLES:
        return [{"from": 0.0, "to": 360.0}]
    win = set(windows)
    out = []
    for i in sorted(win):
        if (i - 1) % EXIT_SAMPLES in win:
            continue  # not the start of a run
        j = i
        while (j + 1) % EXIT_SAMPLES in win:
            j = (j + 1) % EXIT_SAMPLES
        n = (j - i) % EXIT_SAMPLES + 1
        # math angles i*step .. (i+n)*step run anticlockwise; compass = 90 - math
        out.append({"from": round((90.0 - (i + n) * step) % 360.0, 1),
                    "to": round((90.0 - i * step) % 360.0, 1)})
    return out


def _result(best, rows, s, psi, S, wind_info, lat0, lon0):
    plans, out = {}, []
    for k, (r, ln, st) in enumerate(zip(rows, best["lanes"], best["starts"])):
        ll = {key: q.enu_to_geodetic(*ln[key], lat0, lon0) for key in ("A", "B", "C", "L")}
        plans[r["id"]] = [
            _item("DO_LAND_START", *ll["L"], 0.0),
            _item("WAYPOINT", *ll["A"], ln["alt_A"], p2=s["wp_radius_m"]),
            _item("WAYPOINT", *ll["B"], ln["alt_B"], p2=s["wp_radius_m"]),
            _item("WAYPOINT", *ll["C"], ln["alt_C"], p2=s["wp_radius_m"]),
            # altitude 0: the descent's ground reference (relative to home)
            _item("VTOL_LAND", *ll["L"], 0.0),
        ]
        opts = best["trajs"][k]
        arc = best["arcs"][k]
        out.append({
            "id": r["id"],
            "lane": k,
            "order": k + 1,
            "loiter_alt": r["alt"],
            "alts": [round(ln["alt_A"]), round(ln["alt_B"]), round(ln["alt_C"])],
            "grad_pct": round(100 * ln["grad"], 1),
            # wait this long after the previous UAV's "Land" (0 for the first)
            "gap_s": round(best["gaps"][k]),
            "separated_by": best["sep"][k],  # None, "distance" or "time after UAV x"
            "delay_s": round(st),
            # where on its ring the UAV must be when "Land" is pressed: compass
            # bearings from the loiter centre, each arc clockwise from -> to
            "safe_arcs": _arcs(arc["windows"]),
            "safe_pct": round(100 * len(arc["windows"]) / EXIT_SAMPLES),
            "loiter": {"lat": round(r["centre"][0], 7), "lon": round(r["centre"][1], 7)},
            "touchdown_s": [round(st + min(o["t_end"] for o in opts)),
                            round(st + max(o["t_end"] for o in opts))],
            "circuit_m": round(ln["Ld"] + ln["Lb"] + s["final_len_m"] + k * S),
            "final_straight_m": round(min(o["final_straight"] for o in opts)),
            "land": {"lat": round(ll["L"][0], 7), "lon": round(ll["L"][1], 7)},
        })
    return {
        "ok": True,
        "reasons": [],
        "plans": plans,
        "summary": {
            "uavs": out,
            "order": [o["id"] for o in out],
            "lane_spacing_m": round(S),
            "final_heading_deg": round(psi) % 360,
            "final_alt": s["final_alt"],
            "final_len_m": s["final_len_m"],
            "hand": "right" if best["hand"] == 1 else "left",
            "all_landed_s": round(best["total_s"]),
            "wind": wind_info,
        },
    }
