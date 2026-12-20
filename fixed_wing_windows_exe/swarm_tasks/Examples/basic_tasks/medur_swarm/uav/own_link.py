"""One port = one aircraft.

Every UAV has its own UDP port (config.PORT_DICT), but dronekit never looks
at who sent a message: whatever aircraft's telemetry reaches that port (radio
or MAVProxy routing) sets this Vehicle's armed state, mode and position, and
the first vehicle heartbeat on the port becomes the target of every command.
Field, 2026-12-18: UAV 1 (on the ground, disarmed) reached UAV 3's port, UAV 3
read as "on the ground" while flying at 300 m, and its commands were refused.

connect(..., vehicle_class=vehicle_class_for(sys_id)) gives a Vehicle that
  - passes on only messages whose source system is its own sys_id, and only
    HEARTBEATs from that aircraft's autopilot (component 1), so a camera or
    gimbal heartbeat cannot set the mode either;
  - fixes its command target (dronekit's and pymavlink's) to its own sys_id
    before the first packet, so neither locks onto another aircraft;
  - times out at connect if its own UAV never appears, instead of
    attaching to another one.
Stray traffic is reported at most once every WARN_INTERVAL_S per sender.
dronekit itself is unchanged: connect() takes vehicle_class as a parameter.
"""

import threading
import time

from dronekit import Vehicle
from pymavlink import mavutil

from medur_swarm import config

WARN_INTERVAL_S = 10.0

_AUTOPILOT = mavutil.mavlink.MAV_COMP_ID_AUTOPILOT1
# SiK telemetry radios report RADIO_STATUS as system '3', component 'D'.
_SIK_RADIO = (ord("3"), ord("D"))

_warn_lock = threading.Lock()
# (own sys_id, foreign sys_id) -> [monotonic time of the last warning, dropped since]
_warned = {}


def _source(msg):
    try:
        return int(msg.get_srcSystem()), int(msg.get_srcComponent())
    except Exception:
        return None, None


def accepts(sys_id, msg):
    """True if msg comes from aircraft sys_id (heartbeats: its autopilot only)."""
    src, comp = _source(msg)
    if src != sys_id:
        return False
    if msg.get_type() == "HEARTBEAT" and comp != _AUTOPILOT:
        return False
    return True


def _report_stray(sys_id, msg):
    src, comp = _source(msg)
    if src is None or src == sys_id or src == 0 or (src, comp) == _SIK_RADIO:
        return  # own non-autopilot component, BAD_DATA or radio: not a routing fault
    now = time.monotonic()
    with _warn_lock:
        entry = _warned.get((sys_id, src))
        if entry is None:
            entry = _warned[(sys_id, src)] = [None, 0]
        entry[1] += 1
        if entry[0] is not None and now - entry[0] < WARN_INTERVAL_S:
            return
        dropped, entry[0], entry[1] = entry[1], now, 0
    print(
        "[link] UAV %d's port (%s) is also receiving UAV %d's messages "
        "(%d ignored) -- check the radio / MAVProxy routing that feeds this port."
        % (sys_id, config.PORT_DICT.get(sys_id, "?"), src, dropped)
    )


def _own_only(sys_id, fn):
    def listener(handler, msg):
        if accepts(sys_id, msg):
            fn(handler, msg)
        else:
            _report_stray(sys_id, msg)

    return listener


class OwnLinkVehicle(Vehicle):
    own_sys_id = None  # set by vehicle_class_for()

    def __init__(self, handler):
        super().__init__(handler)
        sys_id = int(self.own_sys_id)
        # Vehicle.__init__ has registered the one handler that feeds all its
        # state and listeners; the receive thread starts later, in initialize().
        handler.message_listeners[:] = [
            _own_only(sys_id, fn) for fn in handler.message_listeners
        ]
        # pymavlink locks its target onto the first vehicle heartbeat it sees,
        # below any listener -- unless one is already set.
        handler.master.target_system = sys_id
        handler.target_system = sys_id


_classes = {}
_classes_lock = threading.Lock()


def vehicle_class_for(sys_id):
    sys_id = int(sys_id)
    with _classes_lock:
        cls = _classes.get(sys_id)
        if cls is None:
            cls = type(
                "OwnLinkVehicle%d" % sys_id, (OwnLinkVehicle,), {"own_sys_id": sys_id}
            )
            _classes[sys_id] = cls
        return cls
