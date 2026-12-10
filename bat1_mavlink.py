import sys
import collections
from pymavlink import mavutil

path = (
    sys.argv[1]
    if len(sys.argv) > 1
    else r"C:\Users\vshar\Documents\Mission Planner\logs"
)
log = mavutil.mavlink_connection(path)

counts = collections.Counter()
samples = collections.defaultdict(list)

while True:
    msg = log.recv_msg()
    if msg is None:
        break
    t = msg.get_type()
    if t in ("BATTERY_STATUS", "SYS_STATUS"):
        d = msg.to_dict()
        counts[(t, d.get("id"))] += 1
        if len(samples[t]) < 5:
            samples[t].append(d)

print("Message counts (type, battery id):")
for k, v in counts.items():
    print(" ", k, v)

for t, rows in samples.items():
    print(f"\nFirst {len(rows)} {t} messages:")
    for r in rows:
        print(" ", r)
