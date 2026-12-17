"""Entry point: `python -m medur_plan_runner` (or medur_plan_runner.py).

Environment (same names as the swarm program, so the launcher's settings
apply to both):
    SWARM_NODE_ID      this computer's node id ("" = single-laptop mode)
    SWARM_CMD_PORT     the local swarm program's command port (12008)
    PLAN_RUNNER_PORT   where the GCS server reaches this runner (12030)
    SWARM_STATE_DIR    folder for the stored plan (Documents/swarm_env)
"""

import json
import os
import socket
import threading
from collections import OrderedDict

from .runner import PlanRunner
from .swarm_client import SwarmClient


def serve(runner, port):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("", port))
    answered = OrderedDict()  # request id -> reply (a retransmit gets the same reply)
    print("[plan] runner listening on UDP %d" % port)
    while True:
        try:
            data, address = sock.recvfrom(65535)
            req = json.loads(data.decode("utf-8"))
            if not isinstance(req, dict):
                continue
        except (OSError, ValueError):
            continue
        rid = req.get("rid")
        if rid is not None and rid in answered:
            reply = answered[rid]
        else:
            try:
                reply = runner.handle(req)
            except Exception as e:
                reply = {"ok": False, "reason": "runner_error: %r" % e}
            reply["rid"] = rid
            if rid is not None:
                answered[rid] = reply
                while len(answered) > 100:
                    answered.popitem(last=False)
        try:
            sock.sendto(json.dumps(reply, separators=(",", ":")).encode("utf-8"), address)
        except OSError:
            pass


def main():
    node = os.environ.get("SWARM_NODE_ID", "").strip()
    name = "node%s" % node if node else "legacy"
    folder = os.environ.get("SWARM_STATE_DIR") or os.path.join(
        os.path.expanduser("~"), "Documents", "swarm_env"
    )
    client = SwarmClient(port=int(os.environ.get("SWARM_CMD_PORT", 12008)))
    runner = PlanRunner(client, os.path.join(folder, "%s_plan_runner.json" % name), node=name)
    threading.Thread(target=runner.run_forever, daemon=True, name="plan-runner").start()
    serve(runner, int(os.environ.get("PLAN_RUNNER_PORT", 12030)))


if __name__ == "__main__":
    main()
