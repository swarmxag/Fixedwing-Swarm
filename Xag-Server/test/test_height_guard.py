"""Tests for the server-side "nothing flies at a height the operator did not
give" gate, which compares against what the master itself reports."""

import re
from pathlib import Path

import pytest

from flockwave.server import height_guard

APP = Path(height_guard.__file__).with_name("app.py").read_text(encoding="utf-8")


def snapshot(heights=None, same=False, same_height=None, uavs=(1, 2, 3)):
    """What the master reports: its heights by UAV id (no defaults)."""
    return {
        "uav_ids": list(uavs),
        "altitude": {
            "heights": {str(u): float(h) for u, h in (heights or {}).items()},
            "same_height": same_height,
            "same_alt_flag": same,
        },
    }


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setattr(height_guard, "_expected", {})
    monkeypatch.setattr(height_guard, "_same_height", None)


def test_no_height_given_is_refused_until_one_is():
    refusal = height_guard.check(["01"], snapshot())
    assert refusal.startswith("height_not_set|")
    assert "UAV 1." in refusal

    height_guard.note_different(100, 10, [], snapshot())
    assert height_guard.check(["01"], snapshot({1: 100, 2: 110, 3: 120})) is None


def test_ladder_is_the_position_in_the_selection_sorted_by_id():
    assert height_guard.ladder(300, 100, ["03"], snapshot()) == {3: 300.0}
    assert height_guard.ladder(300, 100, ["03", "01"], snapshot()) == {1: 300.0, 3: 400.0}
    assert height_guard.ladder(300, 100, [], snapshot(uavs=(3, 1))) == {1: 300.0, 3: 400.0}


def test_one_selected_uav_gets_the_base():
    height_guard.note_different(300, 100, ["03"], snapshot())
    assert height_guard.check(["03"], snapshot({3: 300})) is None


def test_height_for_some_uavs_does_not_cover_the_others():
    height_guard.note_different(100, 10, ["01", "02"], snapshot())
    now = snapshot({1: 100, 2: 110})
    assert height_guard.check(["02"], now) is None
    assert "UAV 3." in height_guard.check(["03"], now)
    assert "UAV 3." in height_guard.check(["01", "03"], now)
    assert "UAV 3." in height_guard.check([], now)


def test_master_without_the_heights_is_refused():
    # another computer became master, or its saved heights are older
    height_guard.note_different(100, 10, [], snapshot())
    assert height_guard.check([], snapshot({1: 100, 2: 110, 3: 120})) is None
    assert "UAV 1, 2, 3." in height_guard.check([], snapshot())
    assert "UAV 2." in height_guard.check([], snapshot({1: 100, 2: 300, 3: 120}))


def test_acknowledged_but_never_applied_is_refused():
    # e.g. a stop discarded the queued 'different'
    height_guard.note_different(100, 10, [], snapshot())
    assert height_guard.check([], snapshot()) is not None


def test_unreadable_master_is_refused():
    height_guard.note_different(100, 10, [], snapshot())
    assert height_guard.check([], None).startswith("height_not_set|")


def test_uav_joining_later_needs_its_own_height():
    height_guard.note_different(100, 10, [], snapshot())
    now = snapshot({1: 100, 2: 110, 3: 120}, uavs=(1, 2, 3, 4))
    assert "UAV 4." in height_guard.check([], now)


def test_uav_the_master_does_not_fly_is_not_a_target():
    height_guard.note_different(100, 10, [], snapshot())
    assert height_guard.check(["01", "09"], snapshot({1: 100, 2: 110, 3: 120})) is None


def test_removal_keeps_each_height_with_its_uav():
    height_guard.note_different(100, 10, [], snapshot())
    assert height_guard.check([], snapshot({1: 100, 3: 120}, uavs=(1, 3))) is None


def test_same_height_must_match_what_the_operator_gave():
    assert height_guard.check([], snapshot(same=True, same_height=100)) is not None
    height_guard.note_same(150)
    assert height_guard.check([], snapshot(same=True, same_height=150)) is None
    assert height_guard.check([], snapshot(same=True, same_height=100)) is not None


def test_leaving_same_altitude_the_others_keep_the_shared_height():
    height_guard.note_same(250)
    height_guard.note_different(350, 10, ["01"], snapshot())
    now = snapshot({1: 350, 2: 250, 3: 250})
    assert height_guard.check([], now) is None


def _block(msg):
    """Source of one `if msg == "..."` block of the X-UAV-socket handler."""
    found = re.findall(
        rf'^ +if msg == "{msg}":.*?(?=^ +if msg == |\Z)', APP, re.M | re.S
    )
    assert found, msg
    return re.sub(r"^\s*#.*$", "", found[-1], flags=re.M)  # code only


@pytest.mark.parametrize(
    "msg,sender",
    [
        ("goal", "goal_socket("),
        ("autogoal", "autogoal_socket("),
        ("search", "search_socket("),
        ("groupsplit", "splitmission("),
        ("spificsplit", "specificsplit("),
        ("specific_bot_goal", "specific_bot_goal_socket("),
        ("disperse", "disperse_socket("),
        ("aggregate", "aggregate_socket("),
        ("loiter", "loiter("),
        ("recover_resume", "ROUTER.resume_recovery"),
        ("home", "home_socket("),
        ("home_goto", "home_goto_socket("),
    ],
)
def test_flying_commands_check_height_before_sending_anything(msg, sender):
    block = _block(msg)
    # Either the shortcut, or the same call written out (autogoal reuses the
    # snapshot it reads for the loiter radii).
    checks = [c for c in ("await height_refusal(", "height_guard.check(") if c in block]
    assert checks, f"{msg}: no height check"
    first_check = min(block.index(c) for c in checks)
    first_send = block.index(sender)
    if "stop_socket()" in block:
        first_send = min(first_send, block.index("stop_socket()"))
    assert first_check < first_send


@pytest.mark.parametrize(
    "msg", ["stop", "return", "landing", "landingmission", "fence"]
)
def test_safety_commands_are_never_refused(msg):
    assert "height_refusal(" not in _block(msg)


@pytest.mark.parametrize("msg,note", [("different", "note_heights"), ("same", "note_same")])
def test_height_counts_only_once_acknowledged(msg, note):
    block = _block(msg)
    assert "if not delivery_failures:" in block
    assert block.index("_socket(") < block.index(f"height_guard.{note}(")
