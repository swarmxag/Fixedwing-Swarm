"""
qp_core.py - conflict-free mission planning for 3-10 ArduPilot QuadPlanes (no-crossing mode).

Extracted from quadplane_planner.py: only the logic a ground-control station needs.
No two tracks cross or come within Sh + buffers at any altitude; plans that cannot meet
this are rejected with reasons.  Dependencies: numpy, scipy.

Integration:  plan_from_json(request_dict) -> response_dict      (see README.md)
              or:  python qp_core.py request.json > response.json

Conventions: local frame ENU metres (x east, y north) from the launch point; compass angles are
TRUE north, clockwise; wind direction is where the wind blows FROM (as MAVLink WIND); heights AGL.
"""
from __future__ import annotations
import math, itertools, json, sys
from dataclasses import dataclass, field
import numpy as np

G = 9.80665
WGS_A = 6378137.0
WGS_F = 1 / 298.257223563
WGS_E2 = WGS_F * (2 - WGS_F)


# ============================================================================
# parameters and inputs
# ============================================================================

@dataclass
class Params:
    # aircraft
    Va_cruise: float = 22.0          # m/s cruise airspeed
    Va_loiter: float = 20.0          # m/s loiter airspeed
    phi_nav_max_deg: float = 30.0    # bank limit for route turns
    phi_loiter_max_deg: float = 20.0 # bank limit for loiter (margin kept for gust rejection)
    Vg_min: float = 5.0              # minimum groundspeed into sustained wind
    vtol_wind_max: float = 12.0      # sustained wind limit for VTOL hover / takeoff
    vtol_gust_max: float = 15.0      # gust limit for VTOL hover / takeoff
    climb_rate: float = 2.5          # m/s VTOL climb
    trans_accel: float = 1.8         # m/s^2 forward acceleration in transition
    trans_settle: float = 8.0        # s wings-level after transition before first turn
    # loiter
    R_nom: float = 300.0
    R_max: float = 450.0
    # separation minima (between protected-volume edges, before buffers)
    Sh: float = 100.0
    Sv: float = 30.0
    # uncertainty budget (95 % bounds)
    gnss_h: float = 5.0
    gnss_v: float = 5.0
    tse_nav: float = 15.0            # cross-track total system error
    tse_v: float = 4.0               # altitude-hold error
    tse_vtol0: float = 4.0           # hover position-hold error, calm
    tse_vtol_k: float = 0.6          # extra hover drift per m/s gust
    wind_err: float = 2.0            # m/s wind-vector estimate error bound (95 %)
    launch_tol: float = 3.0          # s launch-time tolerance
    climb_tol: float = 0.05          # fractional VTOL climb-rate tolerance
    timing_cap: float = 30.0         # s cap on wind-induced along-track timing uncertainty
    loiter_drift_k: float = 1.0      # loiter track drift per m/s gust
    loiter_entry_overshoot: float = 10.0
    # airspace
    h_min: float = 60.0              # minimum safe altitude (obstacles/terrain)
    h_max: float = 160.0             # ceiling
    geofence_R: float = 8000.0       # max distance of any protected volume from launch
    # layout / scheduling
    pad_spacing_min: float = 150.0
    launch_stagger: float = 15.0
    delay_step: float = 5.0
    max_launch_delay: float = 600.0
    nudge_max: float = 300.0         # max loiter-centre displacement the operator allows
    dt: float = 1.0
    n_max: int = 10
    no_crossing: bool = True         # qp_core is always no-crossing: horizontal separation at any altitude
    field_amsl: float = None         # launch-site elevation (m AMSL); if set, loiters are planned with the
                                     # radius ArduPilot actually flies (density-scaled, at the highest layer): no two tracks cross or come within Sh, at ANY altitude
    export_tol: float = 2.0          # m, max deviation of exported waypoint polygon from the validated path
    bundle_max_turn_deg: float = 300.0
    calm_heading_deg: float = 0.0    # transition heading if wind ~ 0

    @property
    def uz(self):
        return self.gnss_v + self.tse_v

    @property
    def layer_spacing(self):
        return 10.0 * math.ceil((self.Sv + 2 * self.uz) / 10.0)

    def layers(self):
        n = int(math.floor((self.h_max - self.h_min) / self.layer_spacing + 1e-9)) + 1
        return [self.h_min + k * self.layer_spacing for k in range(n)]


@dataclass
class Wind:
    speed: float
    from_deg: float
    gust: float | None = None

    @property
    def g(self):
        return self.gust if self.gust is not None else self.speed

    def vec(self, speed=None):
        s = self.speed if speed is None else speed
        r = math.radians(self.from_deg)
        return np.array([-s * math.sin(r), -s * math.cos(r)])


@dataclass
class Mission:
    targets: list            # requested loiter centres [(x, y), ...]
    origin: tuple = (0.0, 0.0)
    name: str = "mission"



# ============================================================================
# helpers
# ============================================================================

def unit(v):
    n = np.linalg.norm(v)
    return v / n if n > 1e-9 else v * 0


def groundspeed(course_rad, Va, w):
    """Wind-triangle groundspeed along compass course(s) (rad) for air speed Va, wind vector w."""
    ux, uy = np.sin(course_rad), np.cos(course_rad)
    along = w[0] * ux + w[1] * uy
    cross = w[0] * uy - w[1] * ux
    return along + np.sqrt(np.maximum(Va ** 2 - cross ** 2, 1e-6))


def course_of(d):
    return math.atan2(d[0], d[1])


def ring_ring_distance(c1, R1, c2, R2):
    d = np.linalg.norm(np.asarray(c1) - np.asarray(c2))
    if d >= R1 + R2:
        return d - R1 - R2
    if d <= abs(R1 - R2):
        return abs(R1 - R2) - d
    return 0.0


def _wrap(a):
    return (a + math.pi) % (2 * math.pi) - math.pi



# ============================================================================
# 1  feasibility gate
# ============================================================================

def feasibility(m: Mission, p: Params, w: Wind):
    issues, info = [], {}
    n = len(m.targets)
    if n < 1 or n > p.n_max:
        issues.append(f"Fleet size {n} outside 1..{p.n_max}.")
    if w.speed > p.vtol_wind_max:
        issues.append(f"Sustained wind {w.speed:.1f} m/s exceeds VTOL limit {p.vtol_wind_max:.0f} m/s.")
    if w.g > p.vtol_gust_max:
        issues.append(f"Gust {w.g:.1f} m/s exceeds VTOL gust limit {p.vtol_gust_max:.0f} m/s.")
    for lbl, Va in (("cruise", p.Va_cruise), ("loiter", p.Va_loiter)):
        vg = Va - w.speed
        info[f"Vg_upwind_{lbl}"] = vg
        if vg < p.Vg_min:
            issues.append(f"Upwind groundspeed in {lbl} {vg:.1f} m/s below minimum {p.Vg_min:.0f} m/s.")
    R_req = (p.Va_loiter + w.g) ** 2 / (G * math.tan(math.radians(p.phi_loiter_max_deg)))
    info["R_req_bank"] = R_req
    if R_req > p.R_max:
        issues.append(f"Loiter radius needed for {p.phi_loiter_max_deg:.0f} deg bank at "
                      f"{p.Va_loiter + w.g:.0f} m/s groundspeed is {R_req:.0f} m > R_max {p.R_max:.0f} m.")
    L = p.layers()
    info["layers"] = L
    if p.h_min > p.h_max or not L:
        issues.append("No altitude layer fits between minimum safe altitude and ceiling.")
    return issues, info



# ============================================================================
# 2  loiter sizing
# ============================================================================

def ardupilot_loiter_radius(R_cmd, alt_amsl_m):
    """Radius ArduPlane actually flies for a commanded loiter radius: it scales the radius by
    EAS2TAS^2 (air density), so loiters at altitude are wider than commanded.  ISA troposphere.
    Verified against ArduPlane 4.7.3 SITL: within ~1.5 m at 884-1064 m AMSL (see sitl test)."""
    sigma = (1.0 - 2.25577e-5 * alt_amsl_m) ** 4.25588          # density ratio rho/rho0
    return R_cmd / sigma                                         # R * EAS2TAS^2


def loiter_commanded(p: Params, w: Wind):
    """Commanded loiter radius: nominal, grown only if the bank limit at gust groundspeed needs it.
    The bank check takes no credit for ArduPilot's density scaling (conservative)."""
    R_req = (p.Va_loiter + w.g) ** 2 / (G * math.tan(math.radians(p.phi_loiter_max_deg)))
    return max(p.R_nom, 5.0 * math.ceil(R_req / 5.0))


def loiter_geometry(p: Params, w: Wind):
    """(radius used for separation geometry, protected half-width e).  With field_amsl set, the
    geometry radius is the one ArduPilot flies at the highest layer (largest circle)."""
    R = loiter_commanded(p, w)
    if p.field_amsl is not None:
        R = ardupilot_loiter_radius(R, p.field_amsl + p.h_max)
    e = p.gnss_h + p.tse_nav + p.loiter_drift_k * w.g + p.loiter_entry_overshoot
    return R, e



# ============================================================================
# 3  launch pads and into-wind transition
# ============================================================================

def transition_profile(p: Params, w: Wind, dt=0.5):
    """Ground distance vs time for accelerate-into-headwind transition + settle leg."""
    Va, a, W = p.Va_cruise, p.trans_accel, w.speed
    t_acc = Va / a
    ts = np.arange(0, t_acc + p.trans_settle + dt, dt)
    v_air = np.minimum(a * ts, Va)
    v_g = np.maximum(v_air - W, 0.0)          # VTOL motors hold position until airspeed > wind
    s = np.concatenate([[0], np.cumsum(0.5 * (v_g[1:] + v_g[:-1]) * dt)])
    return ts, s


def pad_layout(m: Mission, p: Params, w: Wind, n):
    W = w.speed
    if W < 0.5:
        r = math.radians(p.calm_heading_deg)
        u_up = np.array([math.sin(r), math.cos(r)])
    else:
        u_up = -unit(w.vec())                 # point into the wind
    c = np.array([u_up[1], -u_up[0]])          # cross-wind axis
    tse_vtol = p.tse_vtol0 + p.tse_vtol_k * w.g
    need = p.Sh + 2 * (p.gnss_h + max(tse_vtol + 10.0, p.tse_nav))   # transition-phase buffer governs
    s = max(p.pad_spacing_min, 10 * math.ceil((need + 5.0) / 10))      # >= 5 m numerical margin
    o = np.asarray(m.origin, float)
    pads = [o + (k - (n - 1) / 2) * s * c for k in range(n)]
    ts, sp = transition_profile(p, w)
    L_t = sp[-1]
    tps = [pd + L_t * u_up for pd in pads]
    return pads, tps, u_up, s, L_t



# ============================================================================
# 4-5  loiter separation (centre nudging)
# ============================================================================

def loiter_conflict_edges(C, R, e, p: Params):
    n = len(C)
    E = []
    for i in range(n):
        for j in range(i + 1, n):
            need = R[i] + R[j] + e[i] + e[j] + p.Sh
            if np.linalg.norm(C[i] - C[j]) < need:
                E.append((i, j))
    return E


def all_colourings(n, E, k, limit=200000):
    adj = [set() for _ in range(n)]
    for i, j in E:
        adj[i].add(j); adj[j].add(i)
    order = sorted(range(n), key=lambda v: -len(adj[v]))
    out, col = [], [-1] * n

    def rec(idx):
        if len(out) >= limit:
            return
        if idx == n:
            out.append(col.copy()); return
        v = order[idx]
        used = {col[u] for u in adj[v] if col[u] >= 0}
        for c in range(k):
            if c not in used:
                col[v] = c; rec(idx + 1); col[v] = -1
    rec(0)
    return out


def colourable(n, E, k):
    return len(all_colourings(n, E, k, limit=1)) > 0


def nudge_centres(C0, R, e, p: Params, k, iters=400):
    """Push loiter centres apart (bounded displacement) until the conflict graph is k-colourable."""
    C = [c.copy() for c in C0]
    for it in range(iters):
        E = loiter_conflict_edges(C, R, e, p)
        if colourable(len(C), E, k):
            return C, True, it
        for i, j in E:
            d = C[j] - C[i]; dn = np.linalg.norm(d) + 1e-9
            need = R[i] + R[j] + e[i] + e[j] + p.Sh
            step = 0.15 * (need - dn) * d / dn
            C[i] -= step; C[j] += step
        for i in range(len(C)):
            off = C[i] - C0[i]; on = np.linalg.norm(off)
            if on > p.nudge_max:
                C[i] = C0[i] + off * p.nudge_max / on
    E = loiter_conflict_edges(C, R, e, p)
    return C, colourable(len(C), E, k), iters



# ============================================================================
# 6  routing: nested departure, tangent loiter entry
# ============================================================================

def tangent_points(P, c, R):
    d = np.asarray(P) - c; dn = np.linalg.norm(d)
    if dn <= R:
        return []
    a = math.acos(R / dn); b = math.atan2(d[1], d[0])
    return [c + R * np.array([math.cos(b + s * a), math.sin(b + s * a)]) for s in (1, -1)]


def cs_path(P, psi, Q, r, ds=5.0, force_side=None):
    """Turn (radius r) from position P / compass heading psi, then straight to Q.
    Returns sampled points (incl. P, excl. nothing) and exit heading. None if Q inside turn circle.
    force_side: +1 left (CCW) / -1 right (CW) to impose the turn direction."""
    h = np.array([math.sin(psi), math.cos(psi)])
    v = np.asarray(Q) - P
    crs = h[0] * v[1] - h[1] * v[0]           # >0 : Q to the left
    side = 1 if crs > 0 else -1               # +1 left (CCW), -1 right (CW)
    if force_side is not None:
        side = force_side
    nrm = np.array([-h[1], h[0]]) * side
    oc = P + r * nrm
    dq = np.asarray(Q) - oc; dqn = np.linalg.norm(dq)
    if dqn < r * 1.001:
        if force_side is not None:
            return None, None
        side = -side; nrm = -nrm; oc = P + r * nrm
        dq = np.asarray(Q) - oc; dqn = np.linalg.norm(dq)
        if dqn < r * 1.001:
            return None, None
    # tangent point on turn circle toward Q (direction of travel = side)
    beta = math.atan2(dq[1], dq[0]); alpha = math.acos(r / dqn)
    tp = beta + (-alpha if side == 1 else alpha)
    a0 = math.atan2(P[1] - oc[1], P[0] - oc[0])
    sweep = (tp - a0) % (2 * math.pi) if side == 1 else -((a0 - tp) % (2 * math.pi))
    if abs(sweep) > 2 * math.pi - 1e-6:
        sweep = 0.0
    narc = max(2, int(math.ceil(abs(sweep) * r / ds)) + 1)
    ang = a0 + np.linspace(0, sweep, narc)
    arc = np.stack([oc[0] + r * np.cos(ang), oc[1] + r * np.sin(ang)], 1)
    E = arc[-1]
    L = np.linalg.norm(np.asarray(Q) - E)
    nl = max(2, int(L / ds))
    line = E + np.linspace(0, 1, nl)[:, None] * (np.asarray(Q) - E)
    pts = np.vstack([arc, line[1:]])
    return pts, course_of(np.asarray(Q) - E)


def build_path(start, psi0, wps, c, R, direction, r_turn, ds=5.0, first=None):
    """Flyable ground path: CS turns through waypoints, tangent loiter entry (fixed-point).
    first=(radius, side) forces the radius and direction of the first turn (concentric departure)."""
    pts, P, psi = [np.asarray(start, float)[None]], np.asarray(start, float), psi0
    nturn = [0]

    def turn(P, psi, Q):
        if first is not None and nturn[0] == 0:
            return cs_path(P, psi, Q, first[0], ds, force_side=first[1])
        return cs_path(P, psi, Q, r_turn, ds)
    for wp in wps:
        seg, psi_n = turn(P, psi, wp); nturn[0] += 1
        if seg is None:
            return None
        pts.append(seg[1:]); P, psi = seg[-1], psi_n
    # loiter entry: line tangent to both last turn circle and the loiter circle
    E = P
    T = None
    for _ in range(8):
        tps = tangent_points(E, c, R)
        if not tps:
            return None
        cand = []
        for tpt in tps:
            dirv = unit(tpt - E)
            rot = (tpt - c)[0] * dirv[1] - (tpt - c)[1] * dirv[0]   # >0 CCW
            cand.append((tpt, 1 if rot > 0 else -1))
        T = [t for t, dd in cand if dd == direction][0]
        seg, psi_n = turn(P, psi, T)
        if seg is None:
            return None
        # exit point of the arc = first point where the path becomes straight
        d = np.diff(seg, axis=0); hd = np.arctan2(d[:, 0], d[:, 1])
        dh = np.abs((np.diff(hd) + math.pi) % (2 * math.pi) - math.pi)
        k = int(np.argmax(dh < 1e-4)) if np.any(dh < 1e-4) else len(seg) - 1
        E_new = seg[k]
        if np.linalg.norm(E_new - E) < 0.5:
            break
        E = E_new
    pts.append(seg[1:])
    nav = np.vstack(pts)
    # one loiter lap starting at T
    a0 = math.atan2(T[1] - c[1], T[0] - c[0])
    ang = a0 + direction * np.linspace(0, 2 * math.pi, int(2 * math.pi * R / ds) + 1)
    lap = np.stack([c[0] + R * np.cos(ang), c[1] + R * np.sin(ang)], 1)
    return nav, lap, T



# ============================================================================
# plan objects and trajectory prediction
# ============================================================================

@dataclass
class UAVPlan:
    uid: int
    pad: np.ndarray
    tp: np.ndarray
    layer: int
    alt: float
    target_req: np.ndarray
    centre: np.ndarray
    R: float
    e_loiter: float
    direction: int                 # +1 CCW, -1 CW
    waypoints: list
    nav: np.ndarray = None         # ground path TP -> loiter entry
    lap: np.ndarray = None
    t_launch: float = 0.0
    timeline: dict = field(default_factory=dict)


@dataclass
class PlanResult:
    ok: bool
    reasons: list
    wind: Wind
    params: Params
    mission: Mission
    uavs: list = field(default_factory=list)
    info: dict = field(default_factory=dict)


def path_times(pts, Va, w):
    d = np.diff(pts, axis=0); ds = np.linalg.norm(d, axis=1)
    crs = np.arctan2(d[:, 0], d[:, 1])
    vg = groundspeed(crs, Va, w)
    return np.concatenate([[0], np.cumsum(ds / vg)])


def trajectory(u: UAVPlan, p: Params, w: Wind, wvec=None, climb_rate=None):
    """Time-tagged trajectory relative to launch: dict of arrays, phases 0 climb, 1 transition, 2 nav, 3 loiter."""
    wv = w.vec() if wvec is None else wvec
    cr = p.climb_rate if climb_rate is None else climb_rate
    t_climb = u.alt / cr
    tc = np.arange(0, t_climb, 1.0)
    climb = np.column_stack([tc, np.repeat(u.pad[None], len(tc), 0), cr * tc, np.zeros(len(tc))])
    W_head = max(0.0, -(wv @ unit(u.tp - u.pad)))      # headwind component on transition
    ts, s = transition_profile(p, Wind(W_head, 0))
    s = s * (np.linalg.norm(u.tp - u.pad) / s[-1]) if s[-1] > 0 else s
    dirv = unit(u.tp - u.pad)
    tr = np.column_stack([t_climb + ts, u.pad[0] + s * dirv[0], u.pad[1] + s * dirv[1],
                          np.full(len(ts), u.alt), np.ones(len(ts))])
    t0 = tr[-1, 0]
    tn = t0 + path_times(u.nav, p.Va_cruise, wv)
    nav = np.column_stack([tn, u.nav, np.full(len(tn), u.alt), np.full(len(tn), 2)])
    tl = tn[-1] + path_times(u.lap, p.Va_loiter, wv)
    lap = np.column_stack([tl, u.lap, np.full(len(tl), u.alt), np.full(len(tl), 3)])
    T = np.vstack([climb, tr, nav[1:], lap[1:]])
    return {"t": T[:, 0], "x": T[:, 1], "y": T[:, 2], "z": T[:, 3], "ph": T[:, 4],
            "t_entry": tn[-1], "period": tl[-1] - tl[0], "t_climb": t_climb, "t_trans_end": t0}


def sample(tr, t_launch, tgrid):
    """Sample trajectory on a global time grid; loiter repeats with its period."""
    tl = tgrid - t_launch
    active = tl >= 0
    t_end = tr["t"][-1]; t_e = tr["t_entry"]; P = tr["period"]
    tt = np.where(tl > t_end, t_e + np.mod(tl - t_e, P), np.maximum(tl, 0))
    x = np.interp(tt, tr["t"], tr["x"]); y = np.interp(tt, tr["t"], tr["y"])
    z = np.interp(tt, tr["t"], tr["z"]); z = np.where(active, z, 0.0)
    ph = np.where(tl > t_end, 3, np.round(np.interp(tt, tr["t"], tr["ph"])))
    ph = np.where(active, ph, -1)
    return x, y, z, ph, np.maximum(tl, 0)


def uncertainty(ph, t_air, p: Params, w: Wind, e_loiter, t_climb=None):
    """Horizontal / vertical position-uncertainty radii (m) and along-track timing window (s)."""
    tse_vtol = p.tse_vtol0 + p.tse_vtol_k * w.g
    uh = np.select([ph == 0, ph == 1, ph == 2, ph == 3],
                   [p.gnss_h + tse_vtol, p.gnss_h + tse_vtol + 10, p.gnss_h + p.tse_nav,
                    np.full_like(t_air, e_loiter)], 0.0)
    uz = np.where(ph == 0, p.uz + 2.0, p.uz)
    tc = t_climb if t_climb is not None else 0.0
    t_after = np.maximum(t_air - tc, 0.0)
    dt_win = (p.launch_tol + p.climb_tol * np.minimum(t_air, tc)
              + np.minimum(p.wind_err / p.Va_cruise * t_after, p.timing_cap))
    dt_win = np.where(ph >= 0, dt_win, 0.0)
    return uh, uz, dt_win



# ============================================================================
# 7  exact geometry checks
# ============================================================================

def _seg_point_dist(A, B, P):
    """Exact distance from points P to segments AB (all arrays broadcast, shape (...,2))."""
    AB = B - A; AP = P - A
    L2 = np.sum(AB * AB, -1)
    t = np.clip(np.sum(AP * AB, -1) / np.where(L2 > 0, L2, 1.0), 0.0, 1.0)
    Q = A + t[..., None] * AB
    return np.linalg.norm(P - Q, axis=-1)


def _cross(o, a, b):
    return (a[..., 0] - o[..., 0]) * (b[..., 1] - o[..., 1]) - (a[..., 1] - o[..., 1]) * (b[..., 0] - o[..., 0])


def polyline_distance(P, Q, cutoff):
    """Exact minimum distance between polylines P and Q (segment to segment), and the number of
    proper crossings.  Only segment pairs whose sampled vertices come within `cutoff` + segment
    length are examined exactly; any pair farther apart cannot be closer than `cutoff`."""
    from scipy.spatial import cKDTree
    P = np.asarray(P, float); Q = np.asarray(Q, float)
    segP = np.linalg.norm(np.diff(P, axis=0), axis=1).max(initial=0)
    segQ = np.linalg.norm(np.diff(Q, axis=0), axis=1).max(initial=0)
    tq = cKDTree(Q)
    dk = float(tq.query(P)[0].min())                  # vertex-to-vertex minimum (upper bound on true min)
    rad = min(cutoff, dk) + segP + segQ               # every segment pair that could be closer is inside this
    pairs = tq.query_ball_point(P, rad)
    I, J = [], []
    for i, js in enumerate(pairs):
        for j in js:
            for ii in (i - 1, i):
                for jj in (j - 1, j):
                    if 0 <= ii < len(P) - 1 and 0 <= jj < len(Q) - 1:
                        I.append(ii); J.append(jj)
    if not I:
        d_far = float(cKDTree(Q).query(P)[0].min())
        return d_far, 0, []
    IJ = np.unique(np.array([I, J]).T, axis=0)
    a, b = P[IJ[:, 0]], P[IJ[:, 0] + 1]; c, d = Q[IJ[:, 1]], Q[IJ[:, 1] + 1]
    d1, d2 = _cross(a, b, c), _cross(a, b, d); d3, d4 = _cross(c, d, a), _cross(c, d, b)
    inter = (d1 * d2 < 0) & (d3 * d4 < 0)
    dist = np.minimum.reduce([_seg_point_dist(a, b, c), _seg_point_dist(a, b, d),
                              _seg_point_dist(c, d, a), _seg_point_dist(c, d, b)])
    dist = np.where(inter, 0.0, dist)
    pts = [tuple(np.round(a[k])) for k in np.where(inter)[0]]
    # crossings counted once per crossing location (adjacent segment pairs can report the same one)
    uniq = []
    for q in pts:
        if all(abs(q[0] - u[0]) + abs(q[1] - u[1]) > 15 for u in uniq):
            uniq.append(q)
    return float(dist.min()), len(uniq), uniq


def polyline_point_distance(P, c):
    P = np.asarray(P, float)
    return float(_seg_point_dist(P[:-1], P[1:], np.broadcast_to(np.asarray(c, float), (len(P) - 1, 2))).min())


def track_of(u):
    """Full horizontal track: pad -> transition point -> route (incl. turns) -> loiter entry."""
    return np.vstack([u.pad[None], u.nav])


def track_crossings(U):
    """Plan-view crossings between every pair of complete tracks including loiter rings.
    Returns list of (uid_a, uid_b, n_crossings, min_distance_m, vertical_separation_m)."""
    out = []
    for A, B in itertools.combinations(U, 2):
        PA = np.vstack([track_of(A), A.lap]); PB = np.vstack([track_of(B), B.lap])
        d, n, _ = polyline_distance(PA, PB, 200.0)
        out.append((A.uid, B.uid, n, d, abs(A.alt - B.alt)))
    return out


def strict_static_checks(U, p: Params, w: Wind):
    """Strict mode: EVERY pair, whatever its altitude, must be horizontally separated everywhere.
    Exact segment geometry; no departure-zone exemption; tracks may not touch or cross."""
    out = []
    e_r = p.gnss_h + p.tse_nav
    u_tr = p.gnss_h + p.tse_vtol0 + p.tse_vtol_k * w.g + 10.0
    u_tk = max(e_r, u_tr)
    u_cl = p.gnss_h + p.tse_vtol0 + p.tse_vtol_k * w.g
    for A, B in itertools.combinations(U, 2):
        dr = ring_ring_distance(A.centre, A.R, B.centre, B.R)
        need = p.Sh + A.e_loiter + B.e_loiter
        if dr < need:
            out.append(("loiter-loiter", A.uid, B.uid, dr, need))
        TA_, TB_ = track_of(A), track_of(B)
        for X, Y, TX in ((A, B, TA_), (B, A, TB_)):
            d = polyline_point_distance(TX, Y.centre) - Y.R
            need2 = p.Sh + u_tk + Y.e_loiter
            if d < need2:
                out.append(("track-loiter", X.uid, Y.uid, d, need2))
            dpad = polyline_point_distance(TX, Y.pad)
            need4 = p.Sh + u_tk + u_cl
            if dpad < need4:
                out.append(("track-climb column", X.uid, Y.uid, dpad, need4))
        dmin, ncross, _ = polyline_distance(TA_, TB_, p.Sh + 2 * u_tk + 50)
        need3 = p.Sh + 2 * u_tk
        if ncross or dmin < need3:
            out.append(("track-track", A.uid, B.uid, dmin, need3))
    return out



# ============================================================================
# 8  4D separation check and launch sequencing
# ============================================================================

def _shift(a, k, fill):
    if k == 0:
        return a
    out = np.empty_like(a)
    if k > 0:
        out[:-k] = a[k:]; out[-k:] = fill if fill is not None else a[-1]
    else:
        out[-k:] = a[:k]; out[:-k] = fill if fill is not None else a[0]
    return out


def _interval_min_point(xa, ya, xb, yb):
    """Exact minimum horizontal distance over each interval [k, k+1] for linearly moving points."""
    rx, ry = xa - xb, ya - yb
    dx = np.append(rx[1:], rx[-1]) - rx; dy = np.append(ry[1:], ry[-1]) - ry
    vv = dx * dx + dy * dy
    tau = np.where(vv > 1e-12, np.clip(-(rx * dx + ry * dy) / np.where(vv > 1e-12, vv, 1.0), 0.0, 1.0), 0.0)
    return np.hypot(rx + tau * dx, ry + tau * dy)


def _interval_min_abs(d):
    """Minimum of |d| over each interval for linearly varying d (0 if it changes sign)."""
    dn = np.append(d[1:], d[-1])
    return np.where(d * dn <= 0, 0.0, np.minimum(np.abs(d), np.abs(dn)))


def _interval_lower(f, step):
    """Lower bound of a Lipschitz function over each interval, |df/dt| <= step per interval."""
    fn = np.append(f[1:], f[-1])
    return np.minimum(np.minimum(f, fn), (f + fn - step) / 2.0)


def pair_margin(sa, sb, ua, ub, Ra, Rb, p: Params):
    """Separation index m(t) = min over admissible relative timing shifts of
    max(horizontal distance / required, vertical distance / required).  m >= 1 is safe.
    Distances are the exact minima over each 1 s interval (closest point of approach between samples),
    not just the values at the samples.  In strict no-crossing mode the vertical term is ignored:
    aircraft must be horizontally separated whatever their altitude."""
    xa, ya, za, pha = sa[:4]
    act_a = pha >= 0
    win = ua["dt"] + ub["dt"]
    K = int(math.ceil(np.max(win))) if np.any(act_a) else 0
    ca, cb = ua["centre"], ub["centre"]
    rr = ring_ring_distance(ca, Ra, cb, Rb)
    need_v = p.Sv + ua["uz"] + ub["uz"]
    step_a = np.hypot(np.append(np.diff(xa), 0.0), np.append(np.diff(ya), 0.0))
    best = np.full(len(xa), np.inf); dh_b = np.full(len(xa), np.inf); dz_b = np.full(len(xa), np.inf)
    for k in range(-K, K + 1, max(1, int(p.dt))):
        xb = _shift(sb[0], k, None); yb = _shift(sb[1], k, None); zb = _shift(sb[2], k, None)
        phb = _shift(sb[3], k, None); uhb = _shift(ub["uh"], k, None)
        ok = (np.abs(k) <= win) & act_a & (phb >= 0)
        if not ok.any():
            continue
        step_b = np.hypot(np.append(np.diff(xb), 0.0), np.append(np.diff(yb), 0.0))
        dh = _interval_min_point(xa, ya, xb, yb)
        la, lb = pha == 3, phb == 3
        # a loitering aircraft occupies its whole ring: its phase on the orbit is never assumed
        d_rb = _interval_lower(np.abs(np.hypot(xa - cb[0], ya - cb[1]) - Rb), step_a)
        d_ra = _interval_lower(np.abs(np.hypot(xb - ca[0], yb - ca[1]) - Ra), step_b)
        dh = np.where(la & lb, rr, np.where(lb, np.minimum(dh, d_rb), np.where(la, np.minimum(dh, d_ra), dh)))
        need_h = p.Sh + ua["uh"] + uhb
        dz = _interval_min_abs(za - zb)
        m = dh / need_h if p.no_crossing else np.maximum(dh / need_h, dz / need_v)
        m = np.where(ok, m, np.inf)
        upd = m < best
        best = np.where(upd, m, best); dh_b = np.where(upd, dh, dh_b); dz_b = np.where(upd, dz, dz_b)
    return best, dh_b, dz_b


def evaluate_4d(U, p: Params, w: Wind, t_launch, horizon=None):
    trs = [trajectory(u, p, w) for u in U]
    if horizon is None:
        horizon = max(t_launch[i] + trs[i]["t_entry"] + 2 * trs[i]["period"] for i in range(len(U)))
    tg = np.arange(0, horizon, p.dt)
    S, UU = [], []
    for i, u in enumerate(U):
        s = sample(trs[i], t_launch[i], tg)
        uh, uz, dtw = uncertainty(s[3], s[4], p, w, u.e_loiter, trs[i]["t_climb"])
        S.append(s); UU.append({"uh": uh, "uz": uz, "dt": dtw, "centre": u.centre})
    M = {}
    for a, b in itertools.combinations(range(len(U)), 2):
        M[(a, b)] = pair_margin(S[a], S[b], UU[a], UU[b], U[a].R, U[b].R, p)
    return tg, trs, S, UU, M


def schedule_launches(U, p: Params, w: Wind):
    order = sorted(range(len(U)), key=lambda i: (-U[i].alt, -len(U[i].nav)))
    trs = [trajectory(u, p, w) for u in U]
    horizon = max(trs[i]["t_entry"] + 2 * trs[i]["period"] for i in range(len(U))) + 2 * p.max_launch_delay
    tg = np.arange(0, horizon, p.dt)
    t_launch = [None] * len(U)
    S = [None] * len(U); UU = [None] * len(U)
    t_next = 0.0
    for i in order:
        tl = t_next
        while True:
            s = sample(trs[i], tl, tg)
            uh, uz, dtw = uncertainty(s[3], s[4], p, w, U[i].e_loiter, trs[i]["t_climb"])
            ui = {"uh": uh, "uz": uz, "dt": dtw, "centre": U[i].centre}
            ok = True
            for j in range(len(U)):
                if t_launch[j] is None:
                    continue
                m, _, _ = pair_margin(s, S[j], ui, UU[j], U[i].R, U[j].R, p)
                if np.min(m) < 1.0:
                    ok = False; break
            if ok:
                break
            tl += p.delay_step
            if tl > p.max_launch_delay:
                return None, f"UAV {U[i].uid}: no conflict-free launch slot within {p.max_launch_delay:.0f} s"
        t_launch[i] = tl; S[i] = s; UU[i] = ui
        t_next = tl + p.launch_stagger
    return t_launch, None



# ============================================================================
# planner entry point and re-plan trigger
# ============================================================================

def plan(m: Mission, p: Params, w: Wind):
    """No-crossing planner.  Every track is horizontally separated from every other track and
    loiter at all times, independent of altitude (layers add vertical margin on top).
    Departure: pads on a cross-wind line, transitions into the wind, then ONE common turn centre
    so the lanes fly concentric arcs (nested, never crossing), each lane leaving the arc on the
    tangent that points at its own loiter.  Lane order = order of required turn, so the rays fan out."""
    issues, info = feasibility(m, p, w)
    if issues:
        return PlanResult(False, issues, w, p, m, info=info)
    n = len(m.targets)
    R, e = loiter_geometry(p, w)
    pads, tps, u_up, s_pad, L_t = pad_layout(m, p, w, n)
    psi0 = course_of(u_up)
    r_min = (p.Va_cruise + w.g) ** 2 / (G * math.tan(math.radians(p.phi_nav_max_deg)))
    info.update(R=R, e_loiter=e, pad_spacing=s_pad, L_trans=L_t, heading_deg=math.degrees(psi0) % 360,
                r_turn=r_min, mode="no-crossing")
    o = np.asarray(m.origin, float)
    C0 = [np.asarray(t, float) for t in m.targets]
    Rl, el = [R] * n, [e] * n
    for k, c in enumerate(C0):
        if np.linalg.norm(c - o) + R + e > p.geofence_R:
            return PlanResult(False, [f"Loiter target {k+1} protected volume leaves the geofence."], w, p, m, info=info)
    # 1  every pair of loiters horizontally separated (graph must have NO edges)
    E = loiter_conflict_edges(C0, Rl, el, p)
    C = C0
    if E:
        C, okc, _ = nudge_centres(C0, Rl, el, p, 1)
        info["nudged"] = True
        if not okc:
            E = loiter_conflict_edges(C, Rl, el, p)
            return PlanResult(False, [f"{len(E)} loiter pair(s) are closer than {2*R + 2*e + p.Sh:.0f} m centre to centre "
                                      f"and cannot be moved apart within {p.nudge_max:.0f} m; tracks would have to share airspace."],
                              w, p, m, info=dict(info, edges=E, centres=C, C0=C0))
    info["edges"] = []
    L = p.layers()
    c_axis = np.array([u_up[1], -u_up[0]])            # right of the transition heading
    e_r = p.gnss_h + p.tse_nav
    best = None
    for side in (-1, 1):                               # -1 right (clockwise) turn, +1 left
        inner = n - 1 if side == -1 else 0
        Cc = tps[inner] + r_min * (c_axis if side == -1 else -c_axis)
        lanes = sorted(range(n), key=lambda k: np.linalg.norm(tps[k] - Cc))     # inner -> outer
        # required turn for each target (from the transition heading, in the turn direction)
        def sweep(c):
            brg = course_of(c - Cc)
            return ((-side) * _wrap(brg - psi0)) % (2 * math.pi)
        for order in (1, -1):
            tg = sorted(range(n), key=lambda k: order * -sweep(C[k]))         # order=1: largest sweep -> inner lane
            assign = {lanes[j]: tg[j] for j in range(n)}
            U = []
            for j, i in enumerate(lanes):
                k = assign[i]
                U.append(UAVPlan(uid=i + 1, pad=pads[i], tp=tps[i], layer=j % len(L), alt=L[j % len(L)],
                                 target_req=C0[k], centre=C[k], R=R, e_loiter=e, direction=-1, waypoints=[]))
            ok = True
            for j, u in enumerate(U):
                r_k = float(np.linalg.norm(u.tp - Cc))
                obst = [(v.centre, v.R + v.e_loiter + p.Sh + e_r) for v in U if v.uid != u.uid]
                cand = None
                for direction in (-1, 1):
                    res = build_path(u.tp, psi0, [], u.centre, u.R, direction, r_min, first=(r_k, side))
                    if res is None:
                        continue
                    nav, lap, T = res
                    turned = np.sum(np.abs(np.diff(np.unwrap(np.arctan2(np.diff(nav[:, 0]), np.diff(nav[:, 1]))))))
                    if math.degrees(turned) > p.bundle_max_turn_deg:
                        continue
                    clr = min(np.min(np.linalg.norm(nav - oo, axis=1) - rho) for (oo, rho) in obst) if obst else 1e9
                    L_ = np.sum(np.linalg.norm(np.diff(nav, axis=0), axis=1))
                    sc = (clr >= 0, -L_)
                    if cand is None or sc > cand[0]:
                        cand = (sc, direction, nav, lap, T)
                if cand is None:
                    ok = False; break
                _, u.direction, u.nav, u.lap, T = cand
                u.waypoints = [T]
                u.turn_centre, u.turn_radius, u.turn_side = Cc, r_k, side
            if not ok:
                continue
            viol = strict_static_checks(U, p, w)
            tot = sum(np.sum(np.linalg.norm(np.diff(u.nav, axis=0), axis=1)) for u in U)
            sc = (len(viol), tot)
            if best is None or sc < best[0]:
                best = (sc, U, viol, side)
    if best is None:
        return PlanResult(False, ["No flyable no-crossing departure geometry found."], w, p, m, info=info)
    _, U, viol, side = best
    U = sorted(U, key=lambda u: u.uid)
    info["turn_side"] = "right" if side == -1 else "left"
    if viol:
        kinds = {}
        for v in viol:
            kinds[v[0]] = kinds.get(v[0], 0) + 1
        return PlanResult(False, [f"No-crossing mode cannot separate every track: " +
                                  ", ".join(f"{v} {k}" for k, v in kinds.items()) +
                                  f" violation(s), e.g. {viol[0][0]} UAV{viol[0][1]}-UAV{viol[0][2]} "
                                  f"{viol[0][3]:.0f} m < {viol[0][4]:.0f} m"], w, p, m, uavs=U, info=dict(info, viol=viol))
    for u in U:
        u.R_cmd = loiter_commanded(p, w)
    info["R_cmd"] = loiter_commanded(p, w)
    t_launch, err = schedule_launches(U, p, w)
    if t_launch is None:
        return PlanResult(False, [err], w, p, m, uavs=U, info=info)
    for u, tl in zip(U, t_launch):
        u.t_launch = tl
    tg, trs, S, UU, M = evaluate_4d(U, p, w, t_launch)
    mins = {k: float(np.min(v[0])) for k, v in M.items()}
    worst = min(mins.values())
    info.update(min_margin=worst, pair_min=mins)
    if worst < 1.0:
        return PlanResult(False, [f"4D validation failed: worst separation index {worst:.2f} < 1"], w, p, m, uavs=U, info=info)
    for u, tr in zip(U, trs):
        u.timeline = {"launch": u.t_launch, "at_alt": u.t_launch + tr["t_climb"],
                      "transition_done": u.t_launch + tr["t_trans_end"], "loiter_entry": u.t_launch + tr["t_entry"],
                      "loiter_period": tr["period"]}
    return PlanResult(True, [], w, p, m, uavs=U, info=info)


def needs_replan(w_old: Wind, w_new: Wind, dv=2.0, ddir=15.0):
    dvec = np.linalg.norm(w_old.vec() - w_new.vec())
    dd = abs((w_new.from_deg - w_old.from_deg + 180) % 360 - 180)
    return dvec > dv or (dd > ddir and max(w_old.speed, w_new.speed) > 2) or abs(w_new.g - w_old.g) > dv



# ============================================================================
# geodesy (WGS-84, exact)
# ============================================================================

def _geodetic_to_ecef(lat, lon, h):
    la, lo = math.radians(lat), math.radians(lon)
    N = WGS_A / math.sqrt(1 - WGS_E2 * math.sin(la) ** 2)
    return np.array([(N + h) * math.cos(la) * math.cos(lo), (N + h) * math.cos(la) * math.sin(lo),
                     (N * (1 - WGS_E2) + h) * math.sin(la)])


def _ecef_to_geodetic(X):
    x, y, z = X
    lon = math.atan2(y, x); pr = math.hypot(x, y)
    lat = math.atan2(z, pr * (1 - WGS_E2)); h = 0.0
    for _ in range(10):                              # converges to < 1e-12 rad
        N = WGS_A / math.sqrt(1 - WGS_E2 * math.sin(lat) ** 2)
        h = pr / math.cos(lat) - N
        lat = math.atan2(z, pr * (1 - WGS_E2 * N / (N + h)))
    return math.degrees(lat), math.degrees(lon), h


def enu_to_geodetic(e, n, lat0, lon0, h0=0.0, up=0.0):
    """Exact local-tangent-plane (ENU) -> WGS-84 latitude/longitude."""
    la, lo = math.radians(lat0), math.radians(lon0)
    Rm = np.array([[-math.sin(lo), -math.sin(la) * math.cos(lo), math.cos(la) * math.cos(lo)],
                   [math.cos(lo), -math.sin(la) * math.sin(lo), math.cos(la) * math.sin(lo)],
                   [0.0, math.cos(la), math.sin(la)]])
    X = _geodetic_to_ecef(lat0, lon0, h0) + Rm @ np.array([e, n, up])
    lat, lon, _ = _ecef_to_geodetic(X)
    return lat, lon



# ============================================================================
# mission output
# ============================================================================

def simplify(P, tol):
    """Douglas-Peucker: fewest vertices whose polygon stays within `tol` metres of P."""
    P = np.asarray(P, float)
    keep = np.zeros(len(P), bool); keep[0] = keep[-1] = True
    stack = [(0, len(P) - 1)]
    while stack:
        i, j = stack.pop()
        if j <= i + 1:
            continue
        d = _seg_point_dist(np.broadcast_to(P[i], (j - i - 1, 2)), np.broadcast_to(P[j], (j - i - 1, 2)), P[i + 1:j])
        k = int(np.argmax(d))
        if d[k] > tol:
            keep[i + 1 + k] = True
            stack += [(i, i + 1 + k), (i + 1 + k, j)]
    return P[keep]


def mission_points(u: UAVPlan, tol):
    """Waypoints the autopilot flies: transition point, then the validated path (turn arcs included)
    reduced to a polygon that never deviates from it by more than `tol` m, ending at the loiter
    tangent entry point."""
    return simplify(u.nav, tol)


def heading_for_course(course_rad, Va, w):
    """Aircraft heading (rad, true) that makes good `course` in wind w: air vector = ground - wind."""
    vg = groundspeed(course_rad, Va, w)
    gx, gy = vg * math.sin(course_rad), vg * math.cos(course_rad)
    return math.atan2(gx - w[0], gy - w[1]), float(vg)


def export_qgc(u: UAVPlan, lat0, lon0, tol=2.0):
    """ArduPilot / QGC WPL 110: home, VTOL_TAKEOFF, waypoints tracing the validated path, LOITER_UNLIM."""
    lines = ["QGC WPL 110"]
    la, lo = enu_to_geodetic(*u.pad, lat0, lon0)
    lines.append(f"0\t1\t0\t16\t0\t0\t0\t0\t{la:.8f}\t{lo:.8f}\t0\t1")
    lines.append(f"1\t0\t3\t84\t0\t0\t0\t0\t{la:.8f}\t{lo:.8f}\t{u.alt:.1f}\t1")       # MAV_CMD_NAV_VTOL_TAKEOFF
    seq = 2
    for wp in mission_points(u, tol):
        la, lo = enu_to_geodetic(*wp, lat0, lon0)
        lines.append(f"{seq}\t0\t3\t16\t0\t0\t0\t0\t{la:.8f}\t{lo:.8f}\t{u.alt:.1f}\t1"); seq += 1
    la, lo = enu_to_geodetic(*u.centre, lat0, lon0)
    Rc = getattr(u, "R_cmd", u.R)
    rad = Rc if u.direction == -1 else -Rc             # ArduPilot: +radius CW, -radius CCW
    lines.append(f"{seq}\t0\t3\t17\t0\t0\t{rad:.0f}\t0\t{la:.8f}\t{lo:.8f}\t{u.alt:.1f}\t1")  # MAV_CMD_NAV_LOITER_UNLIM
    return "\n".join(lines) + "\n"



# ============================================================================
# GCS interface: lat/lon in, mission items out
# ============================================================================
def geodetic_to_enu(lat, lon, lat0, lon0, h0=0.0):
    """Exact WGS-84 latitude/longitude -> local east/north (m) on the tangent plane at (lat0, lon0)."""
    la, lo = math.radians(lat0), math.radians(lon0)
    Rm = np.array([[-math.sin(lo), math.cos(lo), 0.0],
                   [-math.sin(la) * math.cos(lo), -math.sin(la) * math.sin(lo), math.cos(la)],
                   [math.cos(la) * math.cos(lo), math.cos(la) * math.sin(lo), math.sin(la)]])
    X0 = _geodetic_to_ecef(lat0, lon0, h0)
    h = h0
    for _ in range(4):                    # find the point on (lat, lon)'s normal that lies on the tangent plane,
        d = Rm @ (_geodetic_to_ecef(lat, lon, h) - X0)   # so this is the exact inverse of enu_to_geodetic
        h -= d[2]
    return float(d[0]), float(d[1])


MAV_CMD_NAV_WAYPOINT, MAV_CMD_NAV_LOITER_UNLIM, MAV_CMD_NAV_VTOL_TAKEOFF = 16, 17, 84
MAV_FRAME_GLOBAL, MAV_FRAME_GLOBAL_RELATIVE_ALT = 0, 3


def mission_items(u: UAVPlan, lat0, lon0, takeoff_alt=None, cruise_alt=None, tol=2.0, home_amsl=0.0):
    """MAVLink mission for one UAV, ready for MISSION_ITEM_INT upload (seq 0 = home).
    takeoff_alt: VTOL takeoff height (default: the UAV's assigned altitude);
    cruise_alt: route/loiter height (default: the UAV's assigned altitude)."""
    alt = u.alt if cruise_alt is None else cruise_alt
    tko = alt if takeoff_alt is None else takeoff_alt
    la, lo = enu_to_geodetic(*u.pad, lat0, lon0)
    items = [dict(seq=0, frame=MAV_FRAME_GLOBAL, command=MAV_CMD_NAV_WAYPOINT, param3=0.0, lat=la, lon=lo, alt=float(home_amsl), role="home"),
             dict(seq=1, frame=MAV_FRAME_GLOBAL_RELATIVE_ALT, command=MAV_CMD_NAV_VTOL_TAKEOFF, param3=0.0, lat=la, lon=lo, alt=tko, role="vtol_takeoff")]
    for k, q in enumerate(mission_points(u, tol)):
        wl, wo = enu_to_geodetic(*q, lat0, lon0)
        role = "transition_point" if k == 0 else "route"
        items.append(dict(seq=len(items), frame=MAV_FRAME_GLOBAL_RELATIVE_ALT, command=MAV_CMD_NAV_WAYPOINT, param3=0.0,
                          lat=wl, lon=wo, alt=alt, role=role))
    cl, co = enu_to_geodetic(*u.centre, lat0, lon0)
    Rc = getattr(u, "R_cmd", u.R)
    items.append(dict(seq=len(items), frame=MAV_FRAME_GLOBAL_RELATIVE_ALT, command=MAV_CMD_NAV_LOITER_UNLIM,
                      param3=float(Rc if u.direction == -1 else -Rc), lat=cl, lon=co, alt=alt, role="loiter_unlim"))
    return items


def plan_from_json(req: dict) -> dict:
    """GCS entry point.  Request:
    {
      "launch": {"lat": .., "lon": .., "alt_amsl": ..},          # launch point = local origin; alt_amsl optional
      "targets": [{"lat": .., "lon": ..}, ...],                  # one loiter centre per UAV, 3..10 (1..10 accepted)
      "wind": {"speed": m/s, "from_deg": deg true, "gust": m/s},  # gust optional (defaults to speed)
      "params": {"Va_cruise": 18, "phi_nav_max_deg": 30, ...},   # optional overrides of Params fields
      "takeoff_alt": 35, "cruise_alt": null                       # optional; null = planner-assigned layer altitude
    }
    Response: {"ok": bool, "reasons": [...], "uavs": [...], "summary": {...}}"""
    L = req["launch"]; lat0, lon0 = float(L["lat"]), float(L["lon"])
    targets = [geodetic_to_enu(float(t["lat"]), float(t["lon"]), lat0, lon0) for t in req["targets"]]
    pr = dict(req.get("params") or {})
    if L.get("alt_amsl") is not None and "field_amsl" not in pr:
        pr["field_amsl"] = float(L["alt_amsl"])
    p = Params(**pr)
    wj = req["wind"]; w = Wind(float(wj["speed"]), float(wj["from_deg"]), None if wj.get("gust") is None else float(wj["gust"]))
    r = plan(Mission(targets), p, w)
    out = {"ok": bool(r.ok), "reasons": list(r.reasons), "uavs": [], "summary": {}}
    if not r.ok:
        return out
    cruise = req.get("cruise_alt"); tko = req.get("takeoff_alt")
    cr = track_crossings(r.uavs)
    for u in sorted(r.uavs, key=lambda u: u.uid):
        k = int(np.argmin([np.linalg.norm(np.asarray(u.target_req) - np.asarray(t)) for t in targets]))
        ca = None if cruise is None else (cruise[u.uid - 1] if isinstance(cruise, list) else float(cruise))
        out["uavs"].append({
            "uid": u.uid, "target_index": k, "alt_assigned": u.alt, "launch_time_s": float(u.t_launch),
            "loiter_entry_time_s": float(u.timeline["loiter_entry"]),
            "loiter": {"radius_cmd": float(getattr(u, "R_cmd", u.R)), "radius_flown_planned": float(u.R),
                       "direction": "CW" if u.direction == -1 else "CCW"},
            "route_length_m": float(np.sum(np.linalg.norm(np.diff(u.nav, axis=0), axis=1))),
            "mission_items": mission_items(u, lat0, lon0, tko, ca, p.export_tol, L.get("alt_amsl") or 0.0)})
    out["summary"] = {"worst_separation_index": float(r.info["min_margin"]),
                      "track_crossings": int(sum(c[2] for c in cr)),
                      "closest_track_distance_m": float(min(c[3] for c in cr)) if cr else None,
                      "pad_spacing_m": float(r.info["pad_spacing"]), "transition_heading_deg": float(r.info["heading_deg"]),
                      "turn_side": r.info.get("turn_side"), "loiter_radius_cmd_m": float(r.info.get("R_cmd", r.info["R"])),
                      "all_loitering_by_s": float(max(u.timeline["loiter_entry"] for u in r.uavs))}
    return out


if __name__ == "__main__":
    req = json.load(open(sys.argv[1])) if len(sys.argv) > 1 else json.load(sys.stdin)
    json.dump(plan_from_json(req), sys.stdout, indent=1)
