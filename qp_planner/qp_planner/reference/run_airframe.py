"""User airframe: 30 deg roll limit, 18 m/s airspeed, fixed 300 m loiter radius."""
import json, math, time, pickle, numpy as np
from multiprocessing import Pool
from quadplane_planner import *
TS = [(round(4600 * math.sin(math.radians(b))), round(4600 * math.cos(math.radians(b)))) for b in range(0, 109, 12)]
AF = dict(Va_cruise=18.0, Va_loiter=18.0, phi_nav_max_deg=30.0, phi_loiter_max_deg=20.0, R_nom=300.0, R_max=300.0,
          h_min=300.0, h_max=480.0, field_amsl=584.0)

def envelope():
    rows = []
    for W in range(0, 17):
        g = W + 3
        iss, info = feasibility(Mission(TS), Params(**AF), Wind(W, 250, g))
        bank = math.degrees(math.atan((18 + g) ** 2 / (G * 300)))
        rows.append(dict(W=W, gust=g, ok=not iss, reasons=iss, bank_gust=round(bank, 1), vg_up=18 - W,
                         crab=round(math.degrees(math.asin(min(1, W / 18))), 1),
                         r_turn=round((18 + g) ** 2 / (G * math.tan(math.radians(30))))))
    return rows

def job(a):
    wk, (W, D, Gu), n = a
    p = Params(**AF); w = Wind(W, D, Gu)
    t = time.time(); r = plan(Mission(TS[:n]), p, w); dt = time.time() - t
    rec = dict(ok=r.ok, reasons=r.reasons, n=n, wind=[W, D, Gu], time_s=round(dt, 1))
    if r.ok:
        cr = track_crossings(r.uavs); mc = monte_carlo(r, runs=300, seed=n)
        rec.update(R_geom=round(r.info['R'], 1), R_cmd=r.info['R_cmd'], e=r.info['e_loiter'], pad=r.info['pad_spacing'],
                   r_turn=round(r.info['r_turn']), minm=round(r.info['min_margin'], 3), crossings=int(sum(c[2] for c in cr)),
                   min_track=round(min(c[3] for c in cr), 1), last_entry=round(max(u.timeline['loiter_entry'] for u in r.uavs)),
                   launch_span=max(u.t_launch for u in r.uavs), mc_v=mc['violations'], mc_h=mc['h_violations'],
                   mc_min=round(float(min(mc['min_dh_any']))))
    return f"{wk}{n}", rec, r

if __name__ == '__main__':
    env = envelope()
    for e in env: print(e['W'], e['gust'], 'OK ' if e['ok'] else 'NO ', e['bank_gust'], e['vg_up'], e['crab'], e['r_turn'], e['reasons'][:2])
    winds = {'A': (7, 250, 10), 'C': (11, 320, 14), 'B': (12, 320, 15)}
    jobs = [(k, v, n) for k, v in winds.items() for n in range(10, 2, -1)]
    out, res = {}, {}
    with Pool(2) as pool:
        for key, rec, r in pool.imap_unordered(job, jobs):
            out[key] = rec; res[key] = r
            print(key, rec['ok'], rec['reasons'][:1], rec.get('crossings'), rec.get('min_track'), rec.get('minm'), rec.get('last_entry'), 'MC', rec.get('mc_v'), rec.get('mc_h'), rec.get('mc_min'), rec['time_s'], flush=True)
    json.dump({'envelope': env, 'plans': out, 'AF': AF}, open('airframe_result.json', 'w'), indent=1, default=float)
    pickle.dump(res, open('res_airframe.pkl', 'wb'))
