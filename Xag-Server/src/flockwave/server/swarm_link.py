"""Server -> swarm-computer link: reliable transport, node table, master routing.

Layers
------
* `ReliableUdp`  one per node. Stop-and-wait: every message is a sequenced JSON
  envelope that is retransmitted until the node ACKs it, so commands arrive in
  order and at most once. A reader thread also collects the node's later
  lifecycle events ("started", "superseded", "discarded"), so the GUI follows
  what the receiver actually did with a command.
* `Router`       the node table (UAV id -> NUC address), the active master, the
  fencing epoch, and every routing rule. Mission commands go to the active
  master only; origin/geofence/clear_csv go to every node; a master change is
  an operator-confirmed, eligibility-checked, epoch-fenced transition.

Receiver half: medur_swarm/communication/reliable.py (keep both in sync).

Node table file (JSON, `SWARM_NODES_FILE` or ~/Documents/swarm_env/swarm_nodes.json):

    {"mode": "onboard", "cmd_port": 12008, "ctl_port": 12002,
     "nodes": {"1": {"ip": "192.168.6.101"}, "2": {"ip": "192.168.6.102"}}}

Without that file, or with "mode": "single", the router runs in LEGACY mode:
one implicit node at 127.0.0.1, always the master -- the original
single-computer behaviour. A file without "mode" is "onboard" (older files).
The GCS edits this file through `Router.configure`, which applies it at once.
"""

import collections
import concurrent.futures
import contextvars
import ipaddress
import json
import os
import socket
import threading
import time
import uuid

ACK_TIMEOUT = float(os.environ.get("SWARM_ACK_TIMEOUT", "0.25"))
RETRIES = int(os.environ.get("SWARM_RETRIES", "4"))
MAX_PAYLOAD = 60000
LEGACY_NODE = 0
DEFAULT_CMD_PORT, DEFAULT_CTL_PORT = 12008, 12002
MODES = ("single", "onboard")


def parse_node_table(cfg):
    """Validate a node table dict. Returns (mode, ports, nodes) with
    nodes = {uav id: {"ip", "cmd", "ctl"}}; raises ValueError/KeyError/TypeError."""
    mode = cfg.get("mode", "onboard")
    if mode not in MODES:
        raise ValueError("mode must be 'single' or 'onboard', not %r" % (mode,))
    cmd_port = int(cfg.get("cmd_port", DEFAULT_CMD_PORT))
    ctl_port = int(cfg.get("ctl_port", DEFAULT_CTL_PORT))
    nodes, seen_ips = {}, set()
    for key, value in (cfg.get("nodes") or {}).items():
        uav_id, ip = int(key), str(ipaddress.ip_address(str(value["ip"]).strip()))
        if uav_id <= 0:
            raise ValueError("node id must be positive: %s" % key)
        if ip in seen_ips:
            raise ValueError("duplicate ip %s" % ip)
        seen_ips.add(ip)
        nodes[uav_id] = {"ip": ip, "cmd": int(value.get("cmd_port", cmd_port)), "ctl": int(value.get("ctl_port", ctl_port))}
    if mode == "onboard" and not nodes:
        raise ValueError("no nodes")
    return mode, (cmd_port, ctl_port), nodes

_failures = contextvars.ContextVar("swarm_link_failures", default=None)


def collect_failures():
    """Start collecting delivery failures for the current request; returns
    the (initially empty) list that routed sends append to."""
    failures = []
    _failures.set(failures)
    return failures


def record_failure(node, address, reason, payload=""):
    print("[swarm_link] NOT DELIVERED to node %s %s: %s (%s)" % (node, address, reason, str(payload)[:60]))
    failures = _failures.get()
    if failures is not None:
        failures.append({"node": node, "address": "%s:%s" % tuple(address) if address else None, "reason": reason})


# --- command lifecycle log (what the receiver reports, not what we assume) ---

COMMAND_LOG = collections.OrderedDict()  # (node, sid, seq) -> dict
_log_lock = threading.Lock()
_LOG_MAX = 200

# Called with a copy of a command-log entry every time its status changes,
# from the requesting thread or a link's reader thread. Installed by app.py
# to tell the GUI; must not raise into the reader.
on_command_status = None


def _notify(entry):
    if on_command_status is None:
        return
    try:
        on_command_status(entry)
    except Exception as e:
        print("[swarm_link] command status notification failed:", repr(e))


def _log_command(node, sid, seq, payload, status):
    entry = {
        "node": node,
        "seq": seq,
        "cmd": str(payload)[:48],
        "status": status,
        "why": "",
        "ts": time.time(),
    }
    with _log_lock:
        COMMAND_LOG[(node, sid, seq)] = entry
        while len(COMMAND_LOG) > _LOG_MAX:
            COMMAND_LOG.popitem(last=False)
        entry = dict(entry)
    _notify(entry)


def _update_command(node, sid, seq, status, why=""):
    with _log_lock:
        entry = COMMAND_LOG.get((node, sid, seq))
        if entry is None:
            return
        # "error" is a notice about a background task, not a lifecycle
        # state: report it but keep the command's real status.
        if status != "error":
            entry["status"], entry["why"], entry["ts"] = status, why, time.time()
        entry = dict(entry, status=status, why=why)
    _notify(entry)


def recent_commands(limit=30):
    with _log_lock:
        return list(COMMAND_LOG.values())[-limit:]


class ReliableUdp:
    def __init__(self, timeout=ACK_TIMEOUT, retries=RETRIES, node=LEGACY_NODE):
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.bind(("", 0))
        self._timeout = timeout
        self._retries = retries
        self.node = node
        self._sid = uuid.uuid4().hex[:12]
        self._seq = 0
        self._send_lock = threading.Lock()  # one exchange at a time => in-order delivery
        self._waiting = {}  # seq -> [threading.Event, reply]
        self.epoch = 0
        self.last_status = {}
        threading.Thread(target=self._reader, daemon=True).start()

    # -- receive side ------------------------------------------------------
    def _reader(self):
        while True:
            try:
                data, _src = self._sock.recvfrom(65535)
                msg = json.loads(data.decode("utf-8"))
            except (OSError, ValueError):
                continue  # e.g. ICMP port-unreachable surfaced by Windows
            if msg.get("sid") != self._sid:
                continue
            if msg.get("k") == "ack":
                slot = self._waiting.get(msg.get("seq"))
                if slot is not None:
                    slot[1] = msg
                    slot[0].set()
            elif msg.get("k") == "evt":
                _update_command(self.node, self._sid, msg.get("seq"), msg.get("st"), msg.get("why", ""))

    # -- send side ---------------------------------------------------------
    def _exchange(self, fields, address, epoch=None, timeout=None, retries=None):
        """Send one envelope, wait for its ACK. Returns the ACK dict or None."""
        timeout = self._timeout if timeout is None else timeout
        retries = self._retries if retries is None else retries
        with self._send_lock:
            self._seq += 1
            seq = self._seq
            msg = {"v": 1, "sid": self._sid, "seq": seq, "epoch": self.epoch if epoch is None else epoch}
            msg.update(fields)
            packet = json.dumps(msg, separators=(",", ":")).encode("utf-8")
            slot = [threading.Event(), None]
            self._waiting[seq] = slot
            try:
                for _ in range(retries):
                    self._sock.sendto(packet, address)
                    if slot[0].wait(timeout):
                        self.last_status = slot[1].get("st") or self.last_status
                        return dict(slot[1], seq=seq)
                return None
            finally:
                self._waiting.pop(seq, None)

    def sendto(self, data, address, epoch=None):
        """Deliver one command. True once ACKed; False (and a recorded
        failure) if the node never answered or refused it."""
        payload = data.decode("utf-8") if isinstance(data, (bytes, bytearray)) else str(data)
        if len(payload) > MAX_PAYLOAD:
            return self._fail(address, payload, "payload_too_large")
        ack = self._exchange({"k": "cmd", "p": payload}, address, epoch)
        if ack is None:
            return self._fail(address, payload, "no_ack")
        if not ack.get("ok"):
            _log_command(self.node, self._sid, ack["seq"], payload, "rejected")
            _update_command(self.node, self._sid, ack["seq"], "rejected", ack.get("why") or "")
            return self._fail(address, payload, ack.get("why") or "rejected")
        _log_command(self.node, self._sid, ack["seq"], payload, "received")
        return True

    def call(self, kind, address, epoch=None, timeout=None, retries=None, **fields):
        """Management exchange (ping / role). Returns the ACK dict or None;
        never records a delivery failure (callers interpret the result)."""
        return self._exchange(dict(fields, k=kind), address, epoch, timeout, retries)

    def _fail(self, address, payload, reason):
        record_failure(self.node, address, reason, payload)
        return False


# ---------------------------------------------------------------------------


class Router:
    def __init__(self, nodes_file=None, state_file=None, auto_replicate=True):
        self._auto_replicate = auto_replicate
        self._replicator = None
        folder = os.path.join(os.path.expanduser("~"), "Documents", "swarm_env")
        self._nodes_file = nodes_file or os.environ.get("SWARM_NODES_FILE") or os.path.join(folder, "swarm_nodes.json")
        self._state_file = state_file or os.path.join(folder, "swarm_master.json")
        self._lock = threading.RLock()
        self.nodes = {}  # node (swarm computer) id -> {"ip", "cmd", "ctl"}
        self.master = None
        self.epoch = 0
        self.pending_demotions = set()
        self.master_missed = 0  # consecutive failed master heartbeats
        self.master_last_seen = None
        self.replication = None  # last snapshot relay result
        self.links = {}  # never shrinks: a send racing a reconfigure still finds its link
        self.load_error = None
        self.mode = "single"  # configured mode ("single" / "onboard"), None if the file is invalid
        self.ports = (DEFAULT_CMD_PORT, DEFAULT_CTL_PORT)
        self.table = {}  # configured onboard computers, kept in single mode too (GUI editor)
        self._load()

    # -- configuration -----------------------------------------------------
    @property
    def legacy(self):
        return LEGACY_NODE in self.nodes

    def _load(self):
        try:
            with open(self._nodes_file, encoding="utf-8") as f:
                mode, ports, table = parse_node_table(json.load(f))
            error = None
        except FileNotFoundError:
            mode, ports, table, error = "single", (DEFAULT_CMD_PORT, DEFAULT_CTL_PORT), {}, None
        except (ValueError, KeyError, TypeError, AttributeError, OSError) as e:
            mode, ports, table = None, (DEFAULT_CMD_PORT, DEFAULT_CTL_PORT), {}
            error = "invalid node table %s: %r" % (self._nodes_file, e)
            print("[swarm_link]", error)
        self._apply(mode, ports, table, error)

    def _apply(self, mode, ports, table, error=None):
        """Make a validated table the active one: the same state a server
        restart with that file would reach (master from the saved state),
        except that the epoch never goes backwards."""
        with self._lock:
            if mode == "single":
                active = {LEGACY_NODE: {"ip": "127.0.0.1", "cmd": DEFAULT_CMD_PORT, "ctl": DEFAULT_CTL_PORT}}
            else:
                active = table  # {} on error: refuse to guess, nothing is routable until fixed
            for uav_id in active:
                if uav_id not in self.links:
                    self.links[uav_id] = ReliableUdp(node=uav_id)
            # Drop the master before swapping the table so no send picks a
            # master that is not in the new table.
            self.master = None
            self.master_missed = 0
            self.master_last_seen = None
            self.replication = None
            self.pending_demotions = {n for n in self.pending_demotions if n in active}
            self.mode, self.ports, self.table, self.load_error = mode, ports, table, error
            self.nodes = active
            if self.legacy:
                self.master = LEGACY_NODE
            elif self.nodes:
                self._load_state()

    def _load_state(self):
        try:
            with open(self._state_file, encoding="utf-8") as f:
                saved = json.load(f)
            # Nodes adopt the highest epoch they see and refuse older ones.
            self.epoch = max(self.epoch, int(saved.get("epoch", 0)))
            master = saved.get("master")
            self.master = master if master in self.nodes else None
        except (OSError, ValueError, TypeError):
            pass

    def configure(self, mode, nodes):
        """Operator edit from the GCS: `nodes` is a list of {"id", "ip"}.
        Validated, saved to the node table file and applied at once. Nothing
        changes if it is invalid or if switching mode would leave a swarm
        program flying the UAVs on the other side."""
        with self._lock:
            try:
                if mode not in MODES:
                    raise ValueError("mode must be 'single' or 'onboard'")
                cmd_port, ctl_port = self.ports
                out = {}
                for entry in nodes or []:
                    key = str(entry.get("id", "")).strip()
                    if key in out:
                        raise ValueError("UAV %s is listed twice" % key)
                    node = {"ip": str(entry.get("ip", "")).strip()}
                    old = self.table.get(int(key)) if key.isdigit() else None
                    if old and old["cmd"] != cmd_port:
                        node["cmd_port"] = old["cmd"]  # keep hand-set per-node ports
                    if old and old["ctl"] != ctl_port:
                        node["ctl_port"] = old["ctl"]
                    out[key] = node
                cfg = {"mode": mode, "cmd_port": cmd_port, "ctl_port": ctl_port, "nodes": out}
                parsed = parse_node_table(cfg)
            except (ValueError, KeyError, TypeError, AttributeError) as e:
                return {"ok": False, "reason": "invalid", "detail": str(e)}

            busy = self._mode_switch_blocker(mode)
            if busy:
                return {"ok": False, "reason": busy}

            os.makedirs(os.path.dirname(os.path.abspath(self._nodes_file)), exist_ok=True)
            tmp = self._nodes_file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(cfg, f, indent=2)
            os.replace(tmp, self._nodes_file)
            self._apply(*parsed)
            print("[swarm_link] node table saved (%s, %d node(s)): %s" % (mode, len(out), self._nodes_file))
            return {"ok": True, "mode": mode, "master": self.master}

    def _mode_switch_blocker(self, mode):
        """Reason not to switch to `mode` now, or None. Never two swarm
        programs commanding the UAVs: the side being left must not be live."""
        if mode == "onboard" and self.legacy:
            st = self.probe(LEGACY_NODE)
            if st is not None and st.get("legacy"):
                return "single_computer_swarm_running"
        if mode == "single" and not self.legacy and self.nodes:
            ids = sorted(self.nodes)
            with concurrent.futures.ThreadPoolExecutor(max_workers=len(ids)) as pool:
                states = list(pool.map(self.probe, ids))
            masters = [n for n, st in zip(ids, states) if st and st.get("role") == "master"]
            if masters:
                return "onboard_master_running:%s" % ",".join(map(str, masters))
        return None

    def _save_state(self):
        os.makedirs(os.path.dirname(self._state_file), exist_ok=True)
        tmp = self._state_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"master": self.master, "epoch": self.epoch}, f)
        os.replace(tmp, self._state_file)  # epoch must never go backwards across a restart

    # -- addressing --------------------------------------------------------
    def address(self, node, kind, nodes=None):
        n = (self.nodes if nodes is None else nodes)[node]
        return (n["ip"], n["cmd"] if kind == "cmd" else n["ctl"])

    # The node table can be replaced at any time from the GCS (`configure`).
    # `_apply` swaps in a NEW dict and never mutates the old one, so methods
    # that run outside the lock read `self.nodes` once and use that snapshot
    # for every lookup; a node removed meanwhile is then simply not in it.

    # -- sending -----------------------------------------------------------
    def send(self, data, kind="cmd"):
        """Deliver a command to the ACTIVE MASTER only."""
        payload = data.decode("utf-8") if isinstance(data, (bytes, bytearray)) else str(data)
        if self.load_error:
            return self._refuse(payload, self.load_error)
        master, nodes = self.master, self.nodes
        if master is None or master not in nodes:
            return self._refuse(payload, "no_master_selected")
        # The UAV ids inside a command are NOT checked against the node table:
        # nodes are swarm computers, and the master flies every connected UAV.
        return self.links[master].sendto(payload, self.address(master, kind, nodes), self.epoch)

    def _refuse(self, payload, reason):
        record_failure(self.master, None, reason, payload)
        return False

    def send_all(self, data, kind="cmd"):
        """Deliver to EVERY node (origin / geofence / clear_csv). Returns
        {node: True | reason}; failures are also recorded for the request."""
        payload = data.decode("utf-8") if isinstance(data, (bytes, bytearray)) else str(data)
        nodes = self.nodes
        if not nodes:
            self._refuse(payload, self.load_error or "no_nodes")
            return {}
        results = {}

        def one(node):
            link = self.links[node]
            ok = link.sendto(payload, self.address(node, kind, nodes), self.epoch)
            return node, ok

        # Worker threads do not inherit the request's failure list, so collect
        # in the calling thread from the return values.
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(nodes)) as pool:
            futures = [pool.submit(contextvars.copy_context().run, one, n) for n in nodes]
            for fut in futures:
                node, ok = fut.result()
                results[node] = True if ok else "not_delivered"
        return results

    # -- liveness / eligibility -------------------------------------------
    def probe(self, node, timeout=0.2, retries=2, nodes=None):
        """Ask the node for its real state. None if it does not answer (or
        is no longer in the node table)."""
        nodes = self.nodes if nodes is None else nodes
        if node not in nodes:
            return None
        ack = self.links[node].call("ping", self.address(node, "cmd", nodes), timeout=timeout, retries=retries)
        return None if ack is None else ack.get("st") or {}

    def eligibility(self, node):
        reasons = []
        status = None
        if self.legacy:
            reasons.append("legacy_mode_single_computer")
        elif node not in self.nodes:
            reasons.append("not_registered")
        else:
            status = self.probe(node)
            if status is None:
                reasons.append("unreachable")
            else:
                if status.get("legacy"):
                    reasons.append("node_not_in_decentralised_mode")
                if status.get("epoch", 0) > self.epoch:
                    reasons.append("node_epoch_ahead")
                if status.get("promoting"):
                    reasons.append("promotion_in_progress")
                if status.get("fence_ready") is False:
                    reasons.append("no_geofence")
                if node == self.master and status.get("role") == "master":
                    reasons.append("already_master")
        return {"node": node, "eligible": not reasons, "reasons": reasons, "status": status}

    def master_snapshot(self):
        """The active master's own report of its state (legacy mode too), or
        None if it cannot be read."""
        master, nodes = self.master, self.nodes
        if master is None or master not in nodes or self.load_error:
            return None
        ack = self.links[master].call(
            "snapshot", self.address(master, "cmd", nodes), timeout=0.4, retries=2
        )
        return ack.get("data") if ack and ack.get("ok") else None

    # -- master transition -------------------------------------------------
    def set_master(self, node):
        """Operator-confirmed, fenced master change. Nothing changes unless the
        candidate accepts the new epoch."""
        with self._lock:
            check = self.eligibility(node)
            if not check["eligible"]:
                return {"ok": False, "reason": "not_eligible", **check}
            new_epoch = self.epoch + 1
            old = self.master
            demoted = None
            if old is not None and old != node:
                ack = self.links[old].call("role", self.address(old, "cmd"), epoch=new_epoch, role="standby", node=old, timeout=0.3, retries=3)
                if ack is not None and not ack.get("ok"):
                    return {"ok": False, "reason": "old_master_refused_demotion:%s" % ack.get("why"), **check}
                demoted = ack is not None  # None = unreachable: assume down, fence by epoch, retry later
            ack = self.links[node].call("role", self.address(node, "cmd"), epoch=new_epoch, role="master", node=node, timeout=0.3, retries=4)
            if ack is None or not ack.get("ok"):
                return {"ok": False, "reason": "candidate_refused:%s" % (None if ack is None else ack.get("why")), "old_master_demoted": demoted, **check}
            self.master, self.epoch = node, new_epoch
            self._save_state()
            if old is not None and old != node and not demoted:
                self.pending_demotions.add(old)
            return {"ok": True, "master": node, "epoch": new_epoch, "old_master": old, "old_master_demoted": demoted, "status": ack.get("st")}

    def retry_demotions(self):
        nodes = self.nodes
        for old in list(self.pending_demotions):
            if old not in nodes:
                continue
            ack = self.links[old].call("role", self.address(old, "cmd", nodes), epoch=self.epoch, role="standby", node=old, timeout=0.2, retries=1)
            if ack is not None and ack.get("ok"):
                self.pending_demotions.discard(old)

    # -- heartbeat + state replication ------------------------------------
    MASTER_LOST_AFTER = 3  # consecutive missed heartbeats

    @property
    def master_lost(self):
        return self.master is not None and not self.legacy and self.master_missed >= self.MASTER_LOST_AFTER

    def replicate_once(self):
        """One heartbeat: ask the master for a snapshot (its answer IS the
        heartbeat), relay it to every standby, which stores it durably.
        Promotion is NOT automatic: a lost master only raises `master_lost`
        for the operator."""
        master, nodes = self.master, self.nodes
        if LEGACY_NODE in nodes or master is None or master not in nodes or self.load_error:
            return None
        ack = self.links[master].call("snapshot", self.address(master, "cmd", nodes), timeout=0.4, retries=2)
        if ack is None:
            self.master_missed += 1
            return None
        self.master_missed = 0
        self.master_last_seen = time.time()
        if not ack.get("ok") or not ack.get("data"):
            self.replication = {"ok": False, "why": ack.get("why"), "at": time.time()}
            return self.replication
        snap = ack["data"]
        standbys = [n for n in nodes if n != master]
        delivered = {}

        def push(node):
            r = self.links[node].call("replicate", self.address(node, "cmd", nodes), epoch=self.epoch,
                                      timeout=0.4, retries=2, snap=snap)
            return node, (None if r is None else (True if r.get("ok") else r.get("why")))

        if standbys:
            with concurrent.futures.ThreadPoolExecutor(max_workers=len(standbys)) as pool:
                for node, res in pool.map(push, standbys):
                    delivered[node] = res
        self.replication = {
            "ok": True, "version": snap.get("version"), "epoch": snap.get("epoch"),
            "tasks": len(snap.get("tasks", {})), "delivered": delivered, "at": time.time(),
        }
        return self.replication

    def ensure_replicator(self, interval=1.0):
        if not self._auto_replicate or self._replicator is not None:
            return

        def loop():
            while True:
                try:
                    self.replicate_once()
                except Exception as e:  # the heartbeat must never die
                    print("[swarm_link] replication error:", repr(e))
                time.sleep(interval)

        self._replicator = threading.Thread(target=loop, daemon=True)
        self._replicator.start()

    def resume_recovery(self):
        """Operator-confirmed: ask the new master to resume the goal tasks it
        has verified against live telemetry. Version-pinned so a newer
        replica can never be resumed by mistake."""
        if self.master is None:
            return {"ok": False, "reason": "no_master_selected"}
        st = self.probe(self.master) or {}
        rec = st.get("recovery")
        if not rec or rec.get("version") is None:
            return {"ok": False, "reason": "nothing_to_recover"}
        ok = self.send("recover_resume,%d" % rec["version"])
        return {"ok": bool(ok), "version": rec["version"], "resumable": rec.get("resumable")}

    # -- operator view -----------------------------------------------------
    def status(self, probe=True):
        """What the GUI shows. Every node field comes from the node itself."""
        if probe:
            self.retry_demotions()
            self.ensure_replicator()
        nodes = self.nodes
        ids = sorted(nodes)
        if probe and ids:
            with concurrent.futures.ThreadPoolExecutor(max_workers=len(ids)) as pool:
                states = list(pool.map(lambda n: self.probe(n, nodes=nodes), ids))
        else:
            states = [self.links[n].last_status or None for n in ids]
        out = [
            {"id": n, "ip": nodes[n]["ip"], "reachable": st is not None, "status": st}
            for n, st in zip(ids, states)
        ]
        return {
            "legacy": LEGACY_NODE in nodes,
            "load_error": self.load_error,
            # What the operator configured, for the GCS node table editor.
            "config": {
                "mode": self.mode,
                "file": self._nodes_file,
                "nodes": [{"id": n, "ip": v["ip"]} for n, v in sorted(self.table.items())],
            },
            "master": self.master,
            "epoch": self.epoch,
            "pending_demotions": sorted(self.pending_demotions),
            "master_health": {
                "lost": self.master_lost,
                "missed": self.master_missed,
                "last_seen": self.master_last_seen,
            },
            "replication": self.replication,
            "nodes": out,
            "commands": recent_commands(),
        }


class RoutedSocket:
    """Drop-in for the plain `master_udp` socket swarm.py used. The old second
    argument (an address) is now just a port kind -- "cmd" or "ctl" -- because
    where it goes is the router's decision, not the caller's."""

    def __init__(self, router):
        self._router = router

    def sendto(self, data, kind):
        return self._router.send(data, kind)


class _NullSocket:
    """Stands in for the old per-computer sockets whose fan-out is now handled
    by routing (the master is sent to once, through RoutedSocket)."""

    def sendto(self, data, address=None):
        return True


ROUTER = Router()
