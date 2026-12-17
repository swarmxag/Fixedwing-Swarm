"""Client side of the swarm program's reliable command envelope.

Standalone copy of the sender half (the server's is
Xag-Server/flockwave/server/swarm_link.py, the receiver is
medur_swarm/communication/reliable.py). Nothing is imported from either, so
this module cannot change their behaviour: to the swarm program the plan
runner is just one more sender, exactly like the GCS server.

    -> {"v":1,"k":"cmd","sid":..,"seq":N,"epoch":E,"p":"<payload>"}
    <- {"k":"ack","sid":..,"seq":N,"ok":bool,"why":..,"st":{status}}
    <- {"k":"evt","sid":..,"seq":N,"st":"started|running|completed|...","why":..}
"""

import json
import socket
import threading
import time
import uuid

# Lifecycle states after which nothing more happens to a command
# (medur_swarm/communication/lifecycle.py TERMINAL).
TERMINAL = {
    "completed", "failed", "preempted", "cancelled", "interrupted",
    "rejected", "superseded", "discarded",
}


class SwarmClient:
    def __init__(self, host="127.0.0.1", port=12008, timeout=0.3, retries=5):
        self.address = (host, int(port))
        self._timeout, self._retries = timeout, retries
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.bind(("", 0))
        self._sid = "plan-" + uuid.uuid4().hex[:10]
        self._seq = 0
        self._send_lock = threading.Lock()
        self._waiting = {}  # seq -> [Event, ack]
        self._events = {}  # seq -> (status, why, time)
        self._events_lock = threading.Lock()
        threading.Thread(target=self._reader, daemon=True, name="plan-swarm-reader").start()

    def _reader(self):
        while True:
            try:
                data, _ = self._sock.recvfrom(65535)
                msg = json.loads(data.decode("utf-8"))
            except (OSError, ValueError):
                time.sleep(0.01)  # e.g. ICMP port-unreachable surfaced by Windows
                continue
            if not isinstance(msg, dict) or msg.get("sid") != self._sid:
                continue
            if msg.get("k") == "ack":
                slot = self._waiting.get(msg.get("seq"))
                if slot is not None:
                    slot[1] = msg
                    slot[0].set()
            elif msg.get("k") == "evt":
                status = msg.get("st")
                if status == "error":
                    continue  # a notice about a background task, not a state
                with self._events_lock:
                    self._events[msg.get("seq")] = (status, msg.get("why") or "", time.time())
                    while len(self._events) > 200:
                        self._events.pop(next(iter(self._events)))

    def _exchange(self, fields, epoch):
        with self._send_lock:
            self._seq += 1
            seq = self._seq
            msg = dict(fields, v=1, sid=self._sid, seq=seq, epoch=int(epoch))
            packet = json.dumps(msg, separators=(",", ":")).encode("utf-8")
            slot = [threading.Event(), None]
            self._waiting[seq] = slot
            try:
                for _ in range(self._retries):
                    try:
                        self._sock.sendto(packet, self.address)
                    except OSError:
                        pass
                    if slot[0].wait(self._timeout):
                        return dict(slot[1], seq=seq)
                return None
            finally:
                self._waiting.pop(seq, None)

    def ping(self):
        """The swarm program's own status dict, or None if it does not answer."""
        ack = self._exchange({"k": "ping"}, 0)  # pings are never epoch-fenced
        return None if ack is None else (ack.get("st") or {})

    def send(self, payload, epoch):
        """Deliver one command. Returns (ok, why, seq)."""
        ack = self._exchange({"k": "cmd", "p": payload}, epoch)
        if ack is None:
            return False, "no_ack", None
        return bool(ack.get("ok")), ack.get("why") or "", ack["seq"]

    def event(self, seq):
        """Latest lifecycle event (status, why) of a sent command, or None."""
        with self._events_lock:
            got = self._events.get(seq)
        return None if got is None else got[:2]
