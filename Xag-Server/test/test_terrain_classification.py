# """Per-cell RED/YELLOW classification, conservative terrain sampling and the
# terrain error buffer.

#     droneAMSL = homeTerrain + safetyAltitude,  M = safetyMargin
#     RED     cell >  droneAMSL
#     YELLOW  droneAMSL - M < cell <= droneAMSL
#     SAFE    cell <= droneAMSL - M
# """

# import numpy as np
# import pytest
# import shapely

# from flockwave.server import terrain_areas as ta
# from flockwave.server.ext import terrain as T

# from test_terrain_areas import grid_from_values, to_polygon  # noqa: E402

# HOME, ALTITUDE, MARGIN = 300.0, 100.0, 50.0
# DRONE_AMSL = HOME + ALTITUDE  # 400
# THRESHOLD = DRONE_AMSL - MARGIN  # 350


# @pytest.fixture(autouse=True)
# def _no_terrain_error_buffer(monkeypatch):
#     """Exact elevations unless a test sets the buffer itself."""
#     monkeypatch.setattr(T, "DEFAULT_TERRAIN_ERROR_BUFFER_M", 0.0)
#     monkeypatch.setattr(T, "configuration", None)


# # --- the classifier ----------------------------------------------------------------------


# @pytest.mark.parametrize(
#     "cell, expected",
#     [(420.0, "red"), (380.0, "yellow"), (340.0, "safe"), (400.0, "yellow"), (400.1, "red"), (350.0, "safe")],
# )
# def test_classify_cell_severity(cell, expected):
#     assert ta.classify_cell_severity(cell, HOME, ALTITUDE, MARGIN) == expected


# # --- one ridge, split into red and yellow areas ---------------------------------------------


# def ridge_index(tmp_path, ridge):
#     row = [100.0, 100.0] + list(ridge) + [100.0, 100.0]
#     flat = [100.0] * len(row)
#     index, grid, _ = grid_from_values(tmp_path, [flat, flat, row, flat, flat])
#     return index


# def test_a_connected_ridge_gives_a_red_top_and_yellow_flanks_not_one_red_area(tmp_path):
#     index = ridge_index(tmp_path, [360.0, 390.0, 410.0, 430.0, 395.0])
#     result = ta.build_unsafe_areas(index, THRESHOLD, "fp-test", drone_amsl=DRONE_AMSL)

#     summary = [(a["severity"], a["cellCount"], a["maxElevation"]) for a in result["areas"]]
#     assert summary == [("red", 2, 430.0), ("yellow", 2, 390.0), ("yellow", 1, 395.0)]
#     assert [a["id"] for a in result["areas"]] == [1, 2, 3]
#     assert (result["redCellCount"], result["yellowCellCount"], result["unsafeCellCount"]) == (2, 3, 5)
#     assert result["droneAMSL"] == DRONE_AMSL

#     red = to_polygon(result["areas"][0])
#     for yellow in result["areas"][1:]:
#         assert red.intersection(to_polygon(yellow)).area == pytest.approx(0.0, abs=1e-15)


# def test_every_cell_of_an_area_has_the_areas_severity(tmp_path):
#     index = ridge_index(tmp_path, [360.0, 390.0, 410.0, 430.0, 395.0, 351.0, 400.0, 401.0])
#     result = ta.build_unsafe_areas(index, THRESHOLD, "fp-test", drone_amsl=DRONE_AMSL)
#     hits, elevation = index.unsafe_cells(THRESHOLD)
#     rows, cols = np.divmod(hits, index.cols)
#     for area in result["areas"]:
#         shape = shapely.Polygon(
#             [(lo, la) for la, lo in area["polygon"]], [[(lo, la) for la, lo in h] for h in area["holes"]]
#         )
#         inside = shapely.contains_xy(shape, index.cell_lon(cols), index.cell_lat(rows))
#         assert inside.any()
#         for e in elevation[inside]:
#             assert ta.classify_cell_severity(e, HOME, ALTITUDE, MARGIN) == area["severity"]


# def test_grown_yellow_outlines_never_cover_red(tmp_path):
#     # Two parallel staircases (complex outlines -> outward simplification kicks in)
#     n = 16
#     width = n + 12
#     values = [[100.0] * width for _ in range(n + 4)]
#     for i in range(n):
#         for c in range(i + 2, i + 5):
#             values[i + 2][c] = 450.0  # red
#         for c in range(i + 5, i + 8):
#             values[i + 2][c] = 380.0  # yellow
#     index, _, _ = grid_from_values(tmp_path, values)
#     result = ta.build_unsafe_areas(index, THRESHOLD, "fp-test", tolerance_m=40.0, drone_amsl=DRONE_AMSL)
#     reds = [to_polygon(a) for a in result["areas"] if a["severity"] == "red"]
#     yellows = [to_polygon(a) for a in result["areas"] if a["severity"] == "yellow"]
#     assert reds and yellows
#     for r in reds:
#         for y in yellows:
#             assert r.intersection(y).area <= 1e-6 * y.area


# # --- terrain error buffer --------------------------------------------------------------------


# def test_error_buffer_setting(monkeypatch):
#     monkeypatch.setattr(T, "DEFAULT_TERRAIN_ERROR_BUFFER_M", 15.0)
#     for config, expected in [
#         (None, 15.0),
#         ({}, 15.0),
#         ({"terrain_error_buffer_m": 5}, 5.0),
#         ({"terrain_error_buffer_m": 0}, 0.0),
#         ({"terrain_error_buffer_m": -3}, 15.0),
#         ({"terrain_error_buffer_m": "x"}, 15.0),
#     ]:
#         monkeypatch.setattr(T, "configuration", config)
#         assert T._terrain_error_buffer_m() == expected, config


# def test_the_shipped_default_buffer_is_15_m():
#     import inspect

#     assert "DEFAULT_TERRAIN_ERROR_BUFFER_M = 15.0" in inspect.getsource(T)


# def test_error_buffer_is_added_to_every_cell_before_classification(tmp_path, monkeypatch):
#     monkeypatch.setattr(T, "configuration", {"terrain_error_buffer_m": 15})
#     index = ridge_index(tmp_path, [390.0, 340.0])  # +15 -> 405 (red), 355 (yellow)
#     assert index.error_buffer_m == 15.0
#     result = ta.build_unsafe_areas(index, THRESHOLD, "fp-test", drone_amsl=DRONE_AMSL)
#     assert [(a["severity"], a["maxElevation"]) for a in result["areas"]] == [("red", 405.0), ("yellow", 355.0)]
#     assert result["terrainErrorBuffer"] == 15.0


# # --- conservative SRTM sampling --------------------------------------------------------------


# def manager_with_tiles(tmp_path, tiles):
#     mgr = T.TerrainManager(tmp_path / "srtm")
#     mgr._tiles.update(tiles)  # in-memory tiles; nothing on disk

#     def no_download(lat, lon):
#         raise AssertionError("must not download")

#     mgr.download_tile = no_download
#     return mgr


# def flat_tile(value=100):
#     return np.full((3601, 3601), value, dtype=">i2")


# def set_pixel(tile, tile_lat, tile_lon, ay, bx, value):
#     tile[(tile_lat + 1) * 3600 - ay, bx - tile_lon * 3600] = value


# def test_get_elevation_uses_the_nearest_pixel_not_the_north_west_one(tmp_path):
#     tile = flat_tile(999)
#     ay, bx = round(30.5 * 3600), round(79.5 * 3600)
#     set_pixel(tile, 30, 79, ay, bx, 111)
#     mgr = manager_with_tiles(tmp_path, {(30, 79): tile})
#     # 0.3 arc-second north-west of the pixel: int() used to pick the pixel north-west of it
#     lat, lon = (ay + 0.3) / 3600, (bx - 0.3) / 3600
#     assert mgr.get_elevation(lat, lon) == 111.0
#     assert mgr.get_cached_elevation(lat, lon) == 111.0


# def test_a_narrow_peak_between_grid_points_is_caught_at_100_m_spacing(tmp_path):
#     polygon = [[30.5, 79.5], [30.5, 79.51], [30.509, 79.51], [30.509, 79.5]]
#     spacing = 100
#     dlat, dlon, rows, cols = T._grid_shape(30.5, 30.509, 79.5, 79.51, spacing)
#     # one 900 m pixel exactly half-way between grid rows 3/4 and columns 3/4
#     peak_lat, peak_lon = 30.509 - 3.5 * dlat, 79.5 + 3.5 * dlon
#     ay, bx = round(peak_lat * 3600), round(peak_lon * 3600)
#     tile = flat_tile(100)
#     set_pixel(tile, 30, 79, ay, bx, 900)
#     mgr = manager_with_tiles(tmp_path, {(30, 79): tile})

#     # a single point sample at every grid point misses it ...
#     point_samples = [
#         mgr.get_elevation(T._cell_lat(30.509, dlat, r), T._cell_lon(79.5, dlon, c))
#         for r in range(rows)
#         for c in range(cols)
#     ]
#     assert max(point_samples) == 100.0

#     # ... max-sampling over each cell's footprint catches it
#     grid = T._build_terrain_grid_sync(mgr, polygon, spacing)
#     assert grid["stats"]["max_elevation_m"] == 900.0
#     peaks = {(r, c) for r in range(rows) for c in range(cols) if grid["grid"][r][c] == 900.0}
#     assert peaks and peaks <= {(3, 3), (3, 4), (4, 3), (4, 4)}


# def test_max_sampling_crosses_tile_edges(tmp_path):
#     south, north = flat_tile(100), flat_tile(100)
#     set_pixel(north, 31, 79, 31 * 3600 + 1, round(79.5 * 3600), 700)  # first row north of 31N
#     mgr = manager_with_tiles(tmp_path, {(30, 79): south, (31, 79): north})
#     half = 50 / 111320.0
#     # a 100 m cell centred just south of 31N reaches across into the northern tile
#     value = mgr.get_cell_elevation(31.0 - 0.5 / 3600, 79.5, half, half, 100)
#     assert value == 700.0


# def test_fine_cells_are_bilinear_but_never_below_the_nearest_pixel(tmp_path):
#     tile = flat_tile(100)
#     ay, bx = round(30.5 * 3600), round(79.5 * 3600)
#     set_pixel(tile, 30, 79, ay, bx, 200)
#     mgr = manager_with_tiles(tmp_path, {(30, 79): tile})
#     half = 10 / 111320.0

#     # nearest pixel is the 200 m one; bilinear would be 156.25 -> the nearest wins
#     near = mgr.get_cell_elevation((ay + 0.25) / 3600, (bx + 0.25) / 3600, half, half, 20)
#     assert near == 200.0
#     # nearest pixel is a 100 m one; bilinear 106.25 is higher -> bilinear
#     far = mgr.get_cell_elevation((ay + 0.75) / 3600, (bx + 0.75) / 3600, half, half, 20)
#     assert far == pytest.approx(106.25)


# def test_without_a_tile_on_disk_cells_fall_back_to_a_point_sample(tmp_path):
#     class Fake(T.TerrainManager):
#         def get_elevation(self, latitude, longitude):
#             return 123.0

#     assert Fake(tmp_path / "srtm").get_cell_elevation(30.5, 79.5, 0.001, 0.001, 100) == 123.0


# # --- old caches are rebuilt -----------------------------------------------------------------


# def test_grid_version_was_bumped_so_old_caches_are_rejected(monkeypatch):
#     polygon = [[30.5, 79.5], [30.5, 79.51], [30.509, 79.51]]
#     assert T.TERRAIN_GRID_VERSION == 2
#     new = T.compute_origin_fingerprint(polygon, 20)
#     monkeypatch.setattr(T, "TERRAIN_GRID_VERSION", 1)
#     assert T.compute_origin_fingerprint(polygon, 20) != new


# # --- home terrain is raw, never max-sampled --------------------------------------------------


# def test_home_terrain_is_the_raw_pixel_not_the_conservative_grid_cell(tmp_path, monkeypatch):
#     tile = flat_tile(300)
#     ay, bx = round(30.5 * 3600), round(79.5 * 3600)
#     set_pixel(tile, 30, 79, ay + 1, bx, 380)  # a tree-top pixel next to the home
#     mgr = manager_with_tiles(tmp_path, {(30, 79): tile})
#     monkeypatch.setattr(T, "_terrain_manager", mgr)
#     grid = {"bounds": {"min_lat": 30.49, "max_lat": 30.51, "min_lon": 79.49, "max_lon": 79.51}, "spacing_m": 100}
#     _, _, rows, cols = T._grid_shape(30.49, 30.51, 79.49, 79.51, 100)
#     grid["grid"] = [[380.0] * cols for _ in range(rows)]  # max-sampled cells
#     assert T._raw_terrain_elevation(grid, ay / 3600, bx / 3600) == 300.0
