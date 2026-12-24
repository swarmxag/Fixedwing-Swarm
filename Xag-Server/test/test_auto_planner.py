"""Auto planner (Plan Mission panel, "Same plan for all UAVs")."""

import math
from types import SimpleNamespace

import pytest

from flockwave.server import auto_planner as ap
from flockwave.server import qp_core as q

LAT0, LON0 = 13.4535, 80.2262


def fleet(n, wind=0.0, wind_dir=0.0, heading=0.0, spacing=10.0, ids=None, noses=None):
    """n UAVs parked `spacing` m apart on an east-west line."""
    out = []
    for k in range(n):
        lat, lon = q.enu_to_geodetic((k - (n - 1) / 2) * spacing, 0.0, LAT0, LON0)
        out.append({
            "id": ids[k] if ids else str(k + 1),
            "lat": lat, "lon": lon, "amsl": 6.0,
            "heading": noses[k] if noses else heading,
            "wind_speed": wind, "wind_dir": wind_dir,
        })
    return out


def bearing_and_distance(a, b):
    """Compass bearing (deg) and distance (m) from item a to item b."""
    x, y = q.geodetic_to_enu(b["lat"], b["lon"], a["lat"], a["lon"])
    return math.degrees(math.atan2(x, y)) % 360, math.hypot(x, y)


def ang_diff(a, b):
    return abs((a - b + 180) % 360 - 180)


@pytest.mark.parametrize("n", [1, 2, 3, 5])
@pytest.mark.parametrize("wind", [0.0, 6.0])
def test_three_items_per_uav_and_a_safe_schedule(n, wind):
    uavs = fleet(n, wind=wind)
    r = ap.plan_selected(uavs, {"heading_deg": 0})
    assert r["ok"], r["reasons"]
    assert set(r["plans"]) == {u["id"] for u in uavs}
    for u in uavs:
        items = r["plans"][u["id"]]
        assert [i["command"] for i in items] == ["VTOL_TAKEOFF", "WAYPOINT", "LOITER_UNLIM"]
        tko, wp, loiter = items
        # takeoff where it is parked
        assert (tko["lat"], tko["lon"]) == pytest.approx((u["lat"], u["lon"]), abs=1e-7)
        # waypoint 350 m out along the heading
        brg, dist = bearing_and_distance(tko, wp)
        assert dist == pytest.approx(350.0, abs=1.0)
        assert ang_diff(brg, 0.0) < 0.5
        assert wp["p2"] == 90.0
        # unlimited loiter, 300 m, ahead
        assert abs(loiter["p3"]) == 300.0
        assert bearing_and_distance(tko, loiter)[1] > 350.0
        assert {i["frame"] for i in items} == {"relative"}
        # VTOL climbs to the UAV's own height; all three items at that height
        assert tko["alt"] == wp["alt"] == loiter["alt"]
    s = r["summary"]
    assert sorted(s["launch_order"]) == sorted(u["id"] for u in uavs)
    assert s["uavs"][0]["launch_s"] == 0.0
    if n > 1:
        assert s["worst_index"] >= 1.0
        # rings: Sh 100 m + 2 x loiter half-width (>= 30 m each)
        assert s["closest_ring_gap_m"] >= 160
        delays = [u["launch_s"] for u in s["uavs"]]
        assert all(b - a >= 30 for a, b in zip(delays, delays[1:]))


def test_heights_follow_natural_uav_id_order():
    r = ap.plan_selected(fleet(3, ids=["10", "2", "1"]), {"base_alt": 100, "height_step": 20})
    assert r["ok"], r["reasons"]
    alts = {uid: items[0]["alt"] for uid, items in r["plans"].items()}
    assert alts == {"1": 100.0, "2": 120.0, "10": 140.0}


def test_loiters_fan_out_left_to_right_without_sharing_a_ring():
    r = ap.plan_selected(fleet(3), {"heading_deg": 0})
    assert r["ok"], r["reasons"]
    lon = {uid: items[2]["lon"] for uid, items in r["plans"].items()}
    assert lon["1"] < lon["2"] < lon["3"]  # UAV 1 parked furthest west


def test_manual_heading_is_used_for_every_uav():
    r = ap.plan_selected(fleet(2, noses=[10.0, 200.0]), {"heading_mode": "manual", "heading_deg": 90})
    assert r["ok"], r["reasons"]
    for items in r["plans"].values():
        brg, dist = bearing_and_distance(items[0], items[1])
        assert ang_diff(brg, 90.0) < 0.5 and dist == pytest.approx(350.0, abs=1.0)


def test_nose_mode_uses_each_uavs_own_heading():
    uavs = fleet(2, spacing=200.0, noses=[350.0, 10.0])
    r = ap.plan_selected(uavs, {"heading_mode": "nose"})
    assert r["ok"], r["reasons"]
    for u in uavs:
        items = r["plans"][u["id"]]
        brg, _ = bearing_and_distance(items[0], items[1])
        assert ang_diff(brg, u["heading"]) < 0.5
    assert r["summary"]["heading_deg"] in (0, 360)


def test_converging_noses_are_rejected_or_kept_apart():
    # Two UAVs 10 m apart whose noses point across each other's first leg.
    r = ap.plan_selected(fleet(2, noses=[60.0, 300.0]), {"heading_mode": "nose"})
    if r["ok"]:
        assert r["summary"]["worst_index"] >= 1.0
    else:
        assert r["reasons"] and not r.get("plans")


def test_wind_above_the_vtol_limit_is_refused():
    r = ap.plan_selected(fleet(2, wind=14.0), {"heading_deg": 0})
    assert not r["ok"]
    assert "VTOL" in r["reasons"][0]
    assert "plans" not in r


def test_no_wind_report_plans_calm_with_a_warning():
    r = ap.plan_selected(fleet(1), {"heading_deg": 0})
    assert r["ok"]
    assert r["summary"]["wind"]["reported_by"] == 0
    assert any("calm" in w for w in r["warnings"])


def test_heading_far_off_into_wind_is_warned():
    r = ap.plan_selected(fleet(1, wind=6.0, wind_dir=180.0), {"heading_deg": 0})
    assert r["ok"]
    assert any("into-wind" in w for w in r["warnings"])


def test_transition_must_fit_before_the_waypoint_turn():
    r = ap.plan_selected(fleet(1), {"wp_distance_m": 200, "wp_radius_m": 90})
    assert not r["ok"]
    assert "transition" in r["reasons"][0]


@pytest.mark.parametrize(
    "uavs, settings, message",
    [
        ([], {}, "at least one"),
        (fleet(1) + fleet(1), {}, "twice"),
        ([{**fleet(1)[0], "lat": 0.0, "lon": 0.0}], {}, "no position"),
        (fleet(1), {"heading_mode": "sideways"}, "heading_mode"),
        (fleet(1), {"loiter_radius_m": "big"}, "not a number"),
    ],
)
def test_bad_inputs_are_refused(uavs, settings, message):
    r = ap.plan_selected(uavs, settings)
    assert not r["ok"]
    assert message in r["reasons"][0]


def test_snapshot_reads_telemetry_only():
    status = SimpleNamespace(
        position=SimpleNamespace(lat=13.45, lon=80.22, amsl=7.5),
        heading=271.0, wind_speed=4.2, wind_direction=310.0,
    )
    snap = ap.snapshot_uav("03", SimpleNamespace(status=status))
    assert snap == {
        "id": "03", "lat": 13.45, "lon": 80.22, "amsl": 7.5,
        "heading": 271.0, "wind_speed": 4.2, "wind_dir": 310.0,
    }
