"""Ten 3-item QuadPlane missions as specified: VTOL_TAKEOFF 35 m, WAYPOINT, LOITER_UNLIM (R 300 m),
cruise/loiter altitude 300 m + 20 m per drone.  Pads and targets as in the planner; assignment and
waypoint placement chosen so that no straight track crosses another; pre-flight check with the planner."""
import json, math, itertools, numpy as np
from quadplane_planner import *
LAT0, LON0, H0 = -35.363261, 149.165230, 584.0
TS = [(round(4600 * math.sin(math.radians(b))), round(4600 * math.cos(math.radians(b)))) for b in range(0, 109, 12)]
w = Wind(7, 250, 10); p = Params()
pads, tps, u_up, s_pad, L_t = pad_layout(Mission(TS), p, w, 10)
C = [np.array(t, float) for t in TS]
o = np.zeros(2)
mean = unit(np.mean(C, axis=0)); rn = np.array([mean[1], -mean[0]])          # right normal of mean track
# with a single waypoint, ArduPilot transitions toward WP2 (not into wind), so the pad line is laid
# square to the mean track: adjacent lanes then start exactly one pad spacing apart and diverge
# fan launch: each pad sits on its own lane's bearing, R_FAN from a common centre, so every lane
# starts >= 160 m from its neighbours and only diverges from there
R_FAN = 800.0
to = sorted(range(10), key=lambda k: C[k] @ rn)
pads = [R_FAN * unit(C[k]) for k in to]
po = list(range(10))
assign = {po[j]: to[j] for j in range(10)}                                    # order-preserving -> no crossings
R = 300.0
miss = []
for i in range(10):
    c = C[assign[i]]
    # WP2 = tangent entry point; pick the tangent whose loiter direction keeps the aircraft
    # turning away from its neighbours (outer side of the fan)
    cands = []
    for tpt in tangent_points(pads[i], c, R):
        d = unit(tpt - pads[i]); rot = (tpt - c)[0] * d[1] - (tpt - c)[1] * d[0]
        cands.append((tpt, 1 if rot > 0 else -1))
    side = np.sign((c - np.mean(C, axis=0)) @ rn)                             # +1 right half of fan
    tpt, dr = [x for x in cands if x[1] == (-1 if side >= 0 else 1)][0]       # right half -> CW
    miss.append(dict(uid=i + 1, pad=pads[i], wp=tpt, c=c, dir=dr, alt=300.0 + 20.0 * i))
# pre-flight check: exact distances between straight tracks and full loiter rings
ring = lambda m: np.array([m['c'] + R * np.array([math.cos(a), math.sin(a)]) for a in np.linspace(0, 2 * math.pi, 721)])
rows = []
for A, B in itertools.combinations(miss, 2):
    TA_ = np.array([A['pad'], A['wp']]); TB_ = np.array([B['pad'], B['wp']])
    d_tt, n_tt, _ = polyline_distance(TA_, TB_, 2000)
    d_all, n_all, _ = polyline_distance(np.vstack([TA_, ring(A)]), np.vstack([TB_, ring(B)]), 2000)
    rows.append((A['uid'], B['uid'], n_all, d_all, abs(A['alt'] - B['alt'])))
print('pad spacing', [round(float(np.linalg.norm(pads[i+1]-pads[i]))) for i in range(9)], 'crossings', sum(r[2] for r in rows), 'min track/ring distance', round(min(r[3] for r in rows), 1))
for r in sorted(rows, key=lambda r: r[3])[:5]: print('  closest', r)
# Mission Planner / QGC WPL 110 files
for m in miss:
    la, lo = enu_to_geodetic(*m['pad'], LAT0, LON0); wl, wo = enu_to_geodetic(*m['wp'], LAT0, LON0); cl, co = enu_to_geodetic(*m['c'], LAT0, LON0)
    m.update(pad_ll=(la, lo), wp_ll=(wl, wo), c_ll=(cl, co))
    txt = ("QGC WPL 110\n"
           f"0\t1\t0\t16\t0\t0\t0\t0\t{la:.8f}\t{lo:.8f}\t{H0:.2f}\t1\n"
           f"1\t0\t3\t84\t0\t0\t0\t0\t{la:.8f}\t{lo:.8f}\t35.00\t1\n"
           f"2\t0\t3\t16\t0\t0\t0\t0\t{wl:.8f}\t{wo:.8f}\t{m['alt']:.2f}\t1\n"
           f"3\t0\t3\t17\t0\t0\t{R if m['dir'] == -1 else -R:.0f}\t0\t{cl:.8f}\t{co:.8f}\t{m['alt']:.2f}\t1\n")
    open(f"site/missions/mp_test_U{m['uid']:02d}.waypoints", 'w').write(txt)
    print(f"U{m['uid']:<2} pad {np.round(m['pad']).astype(int)} WP2 {np.round(m['wp']).astype(int)} loiter {np.round(m['c']).astype(int)} "
          f"{'CW ' if m['dir'] == -1 else 'CCW'} alt {m['alt']:.0f}  course to WP2 {math.degrees(course_of(m['wp'] - m['pad'])) % 360:.1f}°  dist {np.linalg.norm(m['wp'] - m['pad']):.0f} m")
json.dump([{k: (v.tolist() if isinstance(v, np.ndarray) else v) for k, v in m.items()} for m in miss], open('mp_missions.json', 'w'), indent=1)
