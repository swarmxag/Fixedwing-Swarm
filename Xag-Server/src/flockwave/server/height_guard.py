"""Server-side gate: nothing flies at a height the operator did not give.

A swarm computer has no default heights: a UAV has the height the operator gave
it, or none (then it only holds its own current height). Heights can still be
missing on the master -- another computer became master, its saved heights
are older -- so this does not trust what was sent: before a flying command it
compares the heights the operator gave with the ones the master reports, by
UAV id (the snapshot it already provides, Router.master_snapshot). Any target UAV that differs, for whatever
reason, refuses the command before anything is sent and the GUI receives
"height_not_set|<message>". This works the same with one computer or many.

A UAV the master does not fly is not a target: the swarm would ignore it. An
empty id list means every UAV the master flies, as it does on the swarm computer.
"""

REFUSED = "height_not_set"

_expected = {}  # UAV id (int) -> height the operator gave through "different"
_same_height = None  # height the operator gave through "same"


def _ints(ids):
    """GUI ids are zero-padded strings ("01")."""
    result = []
    for uav_id in ids or ():
        try:
            result.append(int(uav_id))
        except (TypeError, ValueError):
            print(f"[height-guard] ignoring unusable UAV id {uav_id!r}")
    return result


def _refusal(text):
    print("[height-guard] command refused:", text)
    return f"{REFUSED}|{text}"


def ladder(base, step, ids, snapshot):
    """{UAV id: height} of a 'different' command -- the swarm computer's rule
    (medur_swarm/heights.py): base + step * <position of the UAV among the
    selected ids sorted by id>; nothing selected = every UAV the master flies."""
    targets = sorted(set(_ints(ids))) or sorted(
        set(_ints((snapshot or {}).get("uav_ids")))
    )
    return {u: float(base + step * k) for k, u in enumerate(targets)}


def describe(heights):
    return ", ".join(f"UAV {u} -> {h:g} m" for u, h in sorted(heights.items()))


def note_heights(heights, swarm_ids=()):
    """The master acknowledged 'different' with these {UAV id: height}."""
    global _same_height
    if _same_height is not None:
        # Leaving Same Altitude: the swarm keeps every other UAV it flies at
        # the shared height, so that is what each is expected to report now.
        for uav_id in set(_expected) | set(_ints(swarm_ids)):
            _expected[uav_id] = _same_height
        _same_height = None
    for uav_id, height in heights.items():
        _expected[int(uav_id)] = float(height)


def note_different(base, step, ids, snapshot):
    """The master acknowledged 'different'. Returns the heights it set."""
    heights = ladder(base, step, ids, snapshot)
    note_heights(heights, (snapshot or {}).get("uav_ids"))
    return heights


def note_same(height):
    """The master acknowledged 'same'."""
    global _same_height
    _same_height = float(height)


def check(ids, snapshot):
    """None if the command may be sent, otherwise the refusal for the GUI.
    `snapshot` is the master's own report, None if it could not be read."""
    if not snapshot:
        return _refusal(
            "Height not confirmed: could not read the heights from the swarm "
            "computer. Check the swarm link."
        )
    altitude = snapshot.get("altitude") or {}
    swarm_ids = _ints(snapshot.get("uav_ids"))
    requested = _ints(ids)
    targets = [u for u in swarm_ids if not requested or u in requested]

    if altitude.get("same_alt_flag"):
        ok = _same_height is not None and altitude.get("same_height") == _same_height
        missing = [] if ok else targets
    else:
        # The master's heights by UAV id; a UAV it has none for is missing.
        reported = altitude.get("heights") or {}
        missing = [
            u
            for u in targets
            if reported.get(str(u)) is None or _expected.get(u) != reported[str(u)]
        ]
    if not missing:
        return None
    names = ", ".join(str(u) for u in sorted(missing))
    return _refusal(f"Height not set for UAV {names}. Send Change Altitude first.")
