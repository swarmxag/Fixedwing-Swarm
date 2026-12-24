import json, math, itertools, numpy as np
import matplotlib; matplotlib.use('Agg')
import matplotlib.pyplot as plt
from quadplane_planner import (_geodetic_to_ecef, polyline_distance, polyline_point_distance, unit)
LAT0, LON0 = -35.363261, 149.165230
import sys
FIN = sys.argv[1] if len(sys.argv) > 1 else '/home/claude/sitl_flight.json'
TAG = sys.argv[2] if len(sys.argv) > 2 else 'mp'
TITLE = sys.argv[3] if len(sys.argv) > 3 else '3-item missions'
D = json.load(open(FIN))
M = D['missions']; N = len(M); t_arm = D['t_arm']
la0, lo0 = math.radians(LAT0), math.radians(LON0)
Rm = np.array([[-math.sin(lo0), math.cos(lo0), 0],
               [-math.sin(la0) * math.cos(lo0), -math.sin(la0) * math.sin(lo0), math.cos(la0)],
               [math.cos(la0) * math.cos(lo0), math.cos(la0) * math.sin(lo0), math.sin(la0)]])
X0 = _geodetic_to_ecef(LAT0, LON0, 0.0)
def enu(lat, lon):
    return (Rm @ (_geodetic_to_ecef(lat, lon, 0.0) - X0))[:2]

T = []
for i in range(N):
    r = np.array([[x if x is not None else np.nan for x in row] for row in D['rows'][i]], float)
    e = np.array([enu(a, b) for a, b in r[:, 2:4]])
    T.append(dict(t=r[:, 0] - t_arm, x=e[:, 0], y=e[:, 1], z=r[:, 4], hdg=r[:, 8], aspd=r[:, 9], gspd=r[:, 10],
                  seq=r[:, 11], mode=r[:, 12], wdir=r[:, 13], wspd=r[:, 14], armed=r[:, 15]))
t_end = min(tr['t'][-1] for tr in T)
tg = np.arange(0, t_end, 0.2)
S = []
for tr in T:
    S.append({k: np.interp(tg, tr['t'], tr[k]) for k in ('x', 'y', 'z')} | {'seq': np.interp(tg, tr['t'], np.nan_to_num(tr['seq'])) })
res = {'duration_s': float(t_end)}

# ---------------- separation, every pair, every 0.2 s
pairs = []
for a, b in itertools.combinations(range(N), 2):
    A, B = S[a], S[b]
    air = (A['z'] > 1.0) & (B['z'] > 1.0)
    dh = np.hypot(A['x'] - B['x'], A['y'] - B['y']); dz = np.abs(A['z'] - B['z']); d3 = np.hypot(dh, dz)
    dh_a = np.where(air, dh, np.inf); k = int(np.argmin(dh_a))
    pairs.append(dict(a=a + 1, b=b + 1, min_dh=float(dh_a[k]), t_min=float(tg[k]), dz_at=float(dz[k]),
                      min_d3=float(np.min(np.where(air, d3, np.inf))),
                      loss=int(np.any(air & (dh < 100) & (dz < 30))), close=int(np.any(air & (dh < 100)))))
res['min_dh'] = min(p['min_dh'] for p in pairs); res['min_d3'] = min(p['min_d3'] for p in pairs)
res['losses'] = sum(p['loss'] for p in pairs); res['pairs_within_100m'] = sum(p['close'] for p in pairs)
res['closest'] = sorted(pairs, key=lambda p: p['min_dh'])[:4]
minh = np.full(len(tg), np.inf); min3 = np.full(len(tg), np.inf)
for a, b in itertools.combinations(range(N), 2):
    A, B = S[a], S[b]; air = (A['z'] > 1.0) & (B['z'] > 1.0)
    dh = np.hypot(A['x'] - B['x'], A['y'] - B['y']); dz = np.abs(A['z'] - B['z'])
    minh = np.minimum(minh, np.where(air, dh, np.inf)); min3 = np.minimum(min3, np.where(air, np.hypot(dh, dz), np.inf))

# ---------------- flown ground-track crossings
cross = 0; cpts = []
for a, b in itertools.combinations(range(N), 2):
    PA = np.c_[T[a]['x'], T[a]['y']][T[a]['z'] > 1]; PB = np.c_[T[b]['x'], T[b]['y']][T[b]['z'] > 1]
    d, n, q = polyline_distance(PA[::2], PB[::2], 300); cross += n; cpts += q
res['flown_crossings'] = cross

# ---------------- per-UAV behaviour
per = []
for i, (tr, m) in enumerate(zip(T, M)):
    pad, wp, c = np.array(m['pad']), np.array(m['wp']), np.array(m['c'])
    P = np.c_[tr['x'], tr['y']]
    nl = len(m['items']) - 1 if 'items' in m else 3
    vt = (tr['z'] > 1) & (tr['seq'] <= 1)                         # VTOL takeoff leg
    drift = float(np.max(np.linalg.norm(P[vt] - pad, axis=1))) if vt.any() else np.nan
    top = float(np.nanmax(tr['z'][vt])) if vt.any() else np.nan
    leg = (tr['seq'] >= 2) & (tr['seq'] < nl)
    line = np.array(m['path']) if 'path' in m else np.array([pad, wp])
    xt = np.array([polyline_point_distance(line, q) for q in P[leg][::2]]) if leg.any() else np.array([np.nan])
    i_tr = np.where(leg)[0]
    tr_start = i_tr[0] if len(i_tr) else None
    fw = np.where(leg & (np.nan_to_num(tr['aspd']) >= 18))[0]       # airspeed above Q_ASSIST_SPEED: wing-borne
    trans_dist = float(np.linalg.norm(P[fw[0]] - P[tr_start])) if len(fw) and tr_start is not None else np.nan
    trans_time = float(tr['t'][fw[0]] - tr['t'][tr_start]) if len(fw) and tr_start is not None else np.nan
    trans_hdg = float(math.degrees(math.atan2(*(P[min(tr_start + 25, len(P) - 1)] - P[tr_start]))) % 360) if tr_start is not None else np.nan
    lo = tr['seq'] == nl
    entry = float(tr['t'][np.where(lo)[0][0]]) if lo.any() else np.nan
    steady = lo & (tr['t'] > entry + 60)
    rr = np.linalg.norm(P[steady] - c, axis=1) if steady.any() else np.array([np.nan])
    ang = np.unwrap(np.arctan2(P[steady][:, 1] - c[1], P[steady][:, 0] - c[0])) if steady.any() else np.array([0, 0])
    dirn = 'CCW' if ang[-1] > ang[0] else 'CW'
    zerr = tr['z'][steady] - m['alt'] if steady.any() else np.array([np.nan])
    per.append(dict(uid=i + 1, vtol_top=top, vtol_drift=drift, trans_hdg=trans_hdg, trans_dist=trans_dist, trans_time=trans_time,
                    route_xt_max=float(np.nanmax(xt)), route_xt_mean=float(np.nanmean(xt)), t_loiter=entry,
                    R_mean=float(np.nanmean(rr)), R_min=float(np.nanmin(rr)), R_max=float(np.nanmax(rr)),
                    dir_flown=dirn, dir_planned='CW' if m['dir'] == -1 else 'CCW',
                    alt_err_max=float(np.nanmax(np.abs(zerr))), alt=m['alt'],
                    wind_est=(float(np.nanmedian(tr['wspd'][steady])), float(np.nanmedian(tr['wdir'][steady]))) if steady.any() else None))
res['per'] = per
json.dump(res, open(f'/home/claude/sitl_result_{TAG}.json', 'w'), indent=1, default=float)

# ---------------- figures
LAY = ['#257de0', '#f47230', '#00b894']
INK, INK2, CRIT = '#191919', '#666666', '#dc3c3d'
plt.rcParams.update({'font.size': 10, 'axes.spines.top': False, 'axes.spines.right': False, 'axes.grid': True,
                     'grid.color': '#e7e7e7', 'axes.edgecolor': '#c2c2c2', 'axes.titleweight': 'bold', 'axes.titlelocation': 'left',
                     'axes.titlesize': 11, 'legend.frameon': False, 'xtick.color': INK2, 'ytick.color': INK2, 'axes.labelcolor': INK2})
fig, (a1, a2) = plt.subplots(1, 2, figsize=(14, 7), gridspec_kw={'width_ratios': [1.25, 1]})
cmap = plt.get_cmap('viridis')
for i, (tr, m) in enumerate(zip(T, M)):
    col = cmap(i / (N - 1) * 0.9)
    pad, wp, c = map(np.array, (m['pad'], m['wp'], m['c']))
    for ax in (a1, a2):
        pl = np.array(m['path']) if 'path' in m else np.array([pad, wp])
        ax.plot(pl[:, 0], pl[:, 1], color=INK2, lw=0.8, ls=(0, (3, 3)))
        circ = np.array([c + 300 * np.array([math.cos(a), math.sin(a)]) for a in np.linspace(0, 2 * math.pi, 200)])
        ax.plot(circ[:, 0], circ[:, 1], color=INK2, lw=0.8, ls=(0, (3, 3)))
        ok = tr['z'] > 1
        ax.plot(tr['x'][ok], tr['y'][ok], color=col, lw=1.6)
    a1.text(c[0], c[1], f"U{i+1}\n{m['alt']:.0f} m", ha='center', va='center', fontsize=8)
    a2.text(pad[0] - 60, pad[1] + 40, f"U{i+1}", fontsize=8, color=INK2)
for ax in (a1, a2):
    ax.set_aspect('equal'); ax.set_xlabel('East (m)'); ax.set_ylabel('North (m)')
if cpts:
    q = np.array(cpts); a1.scatter(q[:, 0], q[:, 1], s=40, facecolor='none', edgecolor=CRIT, lw=1.6, zorder=5)
a1.set_title('Flown tracks (solid) vs plan (dashed)')
fig.suptitle(f'ArduPlane 4.7.3 SITL, 10 QuadPlanes, {TITLE}', x=0.01, ha='left', fontweight='bold', fontsize=12)
xs = np.concatenate([np.array(m['pad'])[None] for m in M]); cx, cy = xs.mean(0)
a2.set_xlim(cx - 1500, cx + 1500); a2.set_ylim(cy - 1200, cy + 1800); a2.set_title('Launch area')
fig.tight_layout(rect=(0, 0, 1, 0.96)); fig.savefig(f'/home/claude/site/img/fig_sitl_tracks_{TAG}.png', dpi=150); plt.close(fig)

fig, (b1, b2) = plt.subplots(2, 1, figsize=(12, 7), sharex=True)
for i, tr in enumerate(T):
    b1.plot(tr['t'], tr['z'], color=cmap(i / (N - 1) * 0.9), lw=1.4)
b1.set_ylabel('altitude above pad (m)'); b1.set_title(f'{TITLE}: VTOL climb to 35 m, transition, climb to 300 + 20 m per UAV, loiter', fontsize=10.5)
fin = np.isfinite(minh)
b2.plot(tg[fin], minh[fin], color='#257de0', lw=1.8, label='closest horizontal distance, any pair')
b2.plot(tg[fin], min3[fin], color='#f47230', lw=1.4, label='closest 3D distance, any pair')
b2.axhline(100, color=CRIT, ls='--', lw=1.2); b2.text(tg[-1], 104, 'Sh = 100 m', color=CRIT, ha='right', fontsize=8.5)
b2.set_ylim(0, 420); b2.set_ylabel('metres'); b2.set_xlabel('time since arming (s)')
b2.legend(loc='upper right', fontsize=8.5); b2.set_title('Separation measured in the flight (all 45 pairs, every 0.2 s)')
fig.tight_layout(); fig.savefig(f'/home/claude/site/img/fig_sitl_sep_{TAG}.png', dpi=150); plt.close(fig)
np.save(f'/home/claude/minh_{TAG}.npy', np.c_[tg, minh, min3])
print(json.dumps({k: v for k, v in res.items() if k != 'per'}, indent=1, default=float))
for p in per: print({k: (round(v, 1) if isinstance(v, float) else v) for k, v in p.items()})
