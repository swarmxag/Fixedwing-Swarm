/**
 * @file Plan Mission helpers with no Redux / server dependency: leg geometry
 * (distance, azimuth, gradient), per-UAV plans from a common plan, the
 * geofence check and Mission Planner `.waypoints` files.
 */

/** Commands the panel offers, in dropdown order (Mission Planner names). */
export const COMMANDS = [
  'VTOL_TAKEOFF',
  'WAYPOINT',
  'LOITER_UNLIM',
  'LOITER_TIME',
  'LOITER_TURNS',
  'LOITER_TO_ALT',
  'RETURN_TO_LAUNCH',
  'DO_LAND_START',
  'LAND',
  'VTOL_LAND',
  'TAKEOFF',
  'DO_CHANGE_SPEED',
];

export const COMMAND_IDS = {
  WAYPOINT: 16,
  LOITER_UNLIM: 17,
  LOITER_TURNS: 18,
  LOITER_TIME: 19,
  RETURN_TO_LAUNCH: 20,
  LAND: 21,
  TAKEOFF: 22,
  LOITER_TO_ALT: 31,
  VTOL_TAKEOFF: 84,
  VTOL_LAND: 85,
  DO_CHANGE_SPEED: 178,
  DO_LAND_START: 189,
};
const COMMAND_NAMES = Object.fromEntries(
  Object.entries(COMMAND_IDS).map(([name, id]) => [id, name])
);

/** Column titles for params 1-4 of each command ('' = unused). */
export const PARAM_LABELS = {
  WAYPOINT: ['Delay s', 'Acc radius', 'Pass by', 'Yaw'],
  LOITER_UNLIM: ['', '', 'Radius (-=CCW)', 'Yaw'],
  LOITER_TIME: ['Time s', 'Heading req', 'Radius (-=CCW)', 'Xtrack'],
  LOITER_TURNS: ['Turns', 'Heading req', 'Radius (-=CCW)', 'Xtrack'],
  LOITER_TO_ALT: ['Heading req', 'Radius', '', 'Xtrack'],
  VTOL_TAKEOFF: ['', '', '', 'Yaw'],
  TAKEOFF: ['Pitch', '', '', 'Yaw'],
  LAND: ['Abort alt', '', '', 'Yaw'],
  VTOL_LAND: ['', '', 'Approach alt', 'Yaw'],
  RETURN_TO_LAUNCH: ['', '', '', ''],
  DO_LAND_START: ['', '', '', ''],
  DO_CHANGE_SPEED: ['Type (0=air)', 'Speed m/s', 'Throttle %', ''],
};

/** Commands without a map position. */
export const NO_POSITION = new Set(['RETURN_TO_LAUNCH', 'DO_CHANGE_SPEED']);
/** Commands that do not use the altitude column. */
export const NO_ALTITUDE = new Set([
  'RETURN_TO_LAUNCH',
  'DO_CHANGE_SPEED',
  'DO_LAND_START',
  'LAND',
  'VTOL_LAND',
]);

export const hasPosition = (item) =>
  !NO_POSITION.has(item.command) && (item.lat !== 0 || item.lon !== 0);

// --- geometry ---------------------------------------------------------------

const R = 6371008.8;
const rad = (d) => (d * Math.PI) / 180;
const deg = (r) => (r * 180) / Math.PI;

export const distanceM = (a, b) => {
  const p1 = rad(a.lat);
  const p2 = rad(b.lat);
  const h =
    Math.sin((p2 - p1) / 2) ** 2 +
    Math.cos(p1) * Math.cos(p2) * Math.sin(rad(b.lon - a.lon) / 2) ** 2;
  return 2 * R * Math.asin(Math.min(1, Math.sqrt(h)));
};

export const bearingDeg = (a, b) => {
  const p1 = rad(a.lat);
  const p2 = rad(b.lat);
  const dl = rad(b.lon - a.lon);
  const y = Math.sin(dl) * Math.cos(p2);
  const x = Math.cos(p1) * Math.sin(p2) - Math.sin(p1) * Math.cos(p2) * Math.cos(dl);
  return (deg(Math.atan2(y, x)) + 360) % 360;
};

/**
 * Per row: distance / azimuth from the previous positioned item, and the
 * climb gradient (%) and angle (deg) along that leg -- the Grad %, Angle,
 * Dist and AZ columns of Mission Planner. Null where not applicable.
 */
export const legInfo = (items) => {
  let prev = null;
  let total = 0;
  const rows = items.map((item) => {
    if (!hasPosition(item)) {
      return { dist: null, az: null, grad: null, angle: null };
    }

    if (!prev) {
      prev = item;
      return { dist: null, az: null, grad: null, angle: null };
    }

    const dist = distanceM(prev, item);
    const climb = NO_ALTITUDE.has(item.command) ? 0 : item.alt - prev.alt;
    const row = {
      dist,
      az: bearingDeg(prev, item),
      grad: dist > 0 ? (climb / dist) * 100 : null,
      angle: dist > 0 ? deg(Math.atan2(climb, dist)) : null,
    };
    total += dist;
    prev = item;
    return row;
  });
  return { rows, total };
};

// --- plans per UAV ----------------------------------------------------------

/**
 * What each UAV gets. Common plan: the same items, each further UAV (in
 * the given order) flying `heightStep` metres higher (AUTO missions are
 * separated vertically only). Individual: each UAV's own plan.
 *
 * Common scope with an active auto plan: each UAV's generated plan, as the
 * planner made it (its heights already include the step).
 */
export const plansForUavs = ({ scope, common, byUav, settings, autoPlan }, uavIds) => {
  const out = {};
  uavIds.forEach((uavId, index) => {
    if (scope === 'common' && autoPlan) {
      out[uavId] = autoPlan.byUav[uavId] ?? [];
    } else if (scope === 'common') {
      const step = index * (Number(settings.heightStep) || 0);
      out[uavId] = common.map((item) =>
        NO_ALTITUDE.has(item.command) ? item : { ...item, alt: item.alt + step }
      );
    } else {
      out[uavId] = byUav[uavId] ?? [];
    }
  });
  return out;
};

// --- per-UAV plan overview -----------------------------------------------------

/**
 * One colour per UAV for the per-UAV plan view (list swatch, map path). Same
 * palette and order as the per-UAV mission overlay (layers/mission-info.jsx)
 * and the goal preview, so a UAV reads as the same colour everywhere.
 */
export const PLAN_COLORS = [
  '#cd5c5c',
  '#ffa500',
  '#40e0d0',
  '#ff7f50',
  '#87cefa',
  '#da70d6',
  '#32cd32',
  '#6495ed',
  '#ff69b4',
  '#ba55d3',
];

const byNaturalOrder = (a, b) => a.localeCompare(b, undefined, { numeric: true });

/**
 * UAVs the per-UAV view lists and draws: exactly the UAVs in the UAV slice
 * (`state.uavs.order`). Once a UAV is removed from it, its plan is not shown
 * any more; the plan stays stored and comes back if the UAV reappears.
 */
export const planUavIds = (uavIds) => [...uavIds].sort(byNaturalOrder);

/**
 * Colour of a UAV's plan. Tied to the UAV id itself (UAV 1 -> first colour),
 * not to its place in the list, so it does not change when another UAV
 * connects or disconnects; ids that are not numbers fall back to the place
 * in `ids`.
 */
export const planColor = (uavId, ids = []) => {
  const n = Number(uavId);
  const index = Number.isInteger(n) && n > 0 ? n - 1 : Math.max(0, ids.indexOf(uavId));
  return PLAN_COLORS[index % PLAN_COLORS.length];
};

/** Short summary of a plan for the per-UAV list: items, length, altitudes. */
export const planSummary = (items) => {
  if (!items?.length) {
    return null;
  }

  const alts = items.filter((i) => !NO_ALTITUDE.has(i.command)).map((i) => Number(i.alt));
  return {
    count: items.length,
    lengthM: legInfo(items).total,
    minAlt: alts.length ? Math.min(...alts) : null,
    maxAlt: alts.length ? Math.max(...alts) : null,
  };
};

/** The plan without UI-only fields, as the server expects it. */
export const toServerPlan = (items) =>
  items.map(({ command, lat, lon, alt, frame, p1, p2, p3, p4 }) => ({
    command,
    lat: NO_POSITION.has(command) ? 0 : lat,
    lon: NO_POSITION.has(command) ? 0 : lon,
    alt,
    frame,
    p1,
    p2,
    p3,
    p4,
  }));

// --- geofence ---------------------------------------------------------------

/** Ray casting; `polygon` is a list of [lon, lat] points. */
export const pointInPolygon = (lon, lat, polygon) => {
  let inside = false;
  for (let i = 0, j = polygon.length - 1; i < polygon.length; j = i++) {
    const [xi, yi] = polygon[i];
    const [xj, yj] = polygon[j];
    if (yi > lat !== yj > lat && lon < ((xj - xi) * (lat - yi)) / (yj - yi) + xi) {
      inside = !inside;
    }
  }

  return inside;
};

/**
 * Geofence problems of a plan: positioned items outside the 'outer' fence
 * or inside an obstacle polygon (the same fence the Swarm panel's Set Origin
 * uses). Legs are sampled every 50 m too, so a leg that cuts a corner of the
 * fence is caught. Returns null when no outer fence is drawn.
 */
export const fenceProblems = (items, outer, obstacles = []) => {
  if (!outer || outer.length < 3) {
    return null;
  }

  const problems = [];
  const check = (lon, lat, label) => {
    if (!pointInPolygon(lon, lat, outer)) {
      problems.push(`${label} is outside the geofence`);
      return false;
    }

    if (obstacles.some((poly) => pointInPolygon(lon, lat, poly))) {
      problems.push(`${label} is inside an obstacle zone`);
      return false;
    }

    return true;
  };

  let prev = null;
  items.forEach((item, index) => {
    if (!hasPosition(item)) {
      return;
    }

    const label = `Item ${index + 1} (${item.command})`;
    if (check(item.lon, item.lat, label) && prev) {
      const dist = distanceM(prev, item);
      for (let d = 50; d < dist; d += 50) {
        const f = d / dist;
        const lat = prev.lat + f * (item.lat - prev.lat);
        const lon = prev.lon + f * (item.lon - prev.lon);
        if (!check(lon, lat, `The leg to item ${index + 1}`)) {
          break;
        }
      }
    }

    prev = item;
  });
  return problems;
};

// --- low altitude warning (Mission Planner "Alt Warn") ------------------------

/**
 * Commands checked against the low-altitude warning: the navigation commands
 * that hold an altitude, without takeoff, land and return to launch -- what
 * Mission Planner checks for its "Alt Warn" on Write. As there, the Alt
 * column is compared as it is, whatever its frame.
 */
const ALT_WARN_COMMANDS = new Set([
  'WAYPOINT',
  'LOITER_UNLIM',
  'LOITER_TURNS',
  'LOITER_TIME',
  'LOITER_TO_ALT',
]);

/** Numbers (1-based) of the items below `altWarn` m; none when it is 0 (off). */
export const lowAltItems = (items, altWarn) => {
  const limit = Number(altWarn) || 0;
  if (limit <= 0) {
    return [];
  }

  return items.flatMap((item, index) =>
    ALT_WARN_COMMANDS.has(item.command) && Number(item.alt) < limit ? [index + 1] : []
  );
};

// --- unsafe terrain areas ---------------------------------------------------

/** Ray casting on a ring of [lat, lon] points (the terrain areas' order). */
const inLatLonRing = (lat, lon, ring) => {
  let inside = false;
  for (let i = 0, j = ring.length - 1; i < ring.length; j = i++) {
    const [yi, xi] = ring[i];
    const [yj, xj] = ring[j];
    if (yi > lat !== yj > lat && lon < ((xj - xi) * (lat - yi)) / (yj - yi) + xi) {
      inside = !inside;
    }
  }

  return inside;
};

/**
 * Per item: the unsafe terrain area its position falls in, as the area's
 * severity ('red': terrain above the safety altitude, 'yellow': below it but
 * inside the safety margin), or null. Red wins where areas overlap. Uses the
 * red / yellow areas the server sends for the map (computed for the swarm's
 * safety altitude, not for each item's own altitude), so this is a warning
 * only: nothing is blocked by it.
 */
export const terrainFlags = (items, unsafeTerrain) => {
  const areas = unsafeTerrain?.areas ?? [];
  return items.map((item) => {
    if (areas.length === 0 || !hasPosition(item)) {
      return null;
    }

    let flag = null;
    for (const area of areas) {
      if (
        area.polygon?.length >= 3 &&
        inLatLonRing(item.lat, item.lon, area.polygon) &&
        !(area.holes ?? []).some((hole) => inLatLonRing(item.lat, item.lon, hole))
      ) {
        if (area.severity !== 'yellow') {
          return 'red'; // an area without a severity (older server) is red
        }

        flag = 'yellow';
      }
    }

    return flag;
  });
};

/** Operator text for a terrain flag. */
export const TERRAIN_FLAG_TEXT = {
  red: 'Inside a red terrain area: the terrain is higher than the safety altitude',
  yellow: 'Inside a yellow terrain area: the terrain is within the safety margin of the safety altitude',
};

// --- Mission Planner .waypoints files ----------------------------------------

const FRAME_IDS = { absolute: 0, relative: 3, terrain: 10 };
const FRAME_NAMES = { 0: 'absolute', 3: 'relative', 10: 'terrain', 5: 'absolute', 6: 'relative', 11: 'terrain' };

/** QGC WPL 110 text. Line 0 is home: the first positioned item, altitude 0. */
export const toWaypointsFile = (items) => {
  const home = items.find(hasPosition) ?? { lat: 0, lon: 0 };
  const line = (index, frame, command, p, lat, lon, alt) =>
    [index, 0, frame, command, ...p, lat.toFixed(8), lon.toFixed(8), alt.toFixed(6), 1].join('\t');
  const lines = ['QGC WPL 110', line(0, 0, 16, [0, 0, 0, 0], home.lat, home.lon, 0)];
  items.forEach((item, index) => {
    lines.push(
      line(
        index + 1,
        FRAME_IDS[item.frame] ?? 3,
        COMMAND_IDS[item.command],
        [item.p1, item.p2, item.p3, item.p4].map(Number),
        NO_POSITION.has(item.command) ? 0 : item.lat,
        NO_POSITION.has(item.command) ? 0 : item.lon,
        Number(item.alt) || 0
      )
    );
  });
  return lines.join('\r\n') + '\r\n';
};

/** Items of a QGC WPL 110 file (home line skipped). Throws on a bad file. */
export const fromWaypointsFile = (text) => {
  const lines = text.split(/\r?\n/).map((l) => l.trim()).filter(Boolean);
  if (!/^QGC WPL 1[01]0$/.test(lines[0] ?? '')) {
    throw new Error('not a Mission Planner .waypoints file (first line must be "QGC WPL 110")');
  }

  return lines.slice(1).flatMap((line, index) => {
    const f = line.split(/\s+/);
    if (f.length < 12) {
      throw new Error(`line ${index + 2}: expected 12 columns, found ${f.length}`);
    }

    const seq = Number(f[0]);
    if (seq === 0) {
      return []; // home
    }

    const command = COMMAND_NAMES[Number(f[3])];
    if (!command) {
      throw new Error(`line ${index + 2}: command ${f[3]} is not supported by this panel`);
    }

    const [p1, p2, p3, p4, lat, lon, alt] = f.slice(4, 11).map(Number);
    return [{
      command,
      frame: FRAME_NAMES[Number(f[2])] ?? 'relative',
      p1, p2, p3, p4, lat, lon, alt,
    }];
  });
};
