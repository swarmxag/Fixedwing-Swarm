"""Upload qp_core missions to ArduPilot vehicles over MAVLink (pymavlink).

    python mavlink_upload.py response.json tcp:127.0.0.1:5760 tcp:127.0.0.1:5770 ...
connection strings are matched to UAVs in uid order (uid 1 -> first connection).
Each upload is read back and its item count verified.  Nothing is armed or started."""
import sys, json, time
from pymavlink import mavutil


def upload_mission(conn, items, timeout=5.0, retries=3):
    """Send one mission with the MAVLink mission protocol; return True when acknowledged and read back."""
    for _ in range(retries):
        conn.mav.mission_count_send(conn.target_system, conn.target_component, len(items), 0)
        ok = None
        while ok is None:
            msg = conn.recv_match(type=['MISSION_REQUEST_INT', 'MISSION_REQUEST', 'MISSION_ACK'], blocking=True, timeout=timeout)
            if msg is None:
                ok = False
            elif msg.get_type() == 'MISSION_ACK':
                ok = msg.type == 0
            else:
                it = items[msg.seq]
                conn.mav.mission_item_int_send(conn.target_system, conn.target_component, it['seq'], it['frame'], it['command'],
                                               0, 1, 0, 0, it['param3'], 0, int(round(it['lat'] * 1e7)), int(round(it['lon'] * 1e7)),
                                               float(it['alt']), 0)
        if ok:
            conn.mav.mission_request_list_send(conn.target_system, conn.target_component, 0)
            cnt = conn.recv_match(type='MISSION_COUNT', blocking=True, timeout=timeout)
            if cnt is not None and cnt.count == len(items):
                return True
        time.sleep(1)
    return False


if __name__ == '__main__':
    resp = json.load(open(sys.argv[1]))
    if not resp['ok']:
        sys.exit('Plan was rejected: ' + '; '.join(resp['reasons']))
    for u, cs in zip(sorted(resp['uavs'], key=lambda u: u['uid']), sys.argv[2:]):
        c = mavutil.mavlink_connection(cs, source_system=255, source_component=190); c.wait_heartbeat(timeout=15)
        ok = upload_mission(c, u['mission_items'])
        print(f"UAV{u['uid']} -> {cs} (sysid {c.target_system}): {len(u['mission_items'])} items {'OK' if ok else 'FAILED'}; launch at +{u['launch_time_s']:.0f} s")
