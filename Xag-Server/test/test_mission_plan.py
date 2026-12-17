"""Plan Mission panel: plan -> MISSION_ITEM_INT conversion and terrain check."""

from types import SimpleNamespace

import pytest

from flockwave.server import mission_plan as mp

PLAN = [
    {"command": "VTOL_TAKEOFF", "lat": 26.9251310, "lon": 70.8655071, "alt": 100, "frame": "relative"},
    {"command": "LOITER_UNLIM", "lat": 26.9887831, "lon": 70.8855057, "alt": 100, "p3": -150},
    {"command": "LOITER_TIME", "lat": 27.0811370, "lon": 70.9648132, "alt": 120, "p1": 30, "p3": 200},
    {"command": "RETURN_TO_LAUNCH", "lat": 0, "lon": 0, "alt": 0},
]


def test_home_placeholder_then_items_in_order():
    items = mp.build_items(PLAN)
    assert len(items) == 5
    assert items[0]["command"] == 16 and items[0]["z"] == 0  # home, seq 0
    assert [i["command"] for i in items[1:]] == [84, 17, 19, 20]
    assert items[1]["x"] == 269251310 and items[1]["y"] == 708655071
    assert items[1]["frame"] == 3  # relative
    assert items[2]["param3"] == -150  # loiter radius, negative = anticlockwise
    assert (items[3]["param1"], items[3]["param3"]) == (30, 200)
    assert (items[4]["x"], items[4]["y"]) == (0, 0)  # RTL has no position


@pytest.mark.parametrize(
    "bad, message",
    [
        ([], "empty"),
        ([{"command": "FLY_SOMEWHERE", "lat": 1, "lon": 1}], "unknown command"),
        ([{"command": "WAYPOINT", "lat": 0, "lon": 0, "alt": 100}], "invalid position"),
        ([{"command": "WAYPOINT", "lat": 95, "lon": 1, "alt": 100}], "invalid position"),
        ([{"command": "WAYPOINT", "lat": 1, "lon": 1, "alt": "high"}], "not a number"),
        ([{"command": "WAYPOINT", "lat": 1, "lon": 1, "frame": "sideways"}], "unknown frame"),
    ],
)
def test_invalid_plans_are_refused(bad, message):
    with pytest.raises(mp.PlanError, match=message):
        mp.build_items(bad)


def test_read_back_round_trip_matches():
    items = mp.build_items(PLAN)
    for sent in items[1:]:
        msg = SimpleNamespace(seq=1, **{k: sent[k] for k in ("command", "frame", "x", "y", "z")},
                              param1=sent["param1"], param2=sent["param2"],
                              param3=sent["param3"], param4=sent["param4"])
        assert mp._same(sent, mp.item_to_plan(msg))
        if sent["command"] != 20:  # RTL has no height to check (next test)
            msg.z += 5
            assert not mp._same(sent, mp.item_to_plan(msg))
        msg.param1 += 1
        assert not mp._same(sent, mp.item_to_plan(msg))


def test_rtl_read_back_as_absolute_zero_matches():
    # Sent with the panel's frame and height; ArduPilot stores RTL without
    # them and reads it back as frame GLOBAL (absolute), 0/0/0.
    sent = mp.build_items([dict(PLAN[0]), {"command": "RETURN_TO_LAUNCH", "alt": 100, "frame": "relative"}])[2]
    got = {"command": "RETURN_TO_LAUNCH", "frame": "absolute", "lat": 0.0, "lon": 0.0,
           "alt": 0.0, "p1": 0.0, "p2": 0.0, "p3": 0.0, "p4": 0.0}
    assert sent["frame"] == 3 and sent["z"] == 100
    assert mp._same(sent, got)
    assert not mp._same(sent, dict(got, command="LAND"))
    assert not mp._same(sent, dict(got, p1=1.0))


def test_waypoint_frame_and_position_still_checked():
    sent = mp.build_items([dict(PLAN[0])])[1]
    got = {"command": "VTOL_TAKEOFF", "frame": "relative", "lat": 26.9251310, "lon": 70.8655071,
           "alt": 100.0, "p1": 0.0, "p2": 0.0, "p3": 0.0, "p4": 0.0}
    assert mp._same(sent, got)
    assert not mp._same(sent, dict(got, frame="absolute"))
    assert not mp._same(sent, dict(got, lat=26.9251410))
    assert not mp._same(sent, dict(got, alt=0.0))


def flat(height):
    return lambda lat, lon: height


def test_terrain_clear_plan_passes():
    assert mp.terrain_problems(PLAN, (26.92, 70.86), flat(200), 50) == []


def test_ridge_between_waypoints_is_found():
    # Terrain 200 m everywhere except a 280 m ridge between items 1 and 2;
    # the plan flies at 100 m above a 200 m home = 300 m AMSL -> 20 m clearance.
    def ridge(lat, lon):
        return 280 if 26.95 < lat < 26.96 else 200

    problems = mp.terrain_problems(PLAN, (26.92, 70.86), ridge, 50)
    assert len(problems) == 1 and problems[0].startswith("item 2: 20 m above terrain")


def test_missing_terrain_is_a_problem_not_safe():
    assert "no terrain data at the home" in mp.terrain_problems(PLAN, (1, 1), lambda a, b: None, 50)[0]


# -- set current item (Mission Planner "Set WP") --------------------------------

import trio
from trio.testing import MockClock


class FakeUav:
    """Answers like ArduPilot: holds `mission` (seq 1.. = plan items) and
    reports MISSION_CURRENT after MISSION_SET_CURRENT, unless `silent`."""

    def __init__(self, mission, silent=False):
        self.mission = mission  # MAV_CMD ids, index 0 = seq 1
        self.silent = silent
        self.sent = []

    async def __call__(self, message, wait_for_one_of=None):
        name, fields = message
        self.sent.append((name, dict(fields)))
        if self.silent:
            await trio.sleep_forever()
        seq = fields.get("seq")
        if name == "MISSION_REQUEST_INT":
            if 1 <= seq <= len(self.mission):
                return "item", SimpleNamespace(seq=seq, command=self.mission[seq - 1])
            return "ack", SimpleNamespace(type=1)  # MAV_MISSION_ERROR
        if name == "MISSION_SET_CURRENT":
            if 1 <= seq <= len(self.mission):
                return "current", SimpleNamespace(seq=seq)
            await trio.sleep_forever()  # ArduPilot ignores an invalid seq
        raise AssertionError("unexpected message %s" % name)


def run_set_current(monkeypatch, fake, *args):
    monkeypatch.setattr(
        mp.AutoMissionManager, "for_uav", classmethod(lambda cls, uav: SimpleNamespace(_sender=fake))
    )
    return trio.run(mp.set_current, object(), *args, clock=MockClock(autojump_threshold=0))


MISSION = [84, 17, 16, 20]  # VTOL_TAKEOFF, LOITER_UNLIM, WAYPOINT, RTL


def test_set_current_checks_item_then_switches(monkeypatch):
    fake = FakeUav(MISSION)
    assert run_set_current(monkeypatch, fake, 3, "WAYPOINT") == {"ok": True, "seq": 3}
    assert [n for n, _ in fake.sent] == ["MISSION_REQUEST_INT", "MISSION_SET_CURRENT"]
    assert fake.sent[1][1] == {"seq": 3}


def test_set_current_refuses_when_table_differs_from_uav(monkeypatch):
    fake = FakeUav(MISSION)
    result = run_set_current(monkeypatch, fake, 3, "LOITER_TIME")
    assert result["ok"] is False and result["reason"] == "mismatch"
    assert "WAYPOINT" in result["detail"]
    assert [n for n, _ in fake.sent] == ["MISSION_REQUEST_INT"]  # nothing switched


def test_set_current_refuses_item_beyond_mission(monkeypatch):
    fake = FakeUav(MISSION)
    result = run_set_current(monkeypatch, fake, 9, "WAYPOINT")
    assert result == {"ok": False, "reason": "mismatch", "detail": "the UAV has no item 9"}
    assert "MISSION_SET_CURRENT" not in [n for n, _ in fake.sent]


def test_set_current_error_when_uav_does_not_confirm(monkeypatch):
    fake = FakeUav(MISSION, silent=True)
    result = run_set_current(monkeypatch, fake, 3)  # no command: no read-back
    assert result == {"ok": False, "reason": "error", "detail": "the UAV did not switch to item 3"}
    assert [n for n, _ in fake.sent] == ["MISSION_SET_CURRENT"] * 3  # 1 try + 2 retries


@pytest.mark.parametrize("seq", [0, -1, 1.5, "3", None, True])
def test_set_current_never_sends_home_or_bad_seq(monkeypatch, seq):
    fake = FakeUav(MISSION)
    result = run_set_current(monkeypatch, fake, seq, "WAYPOINT")
    assert result["ok"] is False and result["reason"] == "invalid"
    assert fake.sent == []
