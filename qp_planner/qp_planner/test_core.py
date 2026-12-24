"""Tests for qp_core.py: conventions, precision, and regression against the verified plans.
Run:  python test_core.py      (numpy, scipy; pyproj optional for the geodesic cross-check)"""
import json, math, numpy as np
import qp_core as c
R = []
def check(name, ok, det): R.append((name, bool(ok), det))
LAT0, LON0 = -35.363261, 149.165230

# conventions
v = c.Wind(10, 270).vec(); check("Wind from 270° blows toward east", np.allclose(v, [10, 0]), f"{v}")
h, vg = c.heading_for_course(0.0, 22.0, c.Wind(10, 270).vec())
check("Heading for course 000° in 10 m/s west wind = 332.96°", abs(math.degrees(h) % 360 - (360 - math.degrees(math.asin(10 / 22)))) < 1e-9, f"{math.degrees(h) % 360:.4f}°")
errs = []
for d in range(0, 360, 5):
    pads, tps, u, s, L = c.pad_layout(c.Mission([(3000, 3000)] * 4), c.Params(), c.Wind(8, d, 10), 4)
    errs += [abs(c._wrap(c.course_of(tps[k] - pads[k]) - math.radians(d))) for k in range(4)]
check("Transition course = wind-from direction (72 directions)", max(errs) < 1e-9, f"max {math.degrees(max(errs)):.1e}°")
# geodesy round trip
e = []
for brg in range(0, 360, 30):
    for r in (1000, 5000, 10000):
        x, y = r * math.sin(math.radians(brg)), r * math.cos(math.radians(brg))
        la, lo = c.enu_to_geodetic(x, y, LAT0, LON0); x2, y2 = c.geodetic_to_enu(la, lo, LAT0, LON0)
        e.append(math.hypot(x2 - x, y2 - y))
check("ENU → lat/lon → ENU round trip (≤ 10 km)", max(e) < 1e-6, f"max {max(e)*1000:.4f} mm")
try:
    from pyproj import Geod
    la, lo = c.enu_to_geodetic(3000, 4000, LAT0, LON0); az, _, d = Geod(ellps="WGS84").inv(LON0, LAT0, lo, la)
    check("Geodesic distance/azimuth of a 5 km point (pyproj)", abs(d - 5000) < 0.05 and abs(az - math.degrees(math.atan2(3, 4))) < 1e-3, f"{d:.3f} m, {az:.4f}°")
except ImportError:
    pass
# exact geometry
d, n, _ = c.polyline_distance(np.array([[0, 0], [100, 100.]]), np.array([[0, 100], [100, 0.]]), 10)
check("Crossing detection", n == 1 and d == 0.0, f"{n} crossing")
check("Exact closest approach between 1 s samples", abs(c._interval_min_point(np.array([0., 0.]), np.array([-11., 11.]), np.array([-11., 11.]), np.array([0., 0.]))[0]) < 1e-9, "0 m")
# regression: example request (your airframe, 10 UAVs, 11 m/s) must match the verified plan
req = json.load(open("example_request.json")); out = c.plan_from_json(req); S = out["summary"]
check("Example plan accepted", out["ok"], str(out["reasons"]))
check("0 track crossings", S["track_crossings"] == 0, str(S["track_crossings"]))
check("Closest two tracks ≥ 150 m (planned 160 m)", S["closest_track_distance_m"] >= 150, f"{S['closest_track_distance_m']:.2f} m")
check("Worst separation index ≥ 1 (verified 1.034)", abs(S["worst_separation_index"] - 1.0336) < 1e-3, f"{S['worst_separation_index']:.4f}")
check("Transition heading = 320° (wind from 320°)", abs(S["transition_heading_deg"] - 320) < 1e-6, f"{S['transition_heading_deg']}")
it = out["uavs"][0]["mission_items"]
check("Mission = home, VTOL_TAKEOFF 35 m, waypoints, LOITER_UNLIM ±300", it[1]["command"] == 84 and it[1]["alt"] == 35 and it[-1]["command"] == 17 and abs(it[-1]["param3"]) == 300, f"{len(it)} items")
check("Each target used exactly once", sorted(u["target_index"] for u in out["uavs"]) == list(range(10)), "")
# rejection: 12 m/s gust 15 with a fixed 300 m loiter needs 20.3° > 20°
req2 = dict(req, wind={"speed": 12, "from_deg": 320, "gust": 15}); out2 = c.plan_from_json(req2)
check("12 m/s / gust 15 with fixed 300 m loiter is rejected with a reason", (not out2["ok"]) and "305 m" in out2["reasons"][0], out2["reasons"][0][:60])
# re-plan trigger
check("needs_replan: 7→12 m/s yes, 7→7.8 m/s no", c.needs_replan(c.Wind(7, 250, 10), c.Wind(12, 320, 15)) and not c.needs_replan(c.Wind(7, 250, 10), c.Wind(7.8, 258, 10.5)), "")
w = max(len(r[0]) for r in R)
for name, ok, det in R: print(f"{'PASS' if ok else 'FAIL'}  {name:<{w}}  {det}")
print(f"\n{sum(r[1] for r in R)}/{len(R)} passed")
