"""
quadplane_planner.py - automatic, conflict-free mission planning for up to 10 QuadPlanes.

Each UAV gets:  VTOL takeoff to an assigned safe altitude  ->  into-wind transition
                ->  individual waypoint route  ->  unlimited loiter (300 m nominal radius).

Pipeline (plan()):
  1  Wind / mission feasibility gate
  2  Per-UAV loiter sizing (bank limit at worst-case gust groundspeed) + protected annulus
  3  Launch-pad layout cross-wind, transition legs into the headwind
  4  UAV -> loiter target assignment (Hungarian, wind-aware flight time)
  5  Altitude-layer assignment = graph colouring of the loiter conflict graph
     (loiter-centre nudging when the graph cannot be coloured with the available layers)
  6  Route generation with detours around same-layer protected volumes, flyable
     turn-then-straight geometry, tangent loiter entry, loiter direction choice
  7  Static (time-independent) validation of waypoints, segments and full loiter rings
  8  4D trajectory prediction with position uncertainty + launch sequencing
  9  Accept (mission files) or REJECT (reasons) - never a partial plan

Coordinates: local ENU metres (x east, y north), heights AGL. Wind given meteorologically
(speed m/s, direction it blows FROM, degrees true).
"""
from __future__ import annotations
import math, itertools, json
from dataclasses import dataclass, field, asdict
import numpy as np
from scipy.optimize import linear_sum_assignment
from scipy.spatial.distance import cdist
from scipy.signal import lfilter

G = 9.80665


# ----------------------------------------------------------------------------- parameters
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
    no_crossing: bool = True         # strict mode (default)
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


# ----------------------------------------------------------------------------- helpers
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


def ring_distance(p, c, R):
    return abs(np.linalg.norm(np.asarray(p) - c) - R)


def ring_ring_distance(c1, R1, c2, R2):
    d = np.linalg.norm(np.asarray(c1) - np.asarray(c2))
    if d >= R1 + R2:
        return d - R1 - R2
    if d <= abs(R1 - R2):
        return abs(R1 - R2) - d
    return 0.0


# ----------------------------------------------------------------------------- 1 feasibility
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


# ----------------------------------------------------------------------------- 2 loiter sizing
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


# ----------------------------------------------------------------------------- 3 pads & transition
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


# ----------------------------------------------------------------------------- 5 layer colouring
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


# ----------------------------------------------------------------------------- 6 routing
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


def seg_disc_hit(A, B, o, rho):
    AB = B - A; L2 = AB @ AB
    t = np.clip(((o - A) @ AB) / L2, 0, 1) if L2 > 0 else 0
    q = A + t * AB
    return np.linalg.norm(o - q) < rho, t, q


def route_waypoints(start, goal_c, goal_R, obstacles, max_detours=6):
    """Straight-line waypoint chain from start to own loiter circle, with detours around discs."""
    wps, cur = [], np.asarray(start, float)
    for _ in range(max_detours):
        tg = goal_c + goal_R * unit(cur - goal_c)
        hits = []
        for (o, rho) in obstacles:
            hit, t, q = seg_disc_hit(cur, tg, o, rho)
            if hit:
                hits.append((t, o, rho, q))
        if not hits:
            break
        t, o, rho, q = min(hits, key=lambda h: h[0])
        d = unit(tg - cur)
        n = np.array([-d[1], d[0]])
        side = np.sign((q - o) @ n) or 1.0
        best = None
        for s in (side, -side):
            for k in (1.25, 1.45, 1.7):
                cand = o + s * n * rho * k
                if all(np.linalg.norm(cand - oo) > rr * 1.05 for (oo, rr) in obstacles):
                    best = cand; break
            if best is not None:
                break
        if best is None:
            best = o + side * n * rho * 1.25
        wps.append(best); cur = best
    return wps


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


# ----------------------------------------------------------------------------- trajectories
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


# ----------------------------------------------------------------------------- 7 static checks
def static_checks(U, p: Params, origin=(0.0, 0.0), D_dep=0.0):
    """Time-independent checks between vertically non-separated UAVs. Returns list of violations."""
    out = []
    e_r = p.gnss_h + p.tse_nav
    for a, b in itertools.combinations(range(len(U)), 2):
        A, B = U[a], U[b]
        dz_need = p.Sv + 2 * p.uz
        if abs(A.alt - B.alt) >= dz_need:
            continue
        # loiter ring vs loiter ring
        dr = ring_ring_distance(A.centre, A.R, B.centre, B.R)
        need = p.Sh + A.e_loiter + B.e_loiter
        if dr < need:
            out.append(("loiter-loiter", A.uid, B.uid, dr, need))
        # route vs other's protected loiter disc (whole loiter area, not just ring)
        for X, Y in ((A, B), (B, A)):
            path = np.vstack([X.pad[None], X.nav])
            d = np.array([polyline_point_distance(path, Y.centre) - Y.R])
            need2 = p.Sh + e_r + Y.e_loiter
            if d.min() < need2:
                out.append(("route-loiter", X.uid, Y.uid, float(d.min()), need2))
        # route vs route (segments + waypoints), time-independent
        # inside the departure zone separation is assured in time (4D + launch sequencing)
        need3 = p.Sh + 2 * e_r
        o = np.asarray(origin, float)
        PA = np.vstack([np.linspace(A.pad, A.tp, 20), A.nav]); PA = PA[np.linalg.norm(PA - o, axis=1) > D_dep]
        PB = np.vstack([np.linspace(B.pad, B.tp, 20), B.nav]); PB = PB[np.linalg.norm(PB - o, axis=1) > D_dep]
        dmin = polyline_distance(PA, PB, need3 + 10)[0] if len(PA) > 1 and len(PB) > 1 else 1e9
        if dmin < need3:
            out.append(("route-route", A.uid, B.uid, float(dmin), need3))
    return out


# ----------------------------------------------------------------------------- 8 4D check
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


# ----------------------------------------------------------------------------- planner
@dataclass
class PlanResult:
    ok: bool
    reasons: list
    wind: Wind
    params: Params
    mission: Mission
    uavs: list = field(default_factory=list)
    info: dict = field(default_factory=dict)


def _route_all(U, layers_alt, p, w, r_turn, psi0, origin=(0.0, 0.0), D_dep=0.0):
    """Route every UAV: departure gate on the departure-zone boundary (fanned per layer so that
    same-layer gates are >= Sh + 2e apart), detours around same-layer protected loiter discs,
    flyable turn geometry, tangent loiter entry with the better loiter direction."""
    e_r = p.gnss_h + p.tse_nav
    o = np.asarray(origin, float)
    obst_of = {u.uid: [(v.centre, v.R + v.e_loiter + p.Sh + e_r) for v in U
                       if v.uid != u.uid and abs(v.alt - u.alt) < p.Sv + 2 * p.uz] for u in U}
    # 1 gate bearings from the first leg direction
    theta = {}
    for u in U:
        g0 = o + D_dep * unit(u.centre - o)
        w0 = route_waypoints(g0, u.centre, u.R, obst_of[u.uid])
        first = w0[0] if w0 else u.centre
        theta[u.uid] = math.atan2(*(first - o))
    # 2 spread gates per layer (order preserving)
    th_min = (p.Sh + 2 * e_r + 20.0) / max(D_dep, 1.0)
    for alt in sorted({u.alt for u in U}):
        ids = sorted([u.uid for u in U if u.alt == alt], key=lambda k: theta[k])
        for _ in range(200):
            moved = False
            for a, b in zip(ids, ids[1:]):
                gap = theta[b] - theta[a]
                if gap < th_min:
                    d = 0.5 * (th_min - gap) + 1e-4
                    theta[a] -= d; theta[b] += d; moved = True
            if not moved:
                break
    for u in U:
        th = theta[u.uid]
        gate = o + D_dep * np.array([math.sin(th), math.cos(th)])
        wps = [gate] + route_waypoints(gate, u.centre, u.R, obst_of[u.uid])
        best = None
        for direction in (-1, 1):                         # CW first (ArduPilot default)
            res = build_path(u.tp, psi0, wps, u.centre, u.R, direction, r_turn)
            if res is None:
                continue
            nav, lap, T = res
            obst = obst_of[u.uid]
            clr = min([np.min(np.linalg.norm(nav - oo, axis=1) - rho) for (oo, rho) in obst] or [1e9])
            L = np.sum(np.linalg.norm(np.diff(nav, axis=0), axis=1))
            score = (clr >= 0, -L if clr >= 0 else clr)
            if best is None or score > best[0]:
                best = (score, direction, nav, lap, wps)
        if best is None:
            return False
        _, u.direction, u.nav, u.lap, u.waypoints = best
        u.gate = wps[0]
    return True


def plan(m: Mission, p: Params, w: Wind, top_k=40):
    if p.no_crossing:
        return plan_strict(m, p, w)
    issues, info = feasibility(m, p, w)
    if issues:
        return PlanResult(False, issues, w, p, m, info=info)
    n = len(m.targets)
    R, e = loiter_geometry(p, w)
    info.update(R=R, e_loiter=e)
    pads, tps, u_up, s_pad, L_t = pad_layout(m, p, w, n)
    info.update(pad_spacing=s_pad, L_trans=L_t, heading_deg=(math.degrees(course_of(u_up)) % 360))
    psi0 = course_of(u_up)
    r_turn = (p.Va_cruise + w.g) ** 2 / (G * math.tan(math.radians(p.phi_nav_max_deg)))
    info["r_turn"] = r_turn
    C0 = [np.asarray(t, float) for t in m.targets]
    Rl, el = [R] * n, [e] * n
    # geofence
    for k, c in enumerate(C0):
        if np.linalg.norm(c - np.asarray(m.origin)) + R + e > p.geofence_R:
            return PlanResult(False, [f"Loiter target {k+1} protected volume leaves the geofence."], w, p, m, info=info)
    # 4 assignment (wind-aware time)
    wv = w.vec()
    cost = np.zeros((n, n))
    for i in range(n):
        for k in range(n):
            d = C0[k] - tps[i]
            cost[i, k] = np.linalg.norm(d) / groundspeed(course_of(d), p.Va_cruise, wv)
    rows, cols = linear_sum_assignment(cost)
    assign = dict(zip(rows, cols))                    # pad i -> target k
    # 5 layers
    L = p.layers(); kL = len(L)
    E = loiter_conflict_edges(C0, Rl, el, p)
    C = C0
    if not colourable(n, E, kL):
        C, okc, it = nudge_centres(C0, Rl, el, p, kL)
        info["nudged"] = True
        if not okc:
            E = loiter_conflict_edges(C, Rl, el, p)
            return PlanResult(False, [f"Loiter conflict graph needs more than the {kL} available altitude "
                                      f"layer(s) even after moving loiter centres up to {p.nudge_max:.0f} m."],
                              w, p, m, info=dict(info, edges=E, centres=C, C0=C0))
        E = loiter_conflict_edges(C, Rl, el, p)
    info["edges"] = E
    cols_all = all_colourings(n, E, kL)
    info["n_colourings"] = len(cols_all)
    e_r = p.gnss_h + p.tse_nav
    half_line = (n - 1) / 2 * s_pad
    D_dep = half_line + L_t + 2.2 * r_turn
    info["D_dep"] = D_dep
    o = np.asarray(m.origin, float)

    def search(assign):
        # cheap heuristic score per colouring (target-indexed): straight-line route conflicts + climb height
        tgt_tp = {assign[i]: tps[i] for i in range(n)}
        segs, full = {}, {}
        for k in range(n):
            # nominal flyable path (departure turn + tangent entry, no detours) for this pad/target pair
            bp = build_path(tgt_tp[k], psi0, [], C[k], R, -1, r_turn)
            pts = bp[0] if bp is not None else tgt_tp[k] + np.linspace(0, 1, 200)[:, None] * (C[k] - tgt_tp[k])
            full[k] = pts
            segs[k] = pts[np.linalg.norm(pts - o, axis=1) > D_dep][::2]
        RL = np.zeros((n, n), bool)       # nominal path k enters protected loiter disc j
        for k in range(n):
            for j in range(n):
                if j != k and len(full[k]):
                    RL[k, j] = (np.linalg.norm(full[k] - C[j], axis=1).min() - R) < p.Sh + e_r + e
        RR = np.full((n, n), 1e9)
        for a in range(n):
            for b in range(a + 1, n):
                if len(segs[a]) and len(segs[b]):
                    RR[a, b] = RR[b, a] = cdist(segs[a], segs[b]).min()

        def heuristic(col):
            bad = 0.0
            for a in range(n):
                for b in range(a + 1, n):
                    if col[a] == col[b] and RR[a, b] < p.Sh + 2 * e_r + 40:
                        bad += 1
            for k in range(n):
                for j in range(n):
                    if j != k and col[j] == col[k] and RL[k, j]:
                        bad += 1
            cnt = np.bincount(col, minlength=kL)
            return bad * 1e4 + sum(L[c] for c in col) + 60 * float(np.sum(cnt ** 2))
        hs = [heuristic(c) for c in cols_all]
        order = np.argsort(hs)
        cand = [cols_all[i] for i in order[:top_k]]
        search.best_h = hs[order[0]] if len(order) else None
        best = None
        for col in cand:
            U = []
            for i in range(n):
                k = assign[i]
                U.append(UAVPlan(uid=i + 1, pad=pads[i], tp=tps[i], layer=col[k], alt=L[col[k]],
                                 target_req=C0[k], centre=C[k], R=R, e_loiter=e, direction=-1, waypoints=[]))
            if not _route_all(U, L, p, w, r_turn, psi0, m.origin, D_dep):
                continue
            viol = static_checks(U, p, m.origin, D_dep)
            tot = sum(np.sum(np.linalg.norm(np.diff(u.nav, axis=0), axis=1)) for u in U)
            score = (len(viol), tot + 20 * sum(u.alt for u in U))
            if best is None or score < best[0]:
                best = (score, U, viol)
        return best

    best = search(assign)
    tried = 1
    if best is not None and best[2]:
        # repair: pairwise swaps of the UAV->target assignment, keep the best zero-conflict plan
        base = dict(assign)
        for a, b in itertools.combinations(range(n), 2):
            alt_as = dict(base); alt_as[a], alt_as[b] = base[b], base[a]
            cand_b = search(alt_as); tried += 1
            if cand_b is not None and cand_b[0] < best[0]:
                best = cand_b; assign = alt_as
            if best[0][0] == 0:
                break
    info["assignments_tried"] = tried
    if best is None:
        return PlanResult(False, ["No flyable route geometry found (targets inside turn circles)."], w, p, m, info=info)
    _, U, viol = best
    if viol:
        return PlanResult(False, [f"Static conflict {v[0]} UAV{v[1]}-UAV{v[2]}: {v[3]:.0f} m < {v[4]:.0f} m"
                                  for v in viol], w, p, m, uavs=U, info=info)
    # 8 launch sequencing + full 4D validation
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


# ----------------------------------------------------------------------------- re-plan trigger
def needs_replan(w_old: Wind, w_new: Wind, dv=2.0, ddir=15.0):
    dvec = np.linalg.norm(w_old.vec() - w_new.vec())
    dd = abs((w_new.from_deg - w_old.from_deg + 180) % 360 - 180)
    return dvec > dv or (dd > ddir and max(w_old.speed, w_new.speed) > 2) or abs(w_new.g - w_old.g) > dv


# ----------------------------------------------------------------------------- export
# ----------------------------------------------------------------------------- Monte Carlo
def monte_carlo(res: PlanResult, runs=300, seed=1, sig_ws=0.75, sig_wd=4.0, sig_launch=None, climb_dev=None):
    """Fly the accepted plan with wind-estimate, GNSS, tracking, climb and launch-time errors.
    Ground paths are as planned (autopilot tracks them); timing, offsets and noise are perturbed."""
    rng = np.random.default_rng(seed)
    p, w, U = res.params, res.wind, res.uavs
    horizon = max(u.timeline["loiter_entry"] + 3 * u.timeline["loiter_period"] for u in U) + 60
    tg = np.arange(0, horizon, 1.0)
    out = {"min_dh_vert_overlap": [], "min_d3": [], "violations": 0, "min_dh_any": [], "h_violations": 0}
    for r in range(runs):
        ws = max(0.0, w.speed + rng.normal(0, sig_ws))
        wd = w.from_deg + rng.normal(0, sig_wd)
        wv = Wind(ws, wd).vec()
        X, Y, Z, A = [], [], [], []
        for u in U:
            tr = trajectory(u, p, w, wvec=wv, climb_rate=p.climb_rate * rng.uniform(1 - (climb_dev or p.climb_tol), 1 + (climb_dev or p.climb_tol)))
            tl = u.t_launch + rng.normal(0, sig_launch if sig_launch is not None else p.launch_tol / 3)
            x, y, z, ph, _ = sample(tr, tl, tg)
            # GNSS bias + correlated cross-track noise (2-sigma = budget)
            b = rng.normal(0, p.gnss_h / 2, 2)
            a = math.exp(-1 / 20.0); sig = p.tse_nav / 2
            nz = rng.normal(0, sig * math.sqrt(1 - a * a), len(tg))
            ar = lfilter([1.0], [1.0, -a], nz)
            dx, dy = np.gradient(x), np.gradient(y); hn = np.hypot(dx, dy) + 1e-9
            x = x + b[0] + ar * (-dy / hn); y = y + b[1] + ar * (dx / hn)
            z = z + rng.normal(0, p.gnss_v / 2) + rng.normal(0, p.tse_v / 2, len(tg))
            X.append(x); Y.append(y); Z.append(z); A.append(ph >= 0)
        mdh, md3, mda = np.inf, np.inf, np.inf
        for a_, b_ in itertools.combinations(range(len(U)), 2):
            act = A[a_] & A[b_]
            if not act.any():
                continue
            dh = np.hypot(X[a_] - X[b_], Y[a_] - Y[b_])[act]
            dz = np.abs(Z[a_] - Z[b_])[act]
            lv = (dh < p.Sh) & (dz < p.Sv)
            out["violations"] += int(lv.any())
            out["h_violations"] += int((dh < p.Sh).any())
            mda = min(mda, dh.min())
            ov = dz < p.Sv
            if ov.any():
                mdh = min(mdh, dh[ov].min())
            md3 = min(md3, np.min(np.hypot(dh, dz)))
        out["min_dh_vert_overlap"].append(mdh); out["min_d3"].append(md3); out["min_dh_any"].append(mda)
    return out


# ============================================================================ exact geometry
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


# ============================================================================ strict planner
def _wrap(a):
    return (a + math.pi) % (2 * math.pi) - math.pi


def plan_strict(m: Mission, p: Params, w: Wind):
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
    best, last_viol = None, None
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


# ============================================================================ geodesy (WGS-84, exact)
WGS_A = 6378137.0
WGS_F = 1 / 298.257223563
WGS_E2 = WGS_F * (2 - WGS_F)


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


def enu_to_ll(x, y, lat0, lon0):                     # kept name; now exact WGS-84
    return enu_to_geodetic(x, y, lat0, lon0)


# ============================================================================ mission export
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


def heading_for_course(course_rad, Va, w):
    """Aircraft heading (rad, true) that makes good `course` in wind w: air vector = ground - wind."""
    vg = groundspeed(course_rad, Va, w)
    gx, gy = vg * math.sin(course_rad), vg * math.cos(course_rad)
    return math.atan2(gx - w[0], gy - w[1]), float(vg)


def leg_report(u: UAVPlan, p: Params, w: Wind, lat0, lon0, tol=2.0):
    """Per-leg geodesic distance, true course, aircraft heading (with wind crab), groundspeed and time,
    plus the difference between the planar planning frame and the WGS-84 geodesic."""
    from pyproj import Geod
    g = Geod(ellps="WGS84")
    pts = np.vstack([u.pad[None], mission_points(u, tol)])
    ll = [enu_to_geodetic(*q, lat0, lon0) for q in pts]
    wv = w.vec(); rows = []
    for i in range(len(pts) - 1):
        az, _, dist = g.inv(ll[i][1], ll[i][0], ll[i + 1][1], ll[i + 1][0])
        d_pl = float(np.linalg.norm(pts[i + 1] - pts[i]))
        crs_pl = course_of(pts[i + 1] - pts[i])
        Va = p.Va_cruise
        hdg, vg = heading_for_course(math.radians(az), Va, wv)
        rows.append({"leg": i + 1, "kind": "transition" if i == 0 else "route",
                     "dist_geo_m": dist, "dist_plan_m": d_pl, "course_true_deg": az % 360,
                     "course_plan_deg": math.degrees(crs_pl) % 360, "heading_deg": math.degrees(hdg) % 360,
                     "crab_deg": math.degrees(_wrap(hdg - math.radians(az))), "groundspeed": vg,
                     "time_s": dist / vg if i else None})
    return rows


# ============================================================================ ArduPilot loiter radius
def ardupilot_loiter_radius(R_cmd, alt_amsl_m):
    """Radius ArduPlane actually flies for a commanded loiter radius: it scales the radius by
    EAS2TAS^2 (air density), so loiters at altitude are wider than commanded.  ISA troposphere.
    Verified against ArduPlane 4.7.3 SITL: within ~1.5 m at 884-1064 m AMSL (see sitl test)."""
    sigma = (1.0 - 2.25577e-5 * alt_amsl_m) ** 4.25588          # density ratio rho/rho0
    return R_cmd / sigma                                         # R * EAS2TAS^2
