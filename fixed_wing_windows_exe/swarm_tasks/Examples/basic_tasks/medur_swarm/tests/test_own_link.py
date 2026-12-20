"""uav/own_link.py: a UAV's port carries only that UAV.

Real dronekit and pymavlink on localhost UDP (no stubs). Two fake aircraft
send to ONE port, as in the 2026-12-18 field case: UAV 1 on the ground,
disarmed, QHOVER; UAV 3 flying GUIDED at 300 m.

Run:  C:\\Python38\\python.exe test_own_link.py
"""

import io
import os
import socket
import sys
import threading
import time
import unittest
from contextlib import redirect_stdout

HERE = os.path.dirname(os.path.abspath(__file__))
BASIC = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, BASIC)

from dronekit import APIException, connect  # noqa: E402
from pymavlink import mavutil  # noqa: E402

from medur_swarm.uav import own_link  # noqa: E402

mav = mavutil.mavlink
GUIDED, QHOVER = 15, 18  # ArduPlane custom modes


def free_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class FakeAircraft(threading.Thread):
    """Sends HEARTBEAT + GLOBAL_POSITION_INT at 10 Hz to one UDP port and
    records every command it receives."""

    def __init__(self, port, sys_id, mode, armed, alt_m, component=1):
        super().__init__(daemon=True)
        self.conn = mavutil.mavlink_connection(
            "udpout:127.0.0.1:%d" % port,
            source_system=sys_id,
            source_component=component,
        )
        self.sys_id, self.mode, self.armed, self.alt_m = sys_id, mode, armed, alt_m
        self.received = []
        self.running = True

    def run(self):
        base = mav.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED
        if self.armed:
            base |= mav.MAV_MODE_FLAG_SAFETY_ARMED
        while self.running:
            m = self.conn.mav
            m.heartbeat_send(
                mav.MAV_TYPE_FIXED_WING, mav.MAV_AUTOPILOT_ARDUPILOTMEGA,
                base, self.mode, mav.MAV_STATE_ACTIVE,
            )
            m.global_position_int_send(
                0, int(12.97e7 + self.sys_id * 1000), int(77.59e7), 0,
                int(self.alt_m * 1000), 0, 0, 0, 0,
            )
            end = time.monotonic() + 0.1
            while time.monotonic() < end:
                try:
                    msg = self.conn.recv_match(blocking=True, timeout=0.02)
                except ConnectionResetError:
                    # Windows: ICMP "port unreachable" from a send made
                    # before the swarm's socket was bound.
                    time.sleep(0.02)
                    continue
                if msg is None:
                    continue
                if msg.get_type() in ("COMMAND_INT", "MISSION_ITEM"):
                    self.received.append(msg)
                elif msg.get_type() == "PARAM_REQUEST_LIST" and msg.target_system in (
                    0,
                    self.sys_id,
                ):
                    # connect() waits for the parameter download to start
                    m.param_value_send(b"SYSID_THISMAV", self.sys_id, 2, 1, 0)

    def stop(self):
        self.running = False
        self.join(2)
        self.conn.close()


def heartbeat(sys_id, comp, mode=GUIDED):
    m = mav.MAVLink_heartbeat_message(
        mav.MAV_TYPE_FIXED_WING, mav.MAV_AUTOPILOT_ARDUPILOTMEGA, 1, mode, 4, 3
    )
    m._header = mav.MAVLink_header(0, srcSystem=sys_id, srcComponent=comp)
    return m


class Accepts(unittest.TestCase):
    def test_own_autopilot_heartbeat(self):
        self.assertTrue(own_link.accepts(3, heartbeat(3, 1)))

    def test_other_uav_dropped(self):
        self.assertFalse(own_link.accepts(3, heartbeat(1, 1)))

    def test_own_other_component_heartbeat_dropped(self):
        self.assertFalse(own_link.accepts(3, heartbeat(3, 154)))  # gimbal

    def test_own_other_component_data_kept(self):
        m = mav.MAVLink_command_ack_message(43001, 0)
        m._header = mav.MAVLink_header(0, srcSystem=3, srcComponent=154)
        self.assertTrue(own_link.accepts(3, m))

    def test_bad_data_dropped(self):
        self.assertFalse(own_link.accepts(3, mav.MAVLink_bad_data(b"\x00", "x")))

    def test_one_class_per_uav(self):
        self.assertIs(own_link.vehicle_class_for(3), own_link.vehicle_class_for("3"))
        self.assertIsNot(own_link.vehicle_class_for(3), own_link.vehicle_class_for(1))


class SharedPort(unittest.TestCase):
    """UAV 1's traffic reaches UAV 3's port, and arrives FIRST."""

    def setUp(self):
        self.port = free_port()
        self.uav1 = FakeAircraft(self.port, 1, QHOVER, armed=False, alt_m=0)
        self.uav3 = FakeAircraft(self.port, 3, GUIDED, armed=True, alt_m=300)
        self.vehicle = None
        own_link._warned.clear()

    def tearDown(self):
        if self.vehicle is not None:
            self.vehicle.close()
        for a in (self.uav1, self.uav3):
            if a.is_alive():
                a.stop()

    def _connect(self, vehicle_class, timeout=10):
        # UAV 1's heartbeats are on the port first; UAV 3 joins 1 s into connect
        # (plain dronekit: after it, as it has already locked onto UAV 1 by then).
        self.uav1.start()
        late = threading.Timer(1.0, self.uav3.start)
        if vehicle_class is not None:
            late.start()
        self.vehicle = connect(
            "udpin:127.0.0.1:%d" % self.port,
            heartbeat_timeout=timeout,
            source_system=253,
            vehicle_class=vehicle_class,
        )
        if vehicle_class is None:
            late.start()
        late.join()
        modes, armed = [], []
        self.vehicle.add_attribute_listener("mode", lambda _v, _n, v: modes.append(v.name))
        self.vehicle.add_attribute_listener("armed", lambda _v, _n, v: armed.append(v))
        time.sleep(3)
        return modes, armed

    def test_plain_dronekit_mixes_the_two(self):
        """Control: this is the field fault without own_link."""
        modes, armed = self._connect(None)
        self.assertEqual(int(self.vehicle._master.target_system), 1)
        self.assertIn("QHOVER", modes)
        self.assertIn(False, armed)

    def test_reads_only_its_own_uav(self):
        out = io.StringIO()
        with redirect_stdout(out):
            modes, armed = self._connect(own_link.vehicle_class_for(3))
        v = self.vehicle
        # listeners fire on a change only: none at all means it never flipped
        self.assertEqual(set(modes) - {"GUIDED"}, set())
        self.assertEqual(set(armed) - {True}, set())
        self.assertEqual(v.mode.name, "GUIDED")
        self.assertTrue(v.armed)
        self.assertAlmostEqual(v.location.global_relative_frame.alt, 300, delta=0.5)
        self.assertEqual(int(v._master.target_system), 3)
        self.assertEqual(int(v._handler.target_system), 3)
        warnings = [l for l in out.getvalue().splitlines() if l.startswith("[link]")]
        self.assertEqual(len(warnings), 1, warnings)  # 3.5 s < WARN_INTERVAL_S
        self.assertIn("UAV 3's port (", warnings[0])
        self.assertIn("UAV 1's messages", warnings[0])

    def test_commands_go_to_its_own_uav(self):
        with redirect_stdout(io.StringIO()):
            self._connect(own_link.vehicle_class_for(3))
            v = self.vehicle
            # as tasks/altitude.py builds it
            v.send_mavlink(v.message_factory.command_int_encode(
                v._master.target_system, v._master.target_component,
                mav.MAV_FRAME_GLOBAL_RELATIVE_ALT, 43001, 0, 0, 0, 0, 0, 0, 0, 0, 350.0,
            ))
            from dronekit import LocationGlobalRelative
            v.simple_goto(LocationGlobalRelative(12.97, 77.59, 350))
            time.sleep(1.5)
        got = self.uav1.received + self.uav3.received
        self.assertTrue(got, "the fake aircraft received no command")
        self.assertEqual({m.target_system for m in got}, {3})

    def test_times_out_when_its_uav_is_absent(self):
        self.uav3 = FakeAircraft(self.port, 3, GUIDED, armed=True, alt_m=300)
        self.uav1.start()
        started = time.monotonic()
        with redirect_stdout(io.StringIO()):
            with self.assertRaises(APIException):
                self.vehicle = connect(
                    "udpin:127.0.0.1:%d" % self.port,
                    heartbeat_timeout=3,
                    source_system=253,
                    vehicle_class=own_link.vehicle_class_for(3),
                )
        self.assertLess(time.monotonic() - started, 10)


if __name__ == "__main__":
    unittest.main(verbosity=2)
