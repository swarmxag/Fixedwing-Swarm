"""XAG Fixed-Wing Swarm launcher (built into Xag_Swarm_FixedWing_GCS.exe).

Everything site-specific is read from xag_swarm_settings.json next to this exe,
so changing an IP, port or path never needs a rebuild. Each setting is handed
to the programs as an environment variable; the server passes it on to the
swarm program and the simulator it starts.

role "gcs"        -> start server, wait until it listens, start the GUI
                     (single-laptop mode: the server starts the swarm program,
                     and the guided plan runner with the first guided plan)
role "swarm_node" -> start the swarm program and the guided plan runner
                     (onboard computer / NUC)
"""

import ctypes
import json
import os
import socket
import subprocess
import sys
import time

ROOT = os.path.dirname(
    os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__)
)
SETTINGS_FILE = os.path.join(ROOT, "xag_swarm_settings.json")

SERVER_EXE = os.path.join(ROOT, "server", "operation_server.exe")
SWARM_EXE = os.path.join(ROOT, "swarm_server", "medur_fixed_wing.exe")
PLAN_RUNNER_EXE = os.path.join(ROOT, "swarm_server", "medur_plan_runner.exe")
GUI_DIR = os.path.join(ROOT, "gui")

# settings key -> environment variable it becomes (empty value = not set,
# so the program's own built-in default applies)
ENV_MAP = {
    "swarm_node_id": "SWARM_NODE_ID",
    "swarm_cmd_port": "SWARM_CMD_PORT",
    "swarm_ctl_port": "SWARM_CTL_PORT",
    "swarm_nodes_file": "SWARM_NODES_FILE",
    "swarm_state_dir": "SWARM_STATE_DIR",
    "swarm_ack_timeout_s": "SWARM_ACK_TIMEOUT",
    "swarm_retries": "SWARM_RETRIES",
    "swarm_recover_max_age_s": "SWARM_RECOVER_MAX_AGE",
    "plan_runner_port": "PLAN_RUNNER_PORT",
    "simulator_dir": "SIM_LAUNCHER_DIR",
}


def fail(msg):
    print("\nERROR:", msg)
    ctypes.windll.user32.MessageBoxW(0, msg, "XAG Fixed-Wing Swarm", 0x10)
    sys.exit(1)


def resolve(path):
    """Relative paths in the settings file are relative to this folder."""
    path = os.path.expandvars(os.path.expanduser(str(path)))
    return path if os.path.isabs(path) else os.path.join(ROOT, path)


def load_settings():
    if not os.path.exists(SETTINGS_FILE):
        fail("Settings file not found:\n%s" % SETTINGS_FILE)
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            settings = json.load(f)
    except ValueError as e:
        fail("xag_swarm_settings.json is not valid JSON:\n%s\n\n"
             "Check for a missing comma or quote near that line." % e)
    role = settings.get("role", "gcs")
    if role not in ("gcs", "swarm_node"):
        fail('"role" must be "gcs" or "swarm_node", not %r' % role)
    if role == "swarm_node" and not str(settings.get("swarm_node_id", "")).strip():
        fail('role is "swarm_node" but "swarm_node_id" is empty.\n'
             "Set it to this computer's UAV number (e.g. 1).")
    return settings


def build_env(settings):
    env = os.environ.copy()
    for key, var in ENV_MAP.items():
        value = settings.get(key, "")
        if value is None or str(value).strip() == "":
            env.pop(var, None)
            continue
        value = str(value).strip()
        if key in ("swarm_nodes_file", "swarm_state_dir", "simulator_dir"):
            value = resolve(value)
        env[var] = value
    env.setdefault("SIM_LAUNCHER_DIR", os.path.join(ROOT, "simulator"))
    env["FIXED_WING_EXE"] = SWARM_EXE
    env["PLAN_RUNNER_EXE"] = PLAN_RUNNER_EXE  # the server starts it in single-laptop mode
    env["XAG_RELEASE_DIR"] = ROOT
    return env


def wait_for_port(port, timeout):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return True
        except OSError:
            time.sleep(0.5)
    return False


def find_gui_exe():
    if not os.path.isdir(GUI_DIR):
        return None
    for name in os.listdir(GUI_DIR):
        if name.lower().endswith(".exe") and "uninstall" not in name.lower():
            return os.path.join(GUI_DIR, name)
    return None


def start(cmd, cwd, env, new_console=True):
    print("  ->", " ".join('"%s"' % c if " " in c else c for c in cmd))
    flags = subprocess.CREATE_NEW_CONSOLE if new_console else 0
    return subprocess.Popen(cmd, cwd=cwd, env=env, creationflags=flags)


def main():
    settings = load_settings()

    if settings.get("run_as_admin") and not ctypes.windll.shell32.IsUserAnAdmin():
        params = " ".join('"%s"' % a for a in sys.argv[1:])
        ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable, params, None, 1)
        return

    env = build_env(settings)
    version = open(os.path.join(ROOT, "VERSION.txt")).read().strip() \
        if os.path.exists(os.path.join(ROOT, "VERSION.txt")) else "dev"
    print("XAG Fixed-Wing Swarm %s  (role: %s)" % (version, settings.get("role", "gcs")))
    for var in sorted(set(ENV_MAP.values()) | {"FIXED_WING_EXE", "PLAN_RUNNER_EXE"}):
        if var in env:
            print("  %-22s %s" % (var, env[var]))

    if settings.get("role") == "swarm_node":
        if not os.path.exists(SWARM_EXE):
            fail("Swarm program not found:\n%s" % SWARM_EXE)
        print("\nStarting swarm program (node %s)..." % env.get("SWARM_NODE_ID"))
        start([SWARM_EXE], os.path.dirname(SWARM_EXE), env)
        # Guided plans: the GCS server reaches the master's runner on UDP
        # PLAN_RUNNER_PORT. It only sends swarm commands while a plan runs.
        if os.path.exists(PLAN_RUNNER_EXE):
            print("Starting guided plan runner...")
            start([PLAN_RUNNER_EXE], os.path.dirname(PLAN_RUNNER_EXE), env)
        else:
            print("WARNING: guided plan runner not found (%s) -- guided plans "
                  "cannot run on this node." % PLAN_RUNNER_EXE)
        return

    if not os.path.exists(SERVER_EXE):
        fail("Server not found:\n%s" % SERVER_EXE)
    server_config = resolve(settings.get("server_config", "server/etc/conf/skybrush-outdoor.jsonc"))
    if not os.path.exists(server_config):
        fail("Server config not found:\n%s" % server_config)

    print("\nStarting server...")
    start([SERVER_EXE, "-c", server_config], os.path.dirname(SERVER_EXE), env)

    port = int(settings.get("server_port", 5000))
    wait_s = float(settings.get("server_start_timeout_s", 60))
    print("Waiting for server on port %d (up to %.0f s)..." % (port, wait_s))
    if wait_for_port(port, wait_s):
        print("Server is up.")
    else:
        print("WARNING: server did not answer on port %d; starting GUI anyway "
              "(check the server window for errors)." % port)

    gui = find_gui_exe()
    if not gui:
        fail("GUI exe not found in:\n%s" % GUI_DIR)
    print("Starting GUI...")
    start([gui], GUI_DIR, env, new_console=False)
    time.sleep(2)


if __name__ == "__main__":
    main()
