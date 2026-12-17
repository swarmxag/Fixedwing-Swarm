"""Guided plan (guided_plan.py): plan validation, and that every step sends
exactly the payload the existing GCS buttons send (compared against the
existing builders in swarm.py, called with a capturing socket)."""

import json

import pytest

from flockwave.server import guided_plan as gp
from flockwave.server import swarm


class Capture:
    def __init__(self):
        self.sent = []

    def sendto(self, data, kind=None):
        self.sent.append(data.decode() if isinstance(data, bytes) else data)
        return True


@pytest.fixture
def capture(monkeypatch):
    cap = Capture()
    monkeypatch.setattr(swarm, "master_udp", cap)
    monkeypatch.setattr(swarm, "udp_socket3", cap)
    return cap


def existing(capture, fn, *args):
    try:
        fn(*args)
    except Exception:
        pass  # path preview maths after the send may need an origin
    return capture.sent[0]


IDS = ["01", "03"]
LAT, LON = 26.9887831, 70.8855057


def steps(*items):
    return gp.build(list(items), IDS)["steps"]


def test_waypoint_is_the_goal_payload(capture):
    got = steps({"type": "WAYPOINT", "lat": LAT, "lon": LON})[0]
    want = existing(capture, swarm.goal_socket, [[LON, LAT]], 1, 0, [1, 3])
    assert got["payload"] == want
    assert got["wait"] == "completed"


def test_loiter_is_the_goal_payload_with_radius_and_waits_for_continue(capture):
    got = steps({"type": "LOITER_UNLIM", "lat": LAT, "lon": LON, "radius": 250, "direction": "ccw"})[0]
    want = existing(capture, swarm.goal_socket, [[LON, LAT]], -1, 250, [1, 3])
    assert got["payload"] == want
    assert got["wait"] == "continue"


def test_search_is_the_search_payload(capture):
    got = steps({"type": "SEARCH", "lat": LAT, "lon": LON, "coverage": 5000, "gridspacing": 500})[0]
    want = existing(capture, swarm.search_socket, [[LON, LAT]], 500, 5000, [1, 3])
    assert got["payload"] == want


def test_split_is_the_split_payload(capture):
    got = steps({"type": "SPLIT", "centers": [[LAT, LON], [LAT + 0.01, LON]], "coverage": 3000, "gridspacing": 300})[0]
    want = existing(capture, swarm.splitmission, [[LON, LAT], [LON, LAT + 0.01]], [1, 3], 300, 3000)
    assert got["payload"] == want


def test_altitude_steps_are_the_same_and_different_payloads(capture):
    got = steps({"type": "ALTITUDE", "mode": "different", "alt": 120, "alt_diff": 20},
                {"type": "ALTITUDE", "mode": "same", "alt": 150})
    assert got[0]["payload"] == existing(capture, swarm.different_alt_socket, 120, 20, [1, 3])
    capture.sent.clear()
    assert got[1]["payload"] == existing(capture, swarm.same_alt_socket, 150)
    assert got[0]["guard"] == {"different": [120.0, 20.0]} and got[1]["guard"] == {"same": 150.0}


def test_numbers_the_swarm_reads_with_int_are_sent_whole():
    # The swarm program does int(height) / int(grid): "100.0" raised
    # ValueError on the aircraft side and the plan stopped at that step.
    got = steps(
        {"type": "ALTITUDE", "mode": "different", "alt": 100.0, "alt_diff": 20.0},
        {"type": "ALTITUDE", "mode": "same", "alt": 150.0},
        {"type": "SEARCH", "lat": LAT, "lon": LON, "coverage": 5000.0, "gridspacing": 500.0},
        {"type": "SPLIT", "centers": [[LAT, LON]], "coverage": 3000.0, "gridspacing": 300.0},
        {"type": "LOITER_UNLIM", "lat": LAT, "lon": LON, "radius": 250.0},
    )
    assert got[0]["payload"] == "different,100,20,[1, 3]"
    assert got[1]["payload"] == "same,150"
    assert got[2]["payload"].split(",")[4:6] == ["500", "5000"]
    assert got[3]["payload"].endswith("_[1, 3]_300_3000")
    assert got[4]["payload"].split("_")[3] == "250"
    for step in got:
        assert ".0," not in step["payload"] and not step["payload"].endswith(".0")


@pytest.mark.parametrize(
    "item, key",
    [
        ({"type": "ALTITUDE", "mode": "same", "alt": 100.5}, "alt"),
        ({"type": "ALTITUDE", "mode": "different", "alt": 100, "alt_diff": 2.5}, "alt_diff"),
        ({"type": "SEARCH", "lat": LAT, "lon": LON, "coverage": 5000, "gridspacing": 50.5}, "gridspacing"),
        ({"type": "SPLIT", "centers": [[LAT, LON]], "coverage": 3000.5, "gridspacing": 300}, "coverage"),
    ],
)
def test_fractions_where_the_swarm_needs_whole_numbers_are_refused(item, key):
    with pytest.raises(gp.PlanError, match="%s must be a whole number" % key):
        steps(item)


def test_takeoff_and_rtl_are_server_steps():
    plan = gp.build([
        {"type": "TAKEOFF", "lat": LAT, "lon": LON, "alt": 100, "alt_diff": 20},
        {"type": "ALTITUDE", "mode": "different", "alt": 100, "alt_diff": 20},
        {"type": "WAYPOINT", "lat": LAT, "lon": LON},
        {"type": "RTL"},
    ], IDS)
    assert [s["kind"] for s in plan["steps"]] == ["server", "swarm", "swarm", "server"]
    assert plan["steps"][0]["action"] == "takeoff" and plan["steps"][-1]["action"] == "rtl"
    assert plan["takeoff"] == {"coords": [LAT, LON], "alt": 100.0, "alt_diff": 20.0}
    assert plan["uav_ids"] == [1, 3] and plan["gcs_ids"] == {1: "01", 3: "03"}
    json.dumps(plan)  # goes over UDP as JSON


@pytest.mark.parametrize("items, message", [
    ([], "empty"),
    ([{"type": "FLY"}], "unknown step"),
    ([{"type": "WAYPOINT", "lat": 0, "lon": 0}], "invalid position"),
    ([{"type": "RTL"}, {"type": "WAYPOINT", "lat": LAT, "lon": LON}], "RTL can only be the last"),
    ([{"type": "WAYPOINT", "lat": LAT, "lon": LON},
      {"type": "TAKEOFF", "lat": LAT, "lon": LON, "alt": 100, "alt_diff": 0}], "TAKEOFF can only be the first"),
    ([{"type": "TAKEOFF", "lat": LAT, "lon": LON, "alt": 100, "alt_diff": 0},
      {"type": "WAYPOINT", "lat": LAT, "lon": LON}], "add an ALTITUDE step"),
    ([{"type": "SEARCH", "lat": LAT, "lon": LON, "coverage": 0, "gridspacing": 500}], "coverage must be > 0"),
    ([{"type": "LOITER_UNLIM", "lat": LAT, "lon": LON}], "radius is missing"),
])
def test_invalid_plans_are_refused(items, message):
    with pytest.raises(gp.PlanError, match=message):
        gp.build(items, IDS)


def test_no_uavs_is_refused():
    with pytest.raises(gp.PlanError, match="no UAVs"):
        gp.build([{"type": "RTL"}], [])


# -- resume on a newly promoted master ----------------------------------------

class FakeRunners:
    """The master's plan runner as GuidedPlanService sees it: `status` is what
    a status request answers, `replies` the answer per other op."""

    def __init__(self):
        self.master = "10.0.0.1"
        self.status = None
        self.replies = {}
        self.sent = []

    def request(self, ip, op, timeout=0.5, retries=4, **fields):
        self.sent.append((ip, op, fields))
        return self.status if op == "status" else self.replies.get(op)

    def targets(self):
        return self.master, [self.master]


@pytest.fixture
def runners(monkeypatch):
    fake = FakeRunners()
    monkeypatch.setattr(gp, "request", fake.request)
    monkeypatch.setattr(gp, "runner_targets", fake.targets)
    return fake


def service_with_plan():
    service = gp.GuidedPlanService()
    service.plan = {"plan_id": "p1", "uav_ids": [1, 3], "gcs_ids": {1: "01", 3: "03"},
                    "takeoff": None, "steps": []}
    return service


def test_resume_on_a_new_master_goes_on_from_the_old_masters_step(runners):
    service = service_with_plan()
    runners.status = {"plan_id": "p1", "state": "running", "step": 4}
    service.poll()
    assert service.snapshot()["resume_step"] == 4

    # Master change: the new master has the plan loaded but never ran it.
    runners.master = "10.0.0.2"
    runners.status = {"plan_id": "p1", "state": "idle", "step": 0}
    service.poll()
    assert service.snapshot()["resume_step"] == 4  # its step 0 is not taken over

    runners.replies = {"resume": {"ok": False, "reason": "not_holding"}, "start": {"ok": True}}
    runners.sent.clear()
    assert service.control("resume") == {"ok": True}
    assert runners.sent == [("10.0.0.2", "resume", {}),
                            ("10.0.0.2", "start", {"plan_id": "p1", "from": 4})]


def test_resume_of_a_holding_plan_on_the_same_computer_is_unchanged(runners):
    service = service_with_plan()
    runners.status = {"plan_id": "p1", "state": "holding", "step": 2}
    service.poll()
    runners.replies = {"resume": {"ok": True}}
    runners.sent.clear()
    assert service.control("resume") == {"ok": True}
    assert runners.sent == [("10.0.0.1", "resume", {})]  # no start, no other step


def test_resume_without_a_known_step_sends_nothing_more(runners):
    # e.g. after a server restart: never start a plan again from step 1.
    service = service_with_plan()
    runners.status = {"plan_id": "p1", "state": "idle", "step": 0}
    service.poll()
    runners.replies = {"resume": {"ok": False, "reason": "not_holding"}}
    runners.sent.clear()
    assert service.control("resume") == {"ok": False, "reason": "not_holding"}
    assert [op for _, op, _ in runners.sent] == ["resume"]


def test_a_resumed_server_step_starts_fresh(runners):
    service = service_with_plan()
    service._phase_started.update({0: 1.0, 3: 2.0})  # takeoff wait began long ago
    service._rtl_done.update({3, 6})
    runners.status = {"plan_id": "p1", "state": "holding", "step": 3}
    service.poll()
    runners.replies = {"resume": {"ok": True}}
    service.control("resume")
    assert service._phase_started == {0: 1.0}  # only the resumed step is reset
    assert service._rtl_done == {6}


def test_a_refused_resume_resets_nothing(runners):
    service = service_with_plan()
    service._phase_started[3] = 1.0
    service._rtl_done.add(3)
    runners.status = {"plan_id": "p1", "state": "holding", "step": 3}
    service.poll()
    runners.replies = {"resume": {"ok": False, "reason": "not_master"}}
    service.control("resume")
    assert service._phase_started == {3: 1.0} and service._rtl_done == {3}


@pytest.mark.parametrize("status", [
    {"plan_id": "other", "state": "running", "step": 5},  # another plan
    {"plan_id": "p1", "state": "finished", "step": 7},    # not in progress
    {"plan_id": "p1", "state": "aborted", "step": 3},
])
def test_only_this_plan_in_progress_sets_the_resume_step(runners, status):
    service = service_with_plan()
    runners.status = status
    service.poll()
    assert service.snapshot()["resume_step"] is None
