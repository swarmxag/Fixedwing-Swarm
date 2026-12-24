"""Precision and convention tests for quadplane_planner.py.  Run:  python3 test_planner.py"""
import math, numpy as np
from pyproj import Geod
from quadplane_planner import *
from quadplane_planner import _wrap, _interval_min_point

G84 = Geod(ellps="WGS84")
results = []


def check(name, ok, detail):
    results.append((name, bool(ok), detail))


# 1  wind convention: direction is where the wind blows FROM (meteorological, true north)
v = Wind(10, 270).vec()
check("Wind from 270° blows toward east", np.allclose(v, [10, 0], atol=1e-12), f"vector = ({v[0]:.6f}, {v[1]:.6f}) m/s")
v = Wind(10, 0).vec()
check("Wind from 000° blows toward south", np.allclose(v, [0, -10], atol=1e-12), f"vector = ({v[0]:.6f}, {v[1]:.6f}) m/s")

# 2  wind triangle groundspeed vs. brute-force vector solution
w = Wind(10, 270).vec(); errs = []
for crs in np.radians(np.arange(0, 360, 1.0)):
    vg = groundspeed(crs, 22.0, w)
    hdg, _ = heading_for_course(crs, 22.0, w)
    air = np.array([22 * math.sin(hdg), 22 * math.cos(hdg)])
    gnd = air + w
    errs.append(max(abs(np.linalg.norm(gnd) - vg), abs(_wrap(course_of(gnd) - crs))))
check("Groundspeed & heading solve the wind triangle exactly (360 courses)", max(errs) < 1e-9, f"max error {max(errs):.2e}")
h, vg = heading_for_course(0.0, 22.0, w)
check("Course 000° in 10 m/s west wind needs heading 332.96°, groundspeed 19.60 m/s",
      abs(math.degrees(h) % 360 - (360 - math.degrees(math.asin(10 / 22)))) < 1e-9 and abs(vg - math.sqrt(22**2 - 100)) < 1e-9,
      f"heading {math.degrees(h) % 360:.4f}°, groundspeed {vg:.4f} m/s")

# 3  transition heading equals the wind-FROM direction (headwind) for every wind direction
p = Params(); errs = []
for d in range(0, 360, 5):
    wd = Wind(8, d, 10)
    pads, tps, u_up, s, L = pad_layout(Mission([(3000, 3000)] * 4), p, wd, 4)
    errs += [abs(_wrap(course_of(tps[k] - pads[k]) - math.radians(d))) for k in range(4)]
    vg_along = wd.vec() @ unit(tps[0] - pads[0])
    errs.append(abs(vg_along + 8.0))
check("Transition course = wind-from direction, pure headwind (72 directions)", max(errs) < 1e-9, f"max error {math.degrees(max(errs)):.2e}°")

# 4  ENU -> WGS-84: geodesic distance and azimuth from origin match the planning frame
lat0, lon0 = -35.363261, 149.165230
de, dd = [], []
for brg in range(0, 360, 15):
    for r in (500, 2000, 6000, 10000):
        e, n = r * math.sin(math.radians(brg)), r * math.cos(math.radians(brg))
        la, lo = enu_to_geodetic(e, n, lat0, lon0)
        az, _, dist = G84.inv(lon0, lat0, lo, la)
        de.append(abs(dist - r)); dd.append(abs(_wrap(math.radians(az) - math.radians(brg))))
check("ENU→WGS-84: distance error from origin (≤ 10 km)", max(de) < 0.05, f"max {max(de)*100:.2f} cm")
check("ENU→WGS-84: azimuth error from origin (≤ 10 km)", math.degrees(max(dd)) < 1e-3, f"max {math.degrees(max(dd)):.5f}°")
# round trip through pyproj forward
la, lo = enu_to_geodetic(3000, 4000, lat0, lon0)
lo2, la2, _ = G84.fwd(lon0, lat0, math.degrees(math.atan2(3000, 4000)), 5000)
gap = G84.inv(lo, la, lo2, la2)[2]
check("5 km waypoint vs. independent geodesic forward solution", gap < 0.05, f"{gap*100:.2f} cm apart")

# 5  closest approach between time samples is exact
xa = np.array([0., 0.]); ya = np.array([-11., 11.]); xb = np.array([-11., 11.]); yb = np.array([0., 0.])
dmin = _interval_min_point(xa, ya, xb, yb)[0]
check("Head-on crossing between 1 s samples: true minimum found", abs(dmin) < 1e-9, f"samples say {math.hypot(11, 11):.1f} m, exact minimum {dmin:.3f} m")

# 6  exact segment geometry & crossing detection
P = np.array([[0, 0], [100, 100.]]); Q = np.array([[0, 100], [100, 0.]])
d, n, _ = polyline_distance(P, Q, 10)
check("Crossing segments detected", n == 1 and d == 0.0, f"{n} crossing, distance {d} m")
Q2 = np.array([[0, 30], [100, 130.]])
d, n, _ = polyline_distance(P, Q2, 50)
check("Parallel segments: exact distance 21.213 m", abs(d - 30 / math.sqrt(2)) < 1e-9 and n == 0, f"{d:.6f} m")

# 7  loiter direction sign in exported mission
u = UAVPlan(1, np.zeros(2), np.array([0, 100.]), 0, 60.0, np.array([0, 3000.]), np.array([0, 3000.]), 300.0, 40.0, -1, [],
            nav=np.array([[0, 100.], [0, 2700.]]), lap=np.zeros((2, 2)))
cw = export_qgc(u, lat0, lon0).strip().splitlines()[-1].split("\t")[6]
u.direction = 1
ccw = export_qgc(u, lat0, lon0).strip().splitlines()[-1].split("\t")[6]
check("LOITER_UNLIM radius sign: + clockwise, − counter-clockwise", cw == "300" and ccw == "-300", f"CW {cw}, CCW {ccw}")

# 8  exported waypoint polygon stays within tolerance of the validated path
arc = np.array([[300 * math.cos(a), 300 * math.sin(a)] for a in np.linspace(0, math.pi, 400)])
S = simplify(arc, 2.0)
dev = max(polyline_point_distance(S, q) for q in arc)
check("Turn arc → waypoints within 2 m of the planned path", dev <= 2.0, f"{len(S)} waypoints, max deviation {dev:.2f} m")

w_ = max(len(r[0]) for r in results)
for name, ok, det in results:
    print(f"{'PASS' if ok else 'FAIL'}  {name:<{w_}}  {det}")
print(f"\n{sum(r[1] for r in results)}/{len(results)} passed")
