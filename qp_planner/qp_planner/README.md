# qp_planner: conflict-free mission planning for 3–10 ArduPilot QuadPlanes

This is the planning logic to drop into a ground-control station (GCS). You give it a launch point, one loiter target per UAV and the wind. It returns one ArduPilot mission per UAV: VTOL takeoff, into-wind transition, route and unlimited loiter. Within the uncertainty buffers, no two tracks cross or come closer than the horizontal minimum at any altitude. If a configuration can't meet that, it returns `ok: false` with the reasons and no missions.

## Files

| File | Use |
|---|---|
| `qp_core.py` | **The module to integrate.** No-crossing planner, exact WGS-84 conversion, MAVLink mission items, JSON interface. Needs numpy and scipy. |
| `mavlink_upload.py` | Uploads the missions to vehicles with the MAVLink mission protocol, then reads each one back to verify it. Needs pymavlink. |
| `test_core.py` | Tests for conventions, precision and regression against the verified plan. Run it after any change or port. |
| `example_request.json` / `example_response.json` | 10 UAVs, 18 m/s airframe, 30° roll limit, 300 m loiter, wind 11 m/s from 320°. |
| `reference/` | The full research code: layered mode, Monte Carlo, SITL fleet harness, analysis. **Not needed in a GCS.** |

## Quick start

```bash
pip install numpy scipy            # + pymavlink for uploading, pyproj optional for one test
python test_core.py                # expect 16/16 passed
python qp_core.py example_request.json > response.json
python mavlink_upload.py response.json tcp:127.0.0.1:5760 tcp:127.0.0.1:5770   # one connection per UAV
```

From Python:

```python
import qp_core
response = qp_core.plan_from_json(request_dict)
```

## Request

```json
{
  "launch":  {"lat": -35.363261, "lon": 149.165230, "alt_amsl": 584},
  "targets": [{"lat": -35.32178, "lon": 149.16523}, "... one per UAV, 3-10 ..."],
  "wind":    {"speed": 11, "from_deg": 320, "gust": 14},
  "params":  {"Va_cruise": 18, "Va_loiter": 18, "phi_nav_max_deg": 30, "phi_loiter_max_deg": 20,
              "R_nom": 300, "R_max": 300, "h_min": 300, "h_max": 480},
  "takeoff_alt": 35,
  "cruise_alt": null
}
```

- **`launch`** is the local origin. The pads are laid out around it. `alt_amsl` is the field elevation; it sets the radius ArduPilot will actually fly, since it widens loiters for air density.
- **`wind.from_deg`** is where the wind comes **from**, in degrees true. This is the same convention as the MAVLink `WIND` message. `gust` is optional.
- **`params`** overrides any field of `Params` (see the top of `qp_core.py`). Set `Va_cruise` to your `AIRSPEED_CRUISE` and `phi_nav_max_deg` to your `ROLL_LIMIT_DEG`. `phi_loiter_max_deg` is the loiter bank limit; 20° keeps 10° in reserve.
- **`takeoff_alt`** is the VTOL takeoff height.
- **`cruise_alt`** is `null` for the altitudes the planner assigns. Otherwise give one number, or a list with one altitude per UAV. Separation never depends on altitude in this module.

## Response

```json
{
  "ok": true, "reasons": [],
  "summary": {"worst_separation_index": 1.034, "track_crossings": 0, "closest_track_distance_m": 160.0,
              "pad_spacing_m": 160, "transition_heading_deg": 320, "turn_side": "right",
              "loiter_radius_cmd_m": 300, "all_loitering_by_s": 811},
  "uavs": [{"uid": 1, "target_index": 0, "alt_assigned": 350, "launch_time_s": 75,
            "loiter": {"radius_cmd": 300, "radius_flown_planned": 332.7, "direction": "CCW"},
            "mission_items": [{"seq": 0, "command": 16, "role": "home"},
                              {"seq": 1, "command": 84, "role": "vtol_takeoff", "alt": 35},
                              {"seq": 2, "command": 16, "role": "transition_point"},
                              "... route waypoints ...",
                              {"seq": 22, "command": 17, "param3": -300, "role": "loiter_unlim"}]}]
}
```

- **`uid`** is the pad number, counted along the cross-wind pad line. Place each vehicle on the pad given by its `home` item.
- **`target_index`** says which of your targets this UAV flies to.
- **`launch_time_s`** is the launch offset from the first launch.
- **Mission items** map directly to `MISSION_ITEM_INT`: `frame`, `command`, `param3` (loiter radius: + clockwise, − counter-clockwise), `lat`, `lon` and `alt` (relative to home, except item 0).
- **The transition point** sits directly upwind of the pad. Keep it: it makes the aircraft transition into the wind. In the SITL test, missions without it let the drones transition sideways.
- **Route waypoints** trace the validated path, turns included, within 2 m. Don't thin them out.

## GCS integration steps

1. **Collect the inputs.** Take the launch point and targets from the map. Take the wind from the vehicle's `WIND` message or a forecast. Read `AIRSPEED_CRUISE` and `ROLL_LIMIT_DEG` from the vehicles.
2. **Plan in a background worker.** `plan_from_json` takes about 1–40 s in Python for 3–10 UAVs.
3. **If `ok` is false,** show `reasons` to the operator and upload nothing.
4. **If `ok` is true,** upload each UAV's `mission_items`; `mavlink_upload.upload_mission` shows how. Show `summary` to the operator. Launch each UAV at `launch_time_s`.
5. **Re-plan before launch** whenever `needs_replan(old_wind, new_wind)` returns true or any parameter changes.

## Logic map (`qp_core.py`, top to bottom)

| Stage | Functions |
|---|---|
| 1 Feasibility gate | `feasibility` |
| 2 Loiter sizing | `loiter_commanded`, `loiter_geometry`, `ardupilot_loiter_radius` |
| 3 Pads, into-wind transition | `transition_profile`, `pad_layout` |
| 4–5 Loiter separation | `loiter_conflict_edges`, `nudge_centres` |
| 6 Nested departure, tangent loiter entry | `tangent_points`, `cs_path`, `build_path` |
| 7 Exact geometry checks | `strict_static_checks`, `polyline_distance`, `polyline_point_distance` |
| 8 4D check, launch sequencing | `trajectory`, `uncertainty`, `pair_margin`, `evaluate_4d`, `schedule_launches` |
| Entry point | `plan` (no-crossing planner) |
| Output | `mission_points`, `enu_to_geodetic`, `geodetic_to_enu`, `mission_items`, `export_qgc` |
| GCS interface | `plan_from_json`, `needs_replan` |

## Porting to C# (Mission Planner) or C++ (QGroundControl)

There are two ways to bring this into a GCS written in another language:

- **Run it as a local service.** The GCS sends the request JSON to `python qp_core.py` (or a small HTTP wrapper) and reads back the response.
- **Port the code.** Stages 1–8 are plain 2D geometry and numpy arrays. The only library call to replace is `scipy.spatial.cKDTree` in `polyline_distance`; at this fleet size a brute-force segment-pair loop works.

To validate a port, make `test_core.py` pass. Then compare `example_response.json` field by field: waypoint positions should agree to millimetres.

## Conventions (keep exactly)

- **Local frame:** east/north metres from the launch point. Conversion to and from WGS-84 is exact, via Earth-centred coordinates.
- **Angles:** compass angles are true north, measured clockwise.
- **Wind:** the direction is where it blows from.
- **Separation:** horizontal ≥ `Sh` (100 m) plus position buffers for every pair, at every 1 s interval, using the exact closest approach inside each interval. A loitering aircraft is treated as occupying its whole ring.

## Aircraft settings checked in SITL (ArduPlane 4.7.3)

- **`Q_ASSIST_SPEED`** must be below cruise. The SITL default is 18 m/s, which equals an 18 m/s cruise and keeps the VTOL motors assisting; 14 m/s was used in the test.
- **Loiter radius:** ArduPilot flies a commanded 300 m loiter at about 327–333 m at 900–1,060 m AMSL. Give `launch.alt_amsl` so the planner spaces loiters for the radius actually flown.
- **Flight result:** 10 UAVs at 18 m/s with a 30° roll limit, in 11 m/s wind and all launched together. The closest two UAVs came to each other was 159.6 m. There were 0 crossings, and tracks stayed within 8 m of the plan, apart from 17.5 m on the tightest turn.

## Limits

- This is strategic planning before launch. Re-planning around aircraft already airborne is not included.
- Terrain is assumed flat, and there are no obstacle polygons. Endurance and link range are not checked.
- Separation minima and uncertainty budgets are example values. Use your own figures from your regulator and flight logs.
- Validate in SITL before any live flight.
