/**
 * @file Guided plan step types, the fields each one uses, the plan checks
 * (the same rules the server applies in Xag-Server guided_plan.py, shown
 * before Start), the conversion to what the server expects, and plan files.
 */

import { withoutTakeoffHeights } from './slice';

export const STEP_TYPES = [
  'TAKEOFF',
  'ALTITUDE',
  'WAYPOINT',
  'LOITER_UNLIM',
  'SEARCH',
  'SPLIT',
  'RTL',
];

/** Steps that fly the swarm somewhere (need the heights set first). */
const FLYING = new Set(['WAYPOINT', 'LOITER_UNLIM', 'SEARCH', 'SPLIT']);

/** Fields used by each step type ('position' = lat + lon). */
export const USES = {
  TAKEOFF: ['position', 'alt', 'alt_diff'],
  WAYPOINT: ['position'],
  LOITER_UNLIM: ['position', 'radius', 'direction'],
  SEARCH: ['position', 'coverage', 'gridspacing'],
  SPLIT: ['position', 'coverage', 'gridspacing', 'extraCenters'],
  ALTITUDE: ['mode', 'alt', 'alt_diff'],
  RTL: [],
};

export const uses = (step, field) => (USES[step.type] ?? []).includes(field);

/**
 * The settings shown for a step, in order (the panel draws one small
 * labelled input per entry). ALTITUDE "same" has no height step.
 */
export const stepFields = (step) => {
  switch (step.type) {
    case 'TAKEOFF':
      return [
        { key: 'alt', label: 'Alt', unit: 'm', width: 46 },
        { key: 'alt_diff', label: '+/UAV', unit: 'm', width: 40 },
      ];
    case 'ALTITUDE':
      return [
        { key: 'mode', label: '', options: [['different', 'Different'], ['same', 'Same']] },
        { key: 'alt', label: 'Alt', unit: 'm', width: 46 },
        ...(step.mode === 'same' ? [] : [{ key: 'alt_diff', label: '+/UAV', unit: 'm', width: 40 }]),
      ];
    case 'LOITER_UNLIM':
      return [
        { key: 'radius', label: 'Radius', unit: 'm', width: 46 },
        { key: 'direction', label: '', options: [['cw', 'CW'], ['ccw', 'CCW']] },
      ];
    case 'SEARCH':
      return [
        { key: 'coverage', label: 'Area', unit: 'm', width: 50 },
        { key: 'gridspacing', label: 'Grid', unit: 'm', width: 42 },
      ];
    case 'SPLIT':
      return [
        { key: 'coverage', label: 'Area', unit: 'm', width: 50 },
        { key: 'gridspacing', label: 'Grid', unit: 'm', width: 42 },
        { key: 'extraCenters', label: 'More centres', text: true, width: 130, placeholder: 'lat,lon; lat,lon' },
      ];
    default:
      return [];
  }
};

const isNumber = (v) => typeof v === 'number' && Number.isFinite(v);

export const hasStepPosition = (step) =>
  uses(step, 'position') &&
  isNumber(step.lat) &&
  isNumber(step.lon) &&
  (step.lat !== 0 || step.lon !== 0);

/** "lat,lon; lat,lon" -> [[lat, lon], ...]; throws on a bad entry. */
export const parseCenters = (text) =>
  String(text || '')
    .split(';')
    .map((s) => s.trim())
    .filter(Boolean)
    .map((pair) => {
      const [lat, lon] = pair.split(',').map((v) => Number.parseFloat(v));
      if (!Number.isFinite(lat) || !Number.isFinite(lon) || Math.abs(lat) > 90 || Math.abs(lon) > 180) {
        throw new Error(`"${pair}" is not "lat,lon"`);
      }

      return [lat, lon];
    });

/** Every map point a step flies to (geofence check / map). */
export const stepPoints = (step) => {
  if (!hasStepPosition(step)) {
    return [];
  }

  const points = [[step.lat, step.lon]];
  if (step.type === 'SPLIT') {
    try {
      points.push(...parseCenters(step.extraCenters));
    } catch {
      // reported by planProblems
    }
  }

  return points;
};

/** The swarm program reads heights, grid and area as whole metres. */
const wholeText = (what) => `${what} must be a whole number of metres`;

/**
 * Everything the server would refuse, as [{ index, text }] worded for the operator.
 * Empty list = the plan can be started (the server checks again).
 */
export const planProblems = (steps) => {
  const problems = [];
  let takeoff = false;
  let altitude = false;
  let reportedAltitude = false;

  steps.forEach((step, i) => {
    const at = `Step ${i + 1} (${step.type})`;
    const need = (ok, text) => !ok && problems.push({ index: i, text: `${at}: ${text}` });

    need(step.type !== 'TAKEOFF' || i === 0, 'TAKEOFF can only be the first step');
    need(step.type !== 'RTL' || i === steps.length - 1, 'RTL can only be the last step');
    if (uses(step, 'position')) {
      need(
        hasStepPosition(step) && Math.abs(step.lat) <= 90 && Math.abs(step.lon) <= 180,
        'no valid position — type it or click the map'
      );
    }

    switch (step.type) {
      case 'TAKEOFF':
        takeoff = true;
        need(isNumber(step.alt) && step.alt > 0, 'enter the takeoff height');
        need(isNumber(step.alt_diff) && step.alt_diff >= 0, 'enter the height step per UAV (0 or more)');
        break;
      case 'ALTITUDE':
        altitude = true;
        need(isNumber(step.alt) && step.alt > 0, 'enter the height');
        need(!isNumber(step.alt) || Number.isInteger(step.alt), wholeText('height'));
        if (step.mode !== 'same') {
          need(isNumber(step.alt_diff), 'enter the height step per UAV');
          need(!isNumber(step.alt_diff) || Number.isInteger(step.alt_diff), wholeText('height step'));
        }

        break;
      case 'LOITER_UNLIM':
        need(isNumber(step.radius) && step.radius > 0, 'radius must be more than 0');
        break;
      case 'SEARCH':
      case 'SPLIT':
        need(isNumber(step.coverage) && step.coverage > 0, 'area must be more than 0');
        need(isNumber(step.gridspacing) && step.gridspacing > 0, 'grid must be more than 0');
        need(!isNumber(step.coverage) || Number.isInteger(step.coverage), wholeText('area'));
        need(!isNumber(step.gridspacing) || Number.isInteger(step.gridspacing), wholeText('grid'));
        if (step.type === 'SPLIT') {
          try {
            parseCenters(step.extraCenters);
          } catch (error) {
            problems.push({ index: i, text: `${at}: more centres: ${error.message}` });
          }
        }

        break;
      default:
        break;
    }

    if (FLYING.has(step.type) && takeoff && !altitude && !reportedAltitude) {
      reportedAltitude = true;
      problems.push({ index: i, text: `${at}: add an ALTITUDE step between TAKEOFF and this step (select TAKEOFF → Add below)` });
    }
  });

  return problems;
};

/** Items for X-GUIDED-PLAN "start" (check planProblems first). */
export const toServerItems = (steps) =>
  steps.map((step) => {
    const item = { type: step.type };
    if (uses(step, 'position')) {
      item.lat = step.lat;
      item.lon = step.lon;
    }

    for (const key of ['alt', 'alt_diff', 'mode', 'radius', 'direction', 'coverage', 'gridspacing']) {
      if (uses(step, key)) {
        item[key] = step[key];
      }
    }

    if (step.type === 'SPLIT') {
      item.centers = [[step.lat, step.lon], ...parseCenters(step.extraCenters)];
    }

    return item;
  });

/**
 * What the UAVs would fly, as a string to compare a started plan with the one
 * in the editor. TAKEOFF heights are left out: they are cleared on every GCS
 * restart, which is not a change of the flown plan.
 */
export const planFingerprint = (items) =>
  JSON.stringify(
    items.map((item) => (item.type === 'TAKEOFF' ? { ...item, alt: undefined, alt_diff: undefined } : item))
  );

/** planFingerprint of the steps in the editor (a bad SPLIT entry is a change too). */
export const stepsFingerprint = (steps) => {
  try {
    return planFingerprint(toServerItems(steps));
  } catch {
    return 'invalid';
  }
};

// --- plan files ---------------------------------------------------------------

const FILE_KIND = 'xag-guided-plan';
const STEP_KEYS = ['type', 'lat', 'lon', 'alt', 'alt_diff', 'mode', 'radius', 'direction', 'coverage', 'gridspacing', 'extraCenters'];

/** JSON text of the plan; TAKEOFF heights are left out (entered each time). */
export const toPlanFile = (steps) =>
  JSON.stringify(
    {
      kind: FILE_KIND,
      version: 1,
      steps: withoutTakeoffHeights({ steps }).steps.map((step) =>
        Object.fromEntries(STEP_KEYS.map((k) => [k, step[k] ?? null]))
      ),
    },
    null,
    2
  );

/** Steps of a plan file; throws with a message for the operator. */
export const fromPlanFile = (text) => {
  let data;
  try {
    data = JSON.parse(text);
  } catch {
    throw new Error('not a guided plan file (not JSON)');
  }

  if (data?.kind !== FILE_KIND || !Array.isArray(data.steps)) {
    throw new Error('not a guided plan file');
  }

  const steps = data.steps.map((raw, i) => {
    if (!STEP_TYPES.includes(raw?.type)) {
      throw new Error(`step ${i + 1}: unknown step ${JSON.stringify(raw?.type)}`);
    }

    return Object.fromEntries(STEP_KEYS.filter((k) => k in raw).map((k) => [k, raw[k]]));
  });
  return withoutTakeoffHeights({ steps }).steps;
};
