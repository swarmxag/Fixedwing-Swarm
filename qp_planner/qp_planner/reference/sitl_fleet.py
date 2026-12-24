"""Fly 10 ArduPlane QuadPlane SITL instances with the 3-item missions and log every position.

Each instance: its own home (= its pad), sysid i+1, TCP 5760+10i.  Wind is set in SITL (SIM_WIND_*).
Missions are uploaded over MAVLink exactly as Mission Planner would (MISSION_COUNT / MISSION_ITEM_INT),
then all 10 are switched to AUTO and armed at the same moment (worst case)."""
import os, sys, time, json, math, threading, subprocess, csv
from pymavlink import mavutil

AP = '/home/claude/ardupilot'
BIN = f'{AP}/build/sitl/bin/arduplane'
DEF = f'{AP}/Tools/autotest/default_params/quadplane.parm'
RUN = '/home/claude/sitl_run'
H0 = 584.0
WIND_SPD, WIND_DIR, WIND_TURB = [float(x) for x in os.environ.get('WIND', '7,250,1').split(',')]
EXTRA = json.loads(os.environ.get('EXTRA', '{}'))
FLY_S = float(sys.argv[1]) if len(sys.argv) > 1 else 600.0
MFILE = sys.argv[2] if len(sys.argv) > 2 else '/home/claude/mp_missions.json'
OUT = sys.argv[3] if len(sys.argv) > 3 else '/home/claude/sitl_flight.json'
M = json.load(open(MFILE))
N = len(M)
os.makedirs(RUN, exist_ok=True)


def log(*a):
    print(f'[{time.strftime("%H:%M:%S")}]', *a, flush=True)


procs = []
for i, m in enumerate(M):
    d = f'{RUN}/I{i}'; os.makedirs(d, exist_ok=True)
    for f in ('eeprom.bin',):
        if os.path.exists(f'{d}/{f}'): os.remove(f'{d}/{f}')
    la, lo = m['pad_ll']
    cmd = [BIN, '--model', 'quadplane', '--speedup', '1', '-I', str(i), '--home', f'{la},{lo},{H0},{math.degrees(math.atan2(m["wp"][0]-m["pad"][0], m["wp"][1]-m["pad"][1])) % 360:.1f}',
           '--defaults', DEF, '--sysid', str(i + 1)]
    procs.append(subprocess.Popen(cmd, cwd=d, stdout=open(f'{d}/out.txt', 'w'), stderr=subprocess.STDOUT))
log('started', N, 'SITL instances')
time.sleep(3)

conns = []
for i in range(N):
    for _ in range(60):
        try:
            c = mavutil.mavlink_connection(f'tcp:127.0.0.1:{5760 + 10 * i}', source_system=255, source_component=190)
            c.wait_heartbeat(timeout=10); break
        except Exception as e:
            time.sleep(1)
    conns.append(c); log('connected', i + 1, 'sysid', c.target_system)


def set_param(c, name, val):
    for _ in range(5):
        c.mav.param_set_send(c.target_system, c.target_component, name.encode(), float(val), mavutil.mavlink.MAV_PARAM_TYPE_REAL32)
        msg = c.recv_match(type='PARAM_VALUE', blocking=True, timeout=3)
        while msg is not None and msg.param_id != name:
            msg = c.recv_match(type='PARAM_VALUE', blocking=True, timeout=3)
        if msg is not None and abs(msg.param_value - val) < 1e-3:
            return True
    return False


def upload(c, m):
    F = mavutil.mavlink.MAV_FRAME_GLOBAL_RELATIVE_ALT_INT
    if 'items' in m:
        items = [(k, mavutil.mavlink.MAV_FRAME_GLOBAL_INT if k == 0 else F, cmd, 0, 0, p3, 0, la, lo, h)
                 for k, (cmd, p3, la, lo, h) in enumerate(m['items'])]
    else:
        R = 300.0 if m['dir'] == -1 else -300.0
        la, lo = m['pad_ll']; wl, wo = m['wp_ll']; cl, co = m['c_ll']
        items = [(0, mavutil.mavlink.MAV_FRAME_GLOBAL_INT, 16, 0, 0, 0, 0, la, lo, H0),
                 (1, F, mavutil.mavlink.MAV_CMD_NAV_VTOL_TAKEOFF, 0, 0, 0, 0, la, lo, 35.0),
                 (2, F, mavutil.mavlink.MAV_CMD_NAV_WAYPOINT, 0, 0, 0, 0, wl, wo, m['alt']),
                 (3, F, mavutil.mavlink.MAV_CMD_NAV_LOITER_UNLIM, 0, 0, R, 0, cl, co, m['alt'])]
    m['_n'] = len(items)
    c.mav.mission_count_send(c.target_system, c.target_component, len(items), 0)
    while True:
        msg = c.recv_match(type=['MISSION_REQUEST_INT', 'MISSION_REQUEST', 'MISSION_ACK'], blocking=True, timeout=5)
        if msg is None:
            return False
        if msg.get_type() == 'MISSION_ACK':
            return msg.type == 0
        s, fr, cmd, p1, p2, p3, p4, x, y, z = items[msg.seq]
        c.mav.mission_item_int_send(c.target_system, c.target_component, s, fr, cmd, 0, 1, p1, p2, p3, p4,
                                    int(round(x * 1e7)), int(round(y * 1e7)), z, 0)


def readback(c):
    c.mav.mission_request_list_send(c.target_system, c.target_component, 0)
    msg = c.recv_match(type='MISSION_COUNT', blocking=True, timeout=5)
    return None if msg is None else msg.count


for i, c in enumerate(conns):
    ok = all(set_param(c, n, v) for n, v in [('SIM_WIND_SPD', WIND_SPD), ('SIM_WIND_DIR', WIND_DIR), ('SIM_WIND_TURB', WIND_TURB)] + list(EXTRA.items()))
    up = False
    for attempt in range(5):
        up = upload(c, M[i]) and readback(c) == M[i]['_n']
        if up:
            break
        time.sleep(2)
    if not up:
        log(f'U{i+1}: mission upload failed after retries - aborting'); [p.terminate() for p in procs]; sys.exit(1)
    log(f'U{i+1}: wind params {"ok" if ok else "FAILED"}, mission upload {"ok" if up else "FAILED"}')
    for mid, hz in ((33, 5), (74, 2), (62, 2), (168, 1), (42, 1)):   # GLOBAL_POSITION_INT, VFR_HUD, NAV_CONTROLLER_OUTPUT, WIND, MISSION_CURRENT
        c.mav.command_long_send(c.target_system, c.target_component, mavutil.mavlink.MAV_CMD_SET_MESSAGE_INTERVAL, 0, mid, 1e6 / hz, 0, 0, 0, 0, 0)

# ---------------- logging threads
rows = [[] for _ in range(N)]; texts = [[] for _ in range(N)]; stop = threading.Event(); state = [{} for _ in range(N)]


def reader(i):
    c = conns[i]
    while not stop.is_set():
        msg = c.recv_match(blocking=True, timeout=1)
        if msg is None:
            continue
        t = msg.get_type(); s = state[i]
        if t == 'GLOBAL_POSITION_INT':
            rows[i].append([time.time(), msg.time_boot_ms / 1e3, msg.lat / 1e7, msg.lon / 1e7, msg.relative_alt / 1e3,
                            msg.vx / 100, msg.vy / 100, msg.vz / 100, msg.hdg / 100, s.get('aspd'), s.get('gspd'),
                            s.get('seq'), s.get('mode'), s.get('wdir'), s.get('wspd'), s.get('armed')])
        elif t == 'VFR_HUD':
            s['aspd'], s['gspd'] = msg.airspeed, msg.groundspeed
        elif t == 'MISSION_CURRENT':
            s['seq'] = msg.seq
        elif t == 'WIND':
            s['wdir'], s['wspd'] = msg.direction, msg.speed
        elif t == 'HEARTBEAT' and msg.get_srcComponent() == 1:
            s['mode'] = msg.custom_mode; s['armed'] = int(bool(msg.base_mode & 128))
        elif t == 'STATUSTEXT':
            texts[i].append((time.time(), msg.text))


th = [threading.Thread(target=reader, args=(i,), daemon=True) for i in range(N)]
for t in th: t.start()

# ---------------- wait until every vehicle can arm (EKF/GPS ready), then AUTO + arm all together
log('waiting for EKF/GPS on all vehicles')
t0 = time.time()
while time.time() - t0 < 240:
    ready = sum(1 for tx in texts if any('EKF3 IMU0 is using GPS' in m or 'using GPS' in m for _, m in tx))
    if ready == N:
        break
    time.sleep(2)
log('vehicles reporting GPS use:', ready, '/', N)
time.sleep(10)
AUTO = 10
for c in conns:
    c.mav.set_mode_send(c.target_system, mavutil.mavlink.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED, AUTO)
time.sleep(1)
for attempt in range(30):
    for i, c in enumerate(conns):
        if not state[i].get('armed'):
            c.mav.command_long_send(c.target_system, c.target_component, mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 0, 1, 0, 0, 0, 0, 0, 0)
    time.sleep(1)
    if all(s.get('armed') for s in state):
        break
t_arm = time.time()
if not all(s.get('armed') for s in state) or any(s.get('mode') != AUTO for s in state):
    log('not all vehicles armed in AUTO - aborting', [s.get('mode') for s in state], [s.get('armed') for s in state])
    stop.set(); [p.terminate() for p in procs]; sys.exit(1)
log('armed:', sum(1 for s in state if s.get('armed')), '/', N, ' modes:', [s.get('mode') for s in state])
while time.time() - t_arm < FLY_S:
    time.sleep(30)
    log(f'+{time.time() - t_arm:.0f}s', 'seq', [s.get('seq') for s in state], 'alt',
        [round(r[-1][4]) if r else None for r in rows], 'sim-time rate',
        [round((r[-1][1] - r[-60][1]) / (r[-1][0] - r[-60][0]), 2) if len(r) > 60 else None for r in rows][:3])
stop.set()
for p in procs: p.terminate()
json.dump({'t_arm': t_arm, 'rows': rows, 'texts': texts, 'missions': M,
           'wind': [WIND_SPD, WIND_DIR, WIND_TURB]}, open(OUT, 'w'))
log('saved', [len(r) for r in rows])
