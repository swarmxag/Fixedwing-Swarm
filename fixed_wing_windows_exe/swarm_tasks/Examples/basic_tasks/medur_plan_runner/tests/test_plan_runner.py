"""Guided plan runner against the REAL swarm main loop, dispatcher and
lifecycle (medur_swarm/tests/node_main.py: only hardware and mission bodies
are faked). Ports 12308/12302 and 12318/12312, so a running swarm on
12008/12002 is not disturbed.

Fake mission bodies of node_main.py: "fg:<s>" foreground for s seconds,
"fail" raises, "bg:<i>" a background goal task that keeps running (a loiter),
anything else completes at once.

Run:  python -m unittest medur_plan_runner.tests.test_plan_runner   (from basic_tasks)
"""

import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
BASIC = os.path.abspath(os.path.join(HERE, "..", ".."))
NODE_MAIN = os.path.join(BASIC, "medur_swarm", "tests", "node_main.py")
sys.path.insert(0, BASIC)

from medur_plan_runner.runner import PlanRunner  # noqa: E402
from medur_plan_runner.swarm_client import SwarmClient  # noqa: E402


def wait_for(fn, timeout=8.0):
    end = time.time() + timeout
    while time.time() < end:
        if fn():
            return True
        time.sleep(0.05)
    return False


class Node:
    def __init__(self, state_dir, node_id=None, ports=(12308, 12302)):
        self.log = os.path.join(state_dir, "exec.log")
        open(self.log, "ab").close()
        env = dict(
            os.environ,
            SWARM_CMD_PORT=str(ports[0]), SWARM_CTL_PORT=str(ports[1]),
            SWARM_STATE_DIR=state_dir, HARNESS_LOG=self.log, HARNESS_UAVS="1,2",
            PYTHONUNBUFFERED="1",
        )
        env.pop("SWARM_NODE_ID", None)
        if node_id is not None:
            env["SWARM_NODE_ID"] = str(node_id)
        self.out = open(os.path.join(state_dir, "node_out.txt"), "ab")
        self.proc = subprocess.Popen(
            [sys.executable, "-W", "ignore", NODE_MAIN],
            env=env, stdout=self.out, stderr=subprocess.STDOUT,
            cwd=os.path.join(BASIC, "medur_swarm", "tests"),
        )
        self.client = SwarmClient(port=ports[0], timeout=0.2, retries=3)
        assert wait_for(lambda: self.client.ping() is not None, 20), "test node did not start"

    def executed(self):
        with open(self.log, "rb") as f:
            return [l for l in f.read().split(b"\n") if l]

    def stop(self):
        self.proc.kill()
        self.proc.wait()
        self.out.close()


def plan(*steps):
    out = []
    for i, s in enumerate(steps):
        if s == "RTL":
            out.append({"label": "RTL", "kind": "server", "action": "rtl"})
        else:
            payload, _, wait = s.partition("|")
            out.append({"label": "S%d" % (i + 1), "kind": "swarm", "payload": payload,
                        "wait": wait or "completed", "timeout_s": 30})
    return {"plan_id": "p1", "steps": out}


class LegacyNodeTests(unittest.TestCase):
    """Single-laptop mode: the swarm program is always the master."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.node = Node(self.dir)
        self.file = os.path.join(self.dir, "legacy_plan_runner.json")
        self.runner = PlanRunner(self.node.client, self.file)
        self._stop = False
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def _loop(self):
        while not self._stop:
            self.runner.tick()
            time.sleep(0.05)

    def tearDown(self):
        self._stop = True
        self.thread.join()
        self.node.stop()

    def state(self):
        return self.runner.status()["state"]

    def test_steps_run_one_after_another_in_order(self):
        self.assertTrue(self.runner.handle({"op": "load", "plan": plan("a", "fg:0.6", "b")})["ok"])
        self.assertTrue(self.runner.handle({"op": "start", "from": 0})["ok"])
        self.assertTrue(wait_for(lambda: self.state() == "finished"), self.runner.status())
        self.assertEqual(self.node.executed(), [b"a", b"fg:0.6", b"b"])

    def test_next_step_waits_for_completion_of_the_previous(self):
        self.runner.handle({"op": "load", "plan": plan("fg:1.5", "b")})
        self.runner.handle({"op": "start", "from": 0})
        time.sleep(0.8)
        self.assertEqual(self.node.executed(), [b"fg:1.5"])  # b not sent yet
        self.assertTrue(wait_for(lambda: self.state() == "finished"))
        self.assertEqual(self.node.executed(), [b"fg:1.5", b"b"])

    def test_loiter_waits_for_continue_then_goes_on(self):
        self.runner.handle({"op": "load", "plan": plan("bg:0|continue", "b")})
        self.runner.handle({"op": "start", "from": 0})
        self.assertTrue(wait_for(lambda: self.state() == "waiting_continue"), self.runner.status())
        time.sleep(0.5)
        self.assertEqual(self.node.executed(), [b"bg:0"])  # nothing without Continue
        self.assertFalse(self.runner.handle({"op": "skip_everything"})["ok"])
        self.assertTrue(self.runner.handle({"op": "continue"})["ok"])
        self.assertTrue(wait_for(lambda: self.state() == "finished"))
        self.assertEqual(self.node.executed(), [b"bg:0", b"b"])

    def test_failure_holds_and_operator_decides(self):
        self.runner.handle({"op": "load", "plan": plan("a", "fail", "b")})
        self.runner.handle({"op": "start", "from": 0})
        self.assertTrue(wait_for(lambda: self.state() == "holding"))
        st = self.runner.status()
        self.assertEqual(st["step"], 1)
        self.assertTrue(st["reason"].startswith("failed"), st)
        time.sleep(0.4)
        self.assertEqual(self.node.executed(), [b"a", b"fail"])  # b never sent on its own
        self.assertTrue(self.runner.handle({"op": "skip"})["ok"])
        self.assertTrue(wait_for(lambda: self.state() == "finished"))
        self.assertEqual(self.node.executed(), [b"a", b"fail", b"b"])

    def test_operator_command_preempts_the_step_and_plan_holds(self):
        self.runner.handle({"op": "load", "plan": plan("fg:3", "b")})
        self.runner.handle({"op": "start", "from": 0})
        self.assertTrue(wait_for(lambda: self.node.executed() == [b"fg:3"]))
        operator = SwarmClient(port=12308, timeout=0.2, retries=3)  # e.g. the GCS server
        self.assertTrue(operator.send("manual_goal", 0)[0])
        self.assertTrue(wait_for(lambda: self.state() == "holding"))
        self.assertTrue(self.runner.status()["reason"].startswith("preempted"))
        time.sleep(0.4)
        self.assertNotIn(b"b", self.node.executed())  # the plan does not fight the operator

    def test_server_step_waits_for_the_server(self):
        self.runner.handle({"op": "load", "plan": plan("a", "RTL")})
        self.runner.handle({"op": "start", "from": 0})
        self.assertTrue(wait_for(lambda: self.state() == "server_step"))
        self.assertFalse(self.runner.handle({"op": "server_done", "step": 0})["ok"])
        self.assertTrue(self.runner.handle({"op": "server_done", "step": 1})["ok"])
        self.assertEqual(self.state(), "finished")

    def test_restart_never_continues_by_itself(self):
        self.runner.handle({"op": "load", "plan": plan("bg:0|continue", "b")})
        self.runner.handle({"op": "start", "from": 0})
        self.assertTrue(wait_for(lambda: self.state() == "waiting_continue"))
        again = PlanRunner(self.node.client, self.file)  # same state file: a restart
        st = again.status()
        self.assertEqual((st["state"], st["step"], st["reason"]), ("holding", 0, "runner_restarted"))

    def test_cannot_load_over_a_running_plan(self):
        self.runner.handle({"op": "load", "plan": plan("bg:0|continue")})
        self.runner.handle({"op": "start", "from": 0})
        self.assertTrue(wait_for(lambda: self.state() == "waiting_continue"))
        self.assertEqual(self.runner.handle({"op": "load", "plan": plan("a")})["reason"], "plan_running")
        self.assertTrue(self.runner.handle({"op": "abort"})["ok"])
        self.assertTrue(self.runner.handle({"op": "load", "plan": plan("a")})["ok"])


class StandbyNodeTests(unittest.TestCase):
    """Onboard mode: a runner whose swarm program is standby never flies."""

    def test_standby_refuses_to_start(self):
        d = tempfile.mkdtemp()
        node = Node(d, node_id=1, ports=(12318, 12312))
        try:
            runner = PlanRunner(node.client, os.path.join(d, "n1.json"), node="node1")
            runner.handle({"op": "load", "plan": plan("a")})
            self.assertEqual(runner.handle({"op": "start", "from": 0}), {"ok": False, "reason": "not_master"})
            time.sleep(0.3)
            self.assertEqual(node.executed(), [])
        finally:
            node.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)
