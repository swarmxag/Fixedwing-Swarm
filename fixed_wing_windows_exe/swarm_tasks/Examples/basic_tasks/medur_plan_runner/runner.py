"""Guided plan runner: plays a stored list of ordinary swarm commands one
after another on the swarm program of THIS computer.

Runs next to the swarm program (onboard computer, or the GCS laptop in
single-laptop mode) and acts only while that swarm program reports it is the
master (or runs in legacy single-computer mode). It talks to the swarm
program only through its normal command channel (swarm_client.py), so the
swarm program is unchanged and every command behaves exactly as if the GCS
had sent it.

Step (built by the GCS server, Xag-Server/flockwave/server/guided_plan.py):
    {"label": "WP1", "kind": "swarm", "payload": "goal_[[..]]_1_0_[1,2]",
     "wait": "completed" | "continue", "timeout_s": 900}
    {"label": "RTL", "kind": "server", "action": "rtl"}

States:
    idle             plan loaded, not started
    running          step sent (or about to be), waiting for its "completed"
    waiting_continue a "continue" step (loiter) is flying; operator continues
    server_step      the GCS server must do this step (takeoff/RTL), then
                     reports it done
    holding          stopped at a step; reason says why (operator: resume,
                     skip or abort)
    finished / aborted

Nothing ever moves on by itself after a problem: hold and alert.
"""

import json
import os
import threading
import time

from .swarm_client import TERMINAL

ACTIVE = ("running", "waiting_continue", "server_step")


class PlanRunner:
    def __init__(self, client, state_file, node="legacy"):
        self.client = client
        self.node = node
        self._file = state_file
        self._lock = threading.RLock()
        self._role = None  # last swarm status
        self._role_at = 0.0
        self.s = {
            "plan": None, "state": "idle", "step": 0, "reason": "",
            "seq": None, "sent_at": None, "updated": time.time(),
        }
        self._load()

    # -- persistence -------------------------------------------------------
    def _load(self):
        try:
            with open(self._file, encoding="utf-8") as f:
                saved = json.load(f)
        except (OSError, ValueError):
            return
        if not isinstance(saved, dict):
            return
        self.s.update({k: saved.get(k, v) for k, v in self.s.items()})
        self.s["seq"] = None  # events of a previous process are gone
        if self.s["state"] in ACTIVE:
            # Never continue on our own after a restart: the operator decides.
            self.s["state"], self.s["reason"] = "holding", "runner_restarted"
        self._save()

    def _save(self):
        self.s["updated"] = time.time()
        try:
            os.makedirs(os.path.dirname(os.path.abspath(self._file)), exist_ok=True)
            tmp = self._file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.s, f)
            os.replace(tmp, self._file)
        except OSError as e:
            print("[plan] could not save state:", repr(e))

    # -- helpers -----------------------------------------------------------
    def _steps(self):
        return (self.s["plan"] or {}).get("steps") or []

    def _swarm_status(self, max_age=1.0):
        now = time.time()
        if now - self._role_at > max_age:
            self._role = self.client.ping()
            self._role_at = now
        return self._role

    def _may_fly(self):
        """(ok, reason): this computer's swarm is the one that flies."""
        st = self._swarm_status()
        if st is None:
            return False, "swarm_not_answering"
        if st.get("legacy") or st.get("role") == "master":
            return True, ""
        return False, "not_master"

    def _hold(self, reason):
        step = self.s["step"]
        label = self._steps()[step]["label"] if step < len(self._steps()) else "-"
        print("[plan] HOLD at step %d (%s): %s" % (step + 1, label, reason))
        self.s.update(state="holding", reason=reason, seq=None)
        self._save()

    def _enter(self, step):
        steps = self._steps()
        self.s.update(step=step, seq=None, sent_at=None, reason="")
        if step >= len(steps):
            self.s["state"] = "finished"
            print("[plan] finished")
        elif steps[step].get("kind") == "server":
            self.s["state"] = "server_step"
            print("[plan] step %d (%s): waiting for the GCS server" % (step + 1, steps[step]["label"]))
        else:
            self.s["state"] = "running"
        self._save()

    # -- the loop ----------------------------------------------------------
    def tick(self):
        with self._lock:
            if self.s["state"] not in ("running", "waiting_continue"):
                return
            ok, why = self._may_fly()
            if not ok:
                self._hold(why)
                return
            step = self._steps()[self.s["step"]]
            if self.s["seq"] is None:
                epoch = int((self._role or {}).get("epoch", 0))
                sent, why, seq = self.client.send(step["payload"], epoch)
                if not sent:
                    self._hold("refused: %s" % why)
                    return
                print("[plan] step %d (%s) sent" % (self.s["step"] + 1, step["label"]))
                self.s.update(seq=seq, sent_at=time.time())
                self._save()
                return
            evt = self.client.event(self.s["seq"])
            status, why = evt if evt else (None, "")
            if status in TERMINAL and status != "completed":
                self._hold("%s%s" % (status, ": " + why if why else ""))
                return
            if self.s["state"] == "waiting_continue":
                return  # only the operator moves on
            if step.get("wait") == "continue":
                if status in ("started", "running", "completed"):
                    self.s["state"] = "waiting_continue"
                    print("[plan] step %d (%s): loitering, waiting for Continue" % (self.s["step"] + 1, step["label"]))
                    self._save()
                    return
            elif status == "completed":
                print("[plan] step %d (%s) completed" % (self.s["step"] + 1, step["label"]))
                self._enter(self.s["step"] + 1)
                return
            timeout = float(step.get("timeout_s") or 0)
            if timeout and time.time() - self.s["sent_at"] > timeout:
                self._hold("timeout after %.0f s" % timeout)

    def run_forever(self, period=0.2):
        while True:
            try:
                self.tick()
            except Exception as e:  # never die: hold instead
                print("[plan] tick error:", repr(e))
                with self._lock:
                    if self.s["state"] in ACTIVE:
                        self._hold("runner_error: %r" % e)
            time.sleep(period)

    # -- operator / server requests ---------------------------------------
    def status(self):
        with self._lock:
            steps = self._steps()
            st = self._swarm_status(max_age=2.0)
            return {
                "node": self.node,
                "plan_id": (self.s["plan"] or {}).get("plan_id"),
                "state": self.s["state"],
                "step": self.s["step"],
                "steps": [{"label": x.get("label"), "kind": x.get("kind"),
                           "action": x.get("action"), "wait": x.get("wait")} for x in steps],
                "reason": self.s["reason"],
                "swarm": None if st is None else {
                    "role": st.get("role"), "legacy": st.get("legacy"), "epoch": st.get("epoch"),
                },
            }

    def handle(self, req):
        op = req.get("op")
        with self._lock:
            state = self.s["state"]
            if op == "status":
                return dict(ok=True, **self.status())
            if op == "load":
                if state in ACTIVE:
                    return {"ok": False, "reason": "plan_running"}
                plan = req.get("plan")
                if not isinstance(plan, dict) or not isinstance(plan.get("steps"), list) or not plan["steps"]:
                    return {"ok": False, "reason": "invalid_plan"}
                self.s.update(plan=plan, state="idle", step=0, reason="", seq=None)
                self._save()
                print("[plan] loaded %s: %d steps" % (plan.get("plan_id"), len(plan["steps"])))
                return {"ok": True}
            if self.s["plan"] is None:
                return {"ok": False, "reason": "no_plan"}
            if op in ("start", "resume"):
                if req.get("plan_id") and req["plan_id"] != self.s["plan"].get("plan_id"):
                    return {"ok": False, "reason": "other_plan_loaded"}
                if op == "resume" and state not in ("holding", "aborted"):
                    return {"ok": False, "reason": "not_holding"}
                if op == "start" and state in ACTIVE:
                    return {"ok": False, "reason": "plan_running"}
                start = int(req.get("from", self.s["step"]))
                if not 0 <= start < len(self._steps()):
                    return {"ok": False, "reason": "bad_step"}
                self._role_at = 0  # fresh role check
                ok, why = self._may_fly()
                if not ok:
                    return {"ok": False, "reason": why}
                self._enter(start)
                return {"ok": True}
            if op == "continue":
                if state != "waiting_continue":
                    return {"ok": False, "reason": "not_waiting_for_continue"}
                self._enter(self.s["step"] + 1)
                return {"ok": True}
            if op == "skip":
                if state not in ("holding", "waiting_continue"):
                    return {"ok": False, "reason": "not_holding"}
                self._enter(self.s["step"] + 1)
                return {"ok": True}
            if op == "server_done":
                if state != "server_step" or int(req.get("step", -1)) != self.s["step"]:
                    return {"ok": False, "reason": "not_this_step"}
                self._enter(self.s["step"] + 1)
                return {"ok": True}
            if op == "server_failed":
                if state != "server_step":
                    return {"ok": False, "reason": "not_this_step"}
                self._hold("server: %s" % req.get("why", "failed"))
                return {"ok": True}
            if op == "abort":
                self.s.update(state="aborted", reason="operator_abort", seq=None)
                self._save()
                print("[plan] aborted by the operator")
                return {"ok": True}
        return {"ok": False, "reason": "unknown_op"}
