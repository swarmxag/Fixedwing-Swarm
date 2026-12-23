"""Concurrent-command interception: lets a goal/search/split/different (and
add/remove) command targeting a specific UAV subset take effect immediately,
without preempting whatever mission the rest of the swarm is currently
flying. Any other newer command (or one with no subset, i.e. targeting the
whole swarm) still preempts the running foreground mission via
MissionPreempted."""

from medur_swarm import state
from medur_swarm.communication import lifecycle
from medur_swarm.communication.sockets import pending_command
from medur_swarm.uav.telemetry import sync_swarm_with_telemetry


class MissionPreempted(Exception):
    """Raised from inside a mission-flying loop (by
    check_for_new_command) when a command newer than the one it started
    with has arrived on sock2 mid-mission. Carries the preempting
    command so the outer dispatch loop can process it immediately
    instead of waiting for the interrupted mission to finish."""

    def __init__(self, data, address, seq=None):
        self.data = data
        self.address = address
        self.seq = seq


def check_for_new_command(started_seq):
    """Call once per iteration inside an interruptible mission loop.
    Selected goal/search/split (and add/remove) commands targeting a
    specific UAV subset are handled concurrently without preempting the
    running mission; any other newer command (or one with no subset,
    i.e. targeting the whole swarm) still preempts it via
    MissionPreempted."""
    # Imported lazily to avoid a circular import: every tasks/*.py module
    # (and uav/management.py) calls back into this function from their own
    # foreground mission loops, while this function needs to call into
    # them. By the time any mission loop actually runs, main.py has
    # already finished importing every module below, so this resolves
    # exactly like a shared-module-global lookup would have in the
    # original single-file script.
    from medur_swarm.tasks.goal import (
        handle_concurrent_autogoal_command,
        handle_concurrent_autogoal_radius_command,
        handle_concurrent_goal_command,
    )
    from medur_swarm.tasks.search import handle_concurrent_search_command
    from medur_swarm.tasks.split import handle_concurrent_split_command
    from medur_swarm.tasks.altitude import handle_concurrent_different_command
    from medur_swarm.uav.management import (
        handle_concurrent_add_command,
        handle_concurrent_remove_command,
    )

    from medur_swarm.boundary import FenceViolation

    if pending_command.seq > started_seq:
        concurrent_seq = pending_command.seq
        if concurrent_seq > state.handled_concurrent_command_seq:
            try:
                with lifecycle.claiming(concurrent_seq):
                    # Same contract as the main dispatch loop (main.py): a
                    # command starts from where the aircraft actually are, not
                    # from bots that have drifted away from them. This path
                    # assigns tasks straight from the handlers below, so
                    # without this a concurrently handled command re-anchored
                    # nothing at all.
                    #
                    # Safe from both threads that can own a bot here: this one
                    # is the foreground mission loop that called us, so it owns
                    # its own bots, and sync_swarm_with_telemetry holds
                    # active_goal_tasks_lock for the background runner's.
                    sync_swarm_with_telemetry()
                    handled = (
                        handle_concurrent_goal_command(pending_command.data)
                        or handle_concurrent_autogoal_command(pending_command.data)
                        or handle_concurrent_search_command(pending_command.data)
                        or handle_concurrent_split_command(pending_command.data)
                        or handle_concurrent_different_command(pending_command.data)
                        or handle_concurrent_autogoal_radius_command(pending_command.data)
                        or handle_concurrent_remove_command(pending_command.data)
                        or handle_concurrent_add_command(pending_command.data)
                    )
            except FenceViolation as e:
                # Refused, not run: consume it so it neither interrupts the
                # running mission nor gets retried by the foreground handler.
                print("[airborne]" if e.__class__.__name__ == "NoAirborneUAV" else "[fence]",
                      "command refused:", e)
                state.handled_concurrent_command_seq = concurrent_seq
                state.last_seq = concurrent_seq
                lifecycle.concurrent_refused(concurrent_seq, str(e))
                return None
        else:
            handled = False
        if handled:
            state.handled_concurrent_command_seq = concurrent_seq
            state.last_seq = concurrent_seq
            lifecycle.concurrent_handled(concurrent_seq)
            return None
        if pending_command.seq <= state.handled_concurrent_command_seq:
            return None
        raise MissionPreempted(
            pending_command.data, pending_command.address, pending_command.seq
        )


def apply_pending_topology_command():
    """For mission loops that do not call check_for_new_command: apply a
    pending 'remove,N' / 'add,N' without leaving the mission. Anything else
    (goal, search, stop, ...) is left in the mailbox untouched, exactly as
    before. Each mailbox seq is applied at most once. Returns True if a
    topology command was consumed."""
    from medur_swarm.uav import topology
    from medur_swarm.uav.management import (
        handle_concurrent_add_command,
        handle_concurrent_remove_command,
    )

    seq = pending_command.seq  # read before data: _promote sets data first
    if seq <= state.last_seq or seq <= state.handled_concurrent_command_seq:
        return False
    data = pending_command.data
    if not topology.is_topology_command(data):
        return False
    with lifecycle.claiming(seq):
        handled = handle_concurrent_remove_command(
            data
        ) or handle_concurrent_add_command(data)
    state.handled_concurrent_command_seq = seq
    state.last_seq = seq
    if handled:
        lifecycle.concurrent_handled(seq)
    else:
        lifecycle.concurrent_refused(seq, "topology_change_failed")
    return True
