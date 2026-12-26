"""Fly a UAV's lane path from the east end when the server says so.

Search, split and specific split all lay a UAV's strip out the same way: the
path starts at the WEST end of the south lane, heading east. The SERVER
decides, once, which UAVs should start from the east end instead (from their
live position and heading -- Xag-Server lane_entry.py), mirrors those UAVs in
the preview it sends to the GCS, and sends the same list with the command as
a ``;flip=[ids]`` suffix (utils.split_flip_suffix).

This side decides nothing: apply_lane_flips() mirrors exactly the listed
UAVs' freshly generated path files, east<->west (x -> 2*xc - x, xc = middle
of the first lane, rows 0 and 1 -- the same rule as the server). The same
lanes are then flown from the east end, the turnaround curves mirror with
them, and the path flown is the path the GCS shows. No list (an older
server): nothing is flipped, which also matches its preview.
"""

import csv

import locatePosition
from mission_paths import uav_path_csv, uav_path_kml

from medur_swarm import config, state


def read_rows(csv_path):
    """Path rows as lists [x, y, flag, ...] (x, y as float)."""
    rows = []
    with open(csv_path, newline="") as f:
        for row in csv.reader(f):
            if len(row) < 2:
                continue
            rows.append([float(row[0]), float(row[1])] + list(row[2:]))
    return rows


def mirror_rows(rows):
    """The same path mirrored east<->west about the middle of its first lane
    (rows 0 and 1). Rows keep their order and flags."""
    if len(rows) < 2:
        return [list(r) for r in rows]
    xc = (rows[0][0] + rows[1][0]) / 2.0
    return [[2.0 * xc - r[0], r[1]] + list(r[2:]) for r in rows]


def _write_rows(csv_path, rows):
    with open(csv_path, "w", newline="") as f:
        writer = csv.writer(f)
        for row in rows:
            writer.writerow(row)


def _write_kml(kml_path, rows):
    """Human-only KML, kept in step with the CSV (nothing reads it back)."""
    try:
        import simplekml

        kml = simplekml.Kml()
        line = kml.newlinestring()
        line.altitudemode = simplekml.AltitudeMode.clamptoground
        line.style.linestyle.color = simplekml.Color.blue
        line.style.linestyle.width = 2
        coords = []
        for r in rows:
            lat, lon = locatePosition.cartToGeo(
                state.origin, config.END_DISTANCE, [r[0] * 2, r[1] * 2]
            )
            coords.append((lon, lat))
        line.coords = coords
        for k, c in enumerate(coords[:-1]):
            kml.newpoint(name=str(k), coords=[c])
        kml.save(kml_path)
    except Exception as e:
        print("[lane-entry] KML not updated", kml_path, e)


def apply_lane_flips(uav_ids, flip_ids, what):
    """Mirror the path file of every UAV in uav_ids that the server listed in
    flip_ids. Call once, right after the generator wrote the files and before
    the fence check (mirroring twice would undo it)."""
    flips = {int(u) for u in (flip_ids or ())}
    for uav_id in uav_ids:
        if int(uav_id) not in flips:
            continue
        csv_path = uav_path_csv(uav_id)
        try:
            rows = read_rows(csv_path)
        except OSError as e:
            # The UAV then flies the west-end path while the GCS shows the
            # east end -- say so loudly.
            print(f"[lane-entry] UAV {uav_id}: path NOT flipped ({e}) -- GCS differs")
            continue
        new_rows = mirror_rows(rows)
        _write_rows(csv_path, new_rows)
        _write_kml(uav_path_kml(uav_id), new_rows)
        print(f"[lane-entry] UAV {uav_id}: {what} path starts at the east end (server)")
