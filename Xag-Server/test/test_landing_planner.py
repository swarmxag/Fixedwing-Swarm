"""Landing planner (Plan Mission panel, "Same plan for all UAVs" -> Landing)."""

import math
import random

import numpy as np
import pytest

from flockwave.server import auto_planner as ap
from flockwave.server import landing_planner as lp
from flockwave.server import qp_core as q

LAT0, LON0 = 13.4535, 80.2262


def fleet(n, wind=0.0, wind_dir=0.0, spacing=10.0):
    """n UAVs parked `spacing` m apart on an east-west line."""
    out = []
    for k in range(n):
        lat, lon = q.enu_to_geodetic((k - (n - 1) / 2) * spacing, 0.0, LAT0, LON0)
        out.append({"id": f"{k + 1:02d}", "lat": lat, "lon": lon, "amsl": 6.0, "heading": 0.0,
                    "wind_speed": wind, "wind_dir": wind_dir})
    return out


def auto_rows(snaps, heading=0.0):
    """Auto plan for `snaps`, then the landing planner's input built from it
    the way the GCS does (takeoff item, loiter item, flown radius)."""
    a = ap.plan_selected(snaps, {"heading_deg": heading})
    assert a["ok"], a["reasons"]
    rows = []
    for uid, items in a["plans"].items():
        tko, _, loiter = items
        rows.append({"id": uid, "pad": {"lat": tko["lat"], "lon": tko["lon"]},
                     "loiter": {"lat": loiter["lat"], "lon": loiter["lon"], "radius": loiter["p3"],
                                "alt": loiter["alt"]},
                     "radius_flown": a["summary"]["loiter_radius_flown_m"]})
    return a, rows


def plan(n, wind=0.0, wind_dir=0.0, heading=0.0, **settings):
    snaps = fleet(n, wind, wind_dir)
    a, rows = auto_rows(snaps, heading)
    settings.setdefault("fallback_heading_deg", heading)
    r = lp.plan_landing(rows, snaps, settings)
    return a, rows, r


def enu(item, lat0, lon0):
    return np.array(q.geodetic_to_enu(item["lat"], item["lon"], lat0, lon0))


def bearing(a, b):
    v = b - a
    return math.degrees(math.atan2(v[0], v[1])) % 360


def ang_diff(a, b):
    return abs((a - b + 180) % 360 - 180)


CASES = [(1, 0.0, 0.0), (2, 6.0, 0.0), (3, 0.0, 0.0), (3, 6.0, 0.0), (3, 6.0, 90.0),
         (3, 6.0, 180.0), (5, 6.0, 45.0)]


@pytest.mark.parametrize("n,wind,wind_dir", CASES)
def test_items_lanes_and_order(n, wind, wind_dir):
    a, rows, r = plan(n, wind, wind_dir)
    assert r["ok"], r["reasons"]
    s = r["summary"]
    lat0 = float(np.mean([x["pad"]["lat"] for x in rows]))
    lon0 = float(np.mean([x["pad"]["lon"] for x in rows]))
    loiter_alt = {x["id"]: x["loiter"]["alt"] for x in rows}

    # lowest first
    assert s["order"] == sorted(loiter_alt, key=lambda i: (loiter_alt[i], i))
    final_hdg = s["final_heading_deg"]
    if wind:
        assert ang_diff(final_hdg, wind_dir) < 1.0  # into the wind

    lands = []
    for u in s["uavs"]:
        items = r["plans"][u["id"]]
        assert [i["command"] for i in items] == ["DO_LAND_START", "WAYPOINT", "WAYPOINT", "WAYPOINT",
                                                 "VTOL_LAND"]
        assert all(i["command"] != "LAND" for i in items)
        assert {i["frame"] for i in items} == {"relative"}
        start, A, B, C, land = items
        assert (start["lat"], start["lon"]) == (land["lat"], land["lon"])
        assert land["alt"] == 0.0
        # heights: own layer at A, stepping down, final at 40 m
        assert A["alt"] == pytest.approx(loiter_alt[u["id"]])
        assert A["alt"] >= B["alt"] >= C["alt"] == pytest.approx(40.0)
        assert u["grad_pct"] <= 10.0
        # final: >= 350 m straight from C, along the final heading
        pc, pl = enu(C, lat0, lon0), enu(land, lat0, lon0)
        assert np.linalg.norm(pl - pc) >= 350.0
        assert ang_diff(bearing(pc, pl), final_hdg) < 1.0
        assert u["final_straight_m"] >= 1.5 * 18 ** 2 / 4 + lp.STOP_SETTLE_M
        assert u["safe_arcs"] and u["safe_pct"] >= 12
        lands.append(pl)
        assert {x["p2"] for x in (A, B, C)} == {90.0}

    # land points one lane spacing apart, at least 50 m
    for i in range(len(lands)):
        for j in range(i + 1, len(lands)):
            assert np.linalg.norm(lands[i] - lands[j]) >= max(lp.LAND_SEP_MIN_M, s["lane_spacing_m"] - 1)

    # press gaps: none for the first, at least MIN_GAP_S after that
    gaps = [u["gap_s"] for u in s["uavs"]]
    assert gaps[0] == 0
    assert all(g >= lp.MIN_GAP_S for g in gaps[1:])
    assert [u["delay_s"] for u in s["uavs"]] == list(np.cumsum(gaps))
    assert r["summary"]["planning_s"] < lp.TIME_BUDGET_S


def _bearing_in(b, arcs):
    for a in arcs:
        span = (a["to"] - a["from"]) % 360 or 360
        if (b - a["from"]) % 360 <= span:
            return True
    return False


@pytest.mark.parametrize("n,wind,wind_dir", [(3, 6.0, 0.0), (3, 6.0, 90.0), (4, 0.0, 0.0)])
def test_monte_carlo_raw_separation(n, wind, wind_dir):
    """Fly the plan many times the way an operator might: each "Land" at the
    advised gap after the previous one plus a wait of up to one orbit (for
    the safe arc), from a random point of the arc, the UAVs still waiting
    loitering at a random phase. Raw separation (100 m sideways or 30 m
    vertically, no buffers) must hold at all times."""
    a, rows, r = plan(n, wind, wind_dir)
    assert r["ok"], r["reasons"]
    s = r["summary"]
    lat0 = float(np.mean([x["pad"]["lat"] for x in rows]))
    lon0 = float(np.mean([x["pad"]["lon"] for x in rows]))
    w = q.Wind(wind, wind_dir, None)
    p = q.Params(Va_cruise=18.0, Va_loiter=18.0, no_crossing=False)
    settings = lp._settings({})
    r_turn = (18.0 + w.g) ** 2 / (q.G * math.tan(math.radians(30.0)))
    by_id = {x["id"]: x for x in rows}
    rng = random.Random(7)
    dt = 0.5

    def ring(row):
        c = enu(row["loiter"], lat0, lon0)
        R = max(abs(row["loiter"]["radius"]), row["radius_flown"])
        return c, R, row["loiter"]["radius"] > 0

    worst = math.inf
    for _ in range(25):
        press, paths = {}, {}
        t_prev = None
        for u in s["uavs"]:
            row = by_id[u["id"]]
            c, R, cw = ring(row)
            period = 2 * math.pi * R / 18.0
            t = 0.0 if t_prev is None else t_prev + u["gap_s"]
            t += rng.uniform(0.0, period)  # waiting for the safe arc
            while True:  # a random safe exit point
                b = rng.uniform(0, 360)
                if _bearing_in(b, u["safe_arcs"]):
                    break
            ex = c + R * np.array([math.sin(math.radians(b)), math.cos(math.radians(b))])
            th = math.atan2(ex[1] - c[1], ex[0] - c[0])
            tang = np.array([math.sin(th), -math.cos(th)]) if cw else np.array([-math.sin(th), math.cos(th)])
            items = r["plans"][u["id"]]
            ln = {"A": enu(items[1], lat0, lon0), "B": enu(items[2], lat0, lon0),
                  "C": enu(items[3], lat0, lon0), "L": enu(items[4], lat0, lon0),
                  "alt_A": items[1]["alt"], "alt_B": items[2]["alt"], "alt_C": items[3]["alt"]}
            pts, reach = lp._fly(ex, math.atan2(tang[0], tang[1]), [ln["A"], ln["B"], ln["C"], ln["L"]],
                                 90.0, r_turn)
            o = lp._timeline(pts, reach, ln, settings, p, w.vec())
            o.update(lp._samples(o, ln["L"], settings, p))
            press[u["id"]], paths[u["id"]] = t, o
            t_prev = t
        horizon = max(press[i] + paths[i]["t_end"] for i in press)
        tg = np.arange(0.0, horizon, dt)
        pos = {}
        for uid in press:
            row = by_id[uid]
            c, R, cw = ring(row)
            o = paths[uid]
            rel = tg - press[uid]
            ph0 = rng.uniform(0, 2 * math.pi)
            ang = ph0 + (-1 if cw else 1) * 18.0 / R * tg
            loit = np.stack([c[0] + R * np.cos(ang), c[1] + R * np.sin(ang)], 1)
            fl = np.stack([np.interp(rel, o["tg"], o["xy"][:, 0]), np.interp(rel, o["tg"], o["xy"][:, 1])], 1)
            xy = np.where((rel < 0)[:, None], loit, fl)
            z = np.where(rel < 0, row["loiter"]["alt"], np.interp(rel, o["tg"], o["zs"]))
            gone = rel > o["t_end"]  # on the ground
            pos[uid] = (xy, z, gone)
        ids = list(pos)
        for i in range(len(ids)):
            for j in range(i + 1, len(ids)):
                xa, za, ga = pos[ids[i]]
                xb, zb, gb = pos[ids[j]]
                live = ~(ga | gb)
                dh = np.linalg.norm(xa - xb, axis=1)
                dz = np.abs(za - zb)
                m = np.maximum(dh / 100.0, dz / 30.0)[live]
                if len(m):
                    worst = min(worst, float(m.min()))
    assert worst >= 1.0, worst


def test_single_uav():
    _, _, r = plan(1)
    assert r["ok"], r["reasons"]
    u = r["summary"]["uavs"][0]
    assert u["gap_s"] == 0 and u["safe_arcs"] == [{"from": 0.0, "to": 360.0}]


def test_calm_uses_the_takeoff_heading_with_a_warning():
    _, _, r = plan(2, heading=90.0)
    assert r["ok"], r["reasons"]
    assert r["summary"]["final_heading_deg"] == 90
    assert any("No usable wind" in w for w in r["warnings"])
    assert any("calm" in w for w in r["warnings"])


def test_manual_heading():
    _, _, r = plan(2, heading_mode="manual", heading_deg=270)
    assert r["ok"], r["reasons"]
    assert r["summary"]["final_heading_deg"] == 270


def test_manual_heading_off_wind_warns():
    _, _, r = plan(2, wind=6.0, wind_dir=0.0, heading_mode="manual", heading_deg=180)
    assert r["ok"], r["reasons"]
    assert any("off into-wind" in w for w in r["warnings"])


def test_too_windy_for_vtol():
    snaps = fleet(2, wind=6.0)
    _, rows = auto_rows(snaps)
    for sn in snaps:
        sn["wind_speed"] = 14.0
    r = lp.plan_landing(rows, snaps, {})
    assert not r["ok"] and "VTOL" in r["reasons"][0]


def test_loiter_below_final_altitude_refused():
    _, rows, _ = plan(2)
    rows[0]["loiter"]["alt"] = 30.0
    r = lp.plan_landing(rows, [], {"final_alt": 40})
    assert not r["ok"] and "below" in r["reasons"][0]


@pytest.mark.parametrize("bad", [{"final_len_m": 200}, {"final_alt": 5}, {"heading_mode": "x"},
                                 {"wp_radius_m": "abc"}])
def test_bad_settings_refused(bad):
    _, rows, _ = plan(2)
    r = lp.plan_landing(rows, [], bad)
    assert not r["ok"]


def test_bad_inputs_refused():
    assert not lp.plan_landing([], [], {})["ok"]
    _, rows, _ = plan(2)
    assert not lp.plan_landing([rows[0], dict(rows[0])], [], {})["ok"]
    broken = [dict(rows[0], loiter={"lat": 0, "lon": 0, "radius": 300, "alt": 100})]
    assert not lp.plan_landing(broken, [], {})["ok"]


def test_lane_spacing_is_never_below_the_minimum():
    _, _, r = plan(2, wind=6.0, lane_spacing_m=80)
    assert r["ok"], r["reasons"]
    assert r["summary"]["lane_spacing_m"] >= 140
    assert any("Lane spacing raised" in w for w in r["warnings"])
