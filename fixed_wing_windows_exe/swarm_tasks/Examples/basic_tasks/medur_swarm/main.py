"""Entry point: startup sequence (sockets/threads, vehicle connection,
simulation bring-up) followed by the main command-dispatch loop.

The dispatch loop is a flat, non-exclusive sequence of `if` checks against
whatever command last arrived on sock2 -- exactly as in the original
single-file script, preserved so that:
  * more than one handler can fire for the same message (e.g. 'remove'
    falls through into whatever flag-driven block follows it),
  * a handler that ends with an unconditional "abort this iteration" (the
    original's inline `continue`) returns True, and main.py's loop
    `continue`s immediately -- see tasks/goal.py and tasks/split.py's
    docstrings for exactly which paths do this,
  * everything else falls through in order, matching the original.
"""

import time
import traceback

from swarm_tasks.simulation import simulation as sim
from swarm_tasks.simulation import visualizer as viz

import swarm_tasks

from medur_swarm import config, console_log, state
from medur_swarm.boundary import FenceViolation, NoAirborneUAV
from medur_swarm.utils import read_origin
from medur_swarm.communication import lifecycle, replica, sockets
from medur_swarm.communication.dispatch import MissionPreempted
from medur_swarm.uav import connection as uav_connection
from medur_swarm.uav import distance_log, trace
from medur_swarm.uav import management as uav_management
from medur_swarm.uav import airborne, topology
from medur_swarm.uav.telemetry import (
    sync_bot_headings,
    sync_idle_bots_with_telemetry,
    sync_swarm_with_telemetry,
)
from medur_swarm.tasks import (
    admin,
    altitude,
    formation,
    goal,
    home,
    navigate,
    open_group,
    runner,
    search,
    specific_bot_goal,
    split,
)

swarm_tasks.utils.robot.DEFAULT_NEIGHBOURHOOD_VAL = 7
swarm_tasks.utils.robot.DEFAULT_SIZE = 0.4
swarm_tasks.utils.robot.MAX_SPEED = 1.5


def _load_origin():
    try:
        state.origin = read_origin(config.RECTANGLES_PATH)
        print("Origin loaded from rectangles.yaml:", state.origin)
    except Exception as e:
        state.origin = None
        print(
            f"No rectangles.yaml yet at {config.RECTANGLES_PATH} ({e}) -- origin will be set once a fence is drawn"
        )


def _bring_up_master():
    """Connect every vehicle, wait until each one reports a GPS position, then
    take the first GPS fix.

    It used to wait until EVERY connected UAV was armed and above 10 m. With
    only some UAVs taken off, the command loop then never started: every
    command (height, goal, ...) was received and queued but never run. A UAV
    still on the ground is not flown by commands that do not select it."""
    if not state.master_flag:
        return
    uav_connection.vehicle_connection()
    uav_management.register_active_uavs()
    while True:
        have_position = []
        for vehicle in state.vehicles:
            location = vehicle.location.global_relative_frame
            have_position.append(location.lat is not None and location.lon is not None)
        if all(have_position):
            try:
                uav_connection.fetch_location()
                break
            except ValueError as e:
                # A UAV is outside the range of the current origin (e.g. a fence
                # file left from another site). Don't stop the program: a new
                # geofence is applied the moment it arrives, then this retries.
                print(
                    "[startup] UAV positions cannot be used with origin",
                    state.origin,
                    "--",
                    e,
                    "-- give the geofence (Set Origin)",
                )
                time.sleep(2)
                continue
        time.sleep(0.1)


def _bring_up_simulation():
    while True:
        if state.uav_home_pos != []:
            print("num_bots", state.num_bots, state.uav_home_pos)
            state.s = sim.Simulation(
                state.uav_home_pos,
                num_bots=len(state.pos_array),
                env_name=state.file_name,
            )
            sync_bot_headings()  # bots start along their UAV's heading
            runner.start_goal_task_thread()
            distance_log.start()
            trace.start()  # periodic [trace] block + [proximity] warnings
            break
        else:
            time.sleep(0.05)  # idle standby: don't spin a CPU core


# How much of a received command's raw payload the `[msg]` line shows. The
# parameters worth tracing a command back by (goal lat/lon, selected UAV ids,
# radius) are at the front of it; a search/split payload then runs on for
# kilobytes of JSON waypoints.
COMMAND_LOG_MAX_CHARS = 300


def _log_command(data):
    """One line per command with its parameters, truncated.

    Was `print("!!msg", data)` with the whole raw payload: a search or split
    command carries kilobytes of JSON waypoints, which pushed every other line
    of the dispatch out of the console scrollback (and, with the console log
    on, filled the file). The command's name and what became of it are
    reported separately by lifecycle.log's `[cmd]` lines; this is the
    parameters -- goal lat/lon, selected UAV ids, radius -- which is what
    tracing a command back needs.
    """
    text = repr(data)
    if len(text) > COMMAND_LOG_MAX_CHARS:
        text = "%s... (%d bytes)" % (text[:COMMAND_LOG_MAX_CHARS], len(data))
    print("[msg]", text)


def _dispatch_one(data):
    """Runs every dispatch-loop handler for one already-fetched command,
    in the original's exact order. Returns True if the caller must
    `continue` the outer while(1) immediately (an original inline
    `continue`), matching goal.py/split.py's own contract."""
    if topology.is_topology_command(data):
        # A UAV joining or leaving is not a new mission: change only that
        # UAV's membership (uav/topology.py), not every bot's mission state.
        _log_command(data)
        uav_management.run_remove_command(data)
        uav_management.run_add_command(data)
        return True
    runner._reset_mission_state()
    _log_command(data)
    if data == b"stop":
        runner.clear_all_active_tasks()
        return True
    sync_swarm_with_telemetry()
    # Which UAVs this command may fly: a UAV on the ground or still climbing
    # is left out (uav/airborne.py).
    airborne.note_command_start()

    if replica.run_resume_command(data):  # operator-confirmed recovery only
        return True

    admin.apply_origin_update(data)
    admin.reload_geofence(data)
    admin.store_uav_pos(data)
    admin.lock_home_position(data)
    admin.refresh_origin_and_rebuild_sim(data)
    admin.run_takeoff_command(data)

    uav_management.run_remove_command(data)
    uav_management.run_add_command(data)

    specific_bot_goal.run_specific_bot_goal_command(data)
    open_group.run_group_split_command(data)

    if goal.run_autogoal_command(data):
        return True

    if goal.run_autogoal_radius_command(data):
        return True

    if goal.run_goal_command(data):
        return True

    formation.run_guided_circle_command(data)
    # Same as before: nothing after 'same' runs for that command (the old
    # handler always ended in an exception that stopped the chain here).
    if formation.run_same_altitude_command(data):
        return True

    if data.startswith(b"different"):
        altitude.apply_different_heights(data.decode("utf-8"))
        return True

    formation.run_loiter_point_command(data)
    navigate.run_grid_path_planning_command(data)
    navigate.run_navigate_command(data)
    search.run_search_command(data)
    split.run_split_or_specific_split_command(data)
    home.run_home_command(data)
    home.run_home_return_final_leg(data)
    return False


def run():
    # First: from here on every print() is also written to the console log,
    # including this startup sequence's own output (see console_log.py).
    console_log.start()
    viz.set_visible(config.SHOW_PLOT)
    _load_origin()
    sockets.start_listener_threads()
    _bring_up_master()
    _bring_up_simulation()

    # _next_data/_next_address carry a preempting command straight into the
    # next iteration (see the MissionPreempted except-clause below) so it's
    # dispatched immediately, with no idle wait for a fresh mailbox seq.
    _next_data, _next_address, _next_seq = None, None, None
    state.last_seq = 0
    # From here on origin/geofence go through the normal command queue again
    # (sockets._apply_now_if_starting stops applying them directly).
    state.dispatch_running = True
    while 1:
        seq = None
        if state.master_flag:
            state.num_bots = len(state.vehicles)
        else:
            state.num_bots = len(state.pos_array)
        try:
            if _next_data is not None:
                data, address, seq = _next_data, _next_address, _next_seq
                _next_data, _next_address, _next_seq = None, None, None
            else:
                while sockets.pending_command.seq <= state.last_seq:
                    # No foreground mission runs while waiting here, so this
                    # thread owns every bot without a background task.
                    sync_idle_bots_with_telemetry()
                    time.sleep(0.01)
                data = sockets.pending_command.data
                address = sockets.pending_command.address
                state.last_seq = sockets.pending_command.seq
                seq = state.last_seq

            lifecycle.begin(seq, data)
            skip_rest = _dispatch_one(data)
            lifecycle.foreground_done(seq)
            if skip_rest:
                continue
        except MissionPreempted as preempt:
            # A mission loop noticed a newer command mid-flight (via
            # check_for_new_command) and unwound here instead of running to
            # completion. Dispatch the preempting command immediately on the
            # next iteration -- no idle wait for a fresh mailbox seq.
            lifecycle.foreground_preempted(seq, preempt.data)
            _next_data, _next_address, _next_seq = (
                preempt.data,
                preempt.address,
                preempt.seq,
            )
            state.last_seq = sockets.pending_command.seq
        except Exception as e:
            # Previously a bare `pass` here -- any exception inside a mission
            # loop (search/split/goal/home/...) silently killed the mission for
            # every bot at once with zero trace, which is why a mid-mission
            # failure (e.g. an index mismatch after a bot removal) looked like
            # the swarm just stopped for no reason. Log it so the real cause is
            # visible instead of only the flags being reset.
            if isinstance(e, NoAirborneUAV):
                print("[airborne] command refused:", e)
            elif isinstance(e, FenceViolation):
                # Refused before anything was assigned: one line, no traceback.
                print("[fence] command refused, outside the geofence:", e)
            else:
                print("[mission] aborted by exception:", repr(e))
            lifecycle.foreground_failed(seq, e)
            if not isinstance(e, FenceViolation):
                traceback.print_exc()
            if state.search_flag:
                state.search_flag = False
            if state.split_flag:
                state.split_flag = False
            if state.start_flag:
                state.start_flag = False
            if state.circle_formation_flag:
                state.circle_formation_flag = False
            if state.home_flag:
                state.home_flag = False
            if state.home_goto_flag:
                state.home_goto_flag = False
        finally:
            # Main thread, no mission loop running: close any plot window an
            # interrupted mission left open (search/split/navigate only close
            # theirs on "stop"), before a dronekit thread's garbage collection
            # frees it and aborts the process.
            viz.close_leftover_windows()


if __name__ == "__main__":
    run()
