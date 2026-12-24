"""No-crossing (strict) vs layered planning on a spread target set, fleet sizes 3-10, two winds."""
import time, json, pickle, math, numpy as np
from multiprocessing import Pool
from quadplane_planner import *

TS = [(round(4600 * math.sin(math.radians(b))), round(4600 * math.cos(math.radians(b)))) for b in range(0, 109, 12)]
WINDS = {"A": (7, 250, 10), "B": (12, 320, 15)}


def job(args):
    mode, wk, n = args
    w = Wind(*WINDS[wk]); p = Params(no_crossing=(mode == "S"))
    t = time.time(); r = plan(Mission(TS[:n], name=f"{mode}{wk}{n}"), p, w); dt = time.time() - t
    rec = {"ok": r.ok, "reasons": r.reasons, "n": n, "mode": mode, "wind": list(WINDS[wk]), "time_s": round(dt, 1)}
    if r.ok:
        U = r.uavs
        cr = track_crossings(U)
        mc = monte_carlo(r, runs=300, seed=n)
        ah = np.array(mc["min_dh_any"]); av = np.array(mc["min_dh_vert_overlap"]); av = av[np.isfinite(av)]
        rec.update(R=r.info["R"], e=r.info["e_loiter"], heading=r.info["heading_deg"], minm=round(r.info["min_margin"], 3),
                   pad=r.info["pad_spacing"], per_layer={str(int(a)): sum(1 for u in U if u.alt == a) for a in (60, 110, 160)},
                   launch_span=max(u.t_launch for u in U), last_entry=round(max(u.timeline["loiter_entry"] for u in U)),
                   crossings=int(sum(c[2] for c in cr)), cross_same=int(sum(c[2] for c in cr if c[4] == 0)),
                   min_track_dist=round(min(c[3] for c in cr), 1),
                   min_track_dist_same=round(min([c[3] for c in cr if c[4] == 0] or [1e9]), 1),
                   mc_runs=300, mc_v=mc["violations"], mc_h=mc["h_violations"], mc_min_any=round(float(ah.min())),
                   mc_min_vo=round(float(av.min())) if len(av) else None,
                   uavs=[{"uid": u.uid, "alt": u.alt, "R": u.R, "e": u.e_loiter, "dir": u.direction,
                          "pad": np.round(u.pad).tolist(), "c": np.round(u.centre).tolist(),
                          "nav": np.round(np.vstack([u.pad, u.nav[::4], u.nav[-1]])).astype(int).tolist(),
                          "wpts": len(mission_points(u, p.export_tol)),
                          "launch": u.t_launch, "entry": round(u.timeline["loiter_entry"]),
                          "route": round(float(np.sum(np.linalg.norm(np.diff(u.nav, axis=0), axis=1))))} for u in U])
    return f"{mode}{wk}{n}", rec, r


if __name__ == "__main__":
    jobs = [(m, wk, n) for m in ("S", "L") for wk in WINDS for n in range(10, 2, -1)]
    out, res = {}, {}
    with Pool(2) as pool:
        for key, rec, r in pool.imap_unordered(job, jobs):
            out[key] = rec; res[key] = r
            print(key, rec["ok"], rec["reasons"][:1], rec["time_s"], "s", rec.get("crossings"), rec.get("cross_same"),
                  rec.get("min_track_dist"), rec.get("minm"), "MC", rec.get("mc_v"), rec.get("mc_h"), rec.get("mc_min_any"), flush=True)
    json.dump(out, open("site/data/fleet_sizes.json", "w"), separators=(",", ":"))
    pickle.dump(res, open("res_strict.pkl", "wb"))
