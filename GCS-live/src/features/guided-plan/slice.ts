/**
 * @file Guided plan being edited in the Plan Mission panel: an ordered list
 * of swarm steps (takeoff, waypoint, loiter, search, split, altitude, RTL)
 * that the swarm computer's plan runner plays one after another. Separate
 * from the AUTO mission plan (features/mission-plan).
 *
 * TAKEOFF heights are never given by default and never restored: like the
 * normal takeoff, the operator enters them (see withoutTakeoffHeights).
 */

import { createSlice, type PayloadAction } from '@reduxjs/toolkit';

export type GuidedStep = {
  id: string;
  type: string;
  lat: number | null;
  lon: number | null;
  /** TAKEOFF / ALTITUDE height, m (null = not entered) */
  alt: number | null;
  /** TAKEOFF / ALTITUDE "different": height step between UAVs, m */
  alt_diff: number | null;
  /** ALTITUDE: 'different' | 'same' */
  mode: string;
  /** LOITER_UNLIM radius, m */
  radius: number | null;
  /** LOITER_UNLIM: 'cw' | 'ccw' */
  direction: string;
  /** SEARCH / SPLIT area size and lane spacing, m */
  coverage: number | null;
  gridspacing: number | null;
  /** SPLIT: further centres "lat,lon; lat,lon" (the row's point is the first) */
  extraCenters: string;
};

export type GuidedPlanSliceState = {
  steps: GuidedStep[];
  selectedIndex: number | null;
  /** The plan last started from this GCS: server plan id + planFingerprint() */
  started: { planId: string; fingerprint: string } | null;
};

const initialState: GuidedPlanSliceState = { steps: [], selectedIndex: null, started: null };

let nextId = 1;
const newId = () => `gs${Date.now().toString(36)}${(nextId++).toString(36)}`;

/** 7 decimals: about 1 cm, the precision the swarm and the autopilot use. */
const round7 = (value: number) => Math.round(value * 1e7) / 1e7;

export const makeStep = (
  type: string,
  lat: number | null = 0,
  lon: number | null = 0,
  defaults: Partial<GuidedStep> = {}
): GuidedStep => ({
  id: newId(),
  type,
  lat,
  lon,
  alt: type === 'TAKEOFF' ? null : 100,
  alt_diff: type === 'TAKEOFF' ? null : 20,
  mode: 'different',
  radius: 250,
  direction: 'cw',
  coverage: 5000,
  gridspacing: 500,
  extraCenters: '',
  ...defaults,
});

/** The same steps with every TAKEOFF height blanked (persisted state, files). */
export const withoutTakeoffHeights = <T extends { steps?: Array<Partial<GuidedStep>> }>(
  state: T
): T =>
  state && Array.isArray(state.steps)
    ? {
        ...state,
        steps: state.steps.map((step) =>
          step.type === 'TAKEOFF' ? { ...step, alt: null, alt_diff: null } : step
        ),
      }
    : state;

/** Index new steps go to at most: never after a final RTL. */
const lastInsertIndex = (steps: GuidedStep[]) =>
  steps[steps.length - 1]?.type === 'RTL' ? steps.length - 1 : steps.length;

const { actions, reducer } = createSlice({
  name: 'guidedPlan',
  initialState,
  reducers: {
    /** Map click: TAKEOFF first, then waypoints, after the selected row. */
    addGuidedStepAt(state, action: PayloadAction<{ lat: number; lon: number }>) {
      const lat = round7(action.payload.lat);
      const lon = round7(action.payload.lon);
      const type = state.steps.length === 0 ? 'TAKEOFF' : 'WAYPOINT';
      const wanted = state.selectedIndex === null ? state.steps.length : state.selectedIndex + 1;
      const at = Math.min(wanted, lastInsertIndex(state.steps));
      state.steps.splice(at, 0, makeStep(type, lat, lon));
      state.selectedIndex = at;
    },

    /** "Add below": the step that usually comes next, right under the row. */
    addGuidedStepBelow(state, action: PayloadAction<number | null>) {
      const index = action.payload ?? state.steps.length - 1;
      const base = state.steps[index];
      let step: GuidedStep;
      if (!base) {
        step = makeStep('TAKEOFF');
      } else if (base.type === 'TAKEOFF') {
        // The server wants the swarm heights set before anything flies.
        step = makeStep('ALTITUDE', null, null, { alt: base.alt, alt_diff: base.alt_diff });
      } else {
        step = makeStep(base.type === 'RTL' || base.type === 'ALTITUDE' ? 'WAYPOINT' : base.type, base.lat, base.lon, {
          radius: base.radius,
          coverage: base.coverage,
          gridspacing: base.gridspacing,
        });
      }

      const at = Math.min(index + 1, lastInsertIndex(state.steps));
      state.steps.splice(at, 0, step);
      state.selectedIndex = at;
    },

    updateGuidedStep(state, action: PayloadAction<{ index: number; changes: Partial<GuidedStep> }>) {
      const step = state.steps[action.payload.index];
      if (!step) {
        return;
      }

      const changes = { ...action.payload.changes };
      // A step that becomes TAKEOFF does not inherit a height nobody entered.
      if (changes.type === 'TAKEOFF' && step.type !== 'TAKEOFF') {
        changes.alt = changes.alt ?? null;
        changes.alt_diff = changes.alt_diff ?? null;
      }

      Object.assign(step, changes);
    },

    removeGuidedStep(state, action: PayloadAction<number>) {
      state.steps.splice(action.payload, 1);
      state.selectedIndex = null;
    },

    moveGuidedStep(state, action: PayloadAction<{ index: number; by: -1 | 1 }>) {
      const { index, by } = action.payload;
      if (index + by < 0 || index + by >= state.steps.length) {
        return;
      }

      const [step] = state.steps.splice(index, 1);
      if (step) {
        state.steps.splice(index + by, 0, step);
      }

      state.selectedIndex = index + by;
    },

    selectGuidedStep(state, action: PayloadAction<number | null>) {
      state.selectedIndex = action.payload;
    },

    /** Start accepted by the server: remember what the UAVs now fly. */
    setStartedGuidedPlan(state, action: PayloadAction<{ planId: string; fingerprint: string } | null>) {
      state.started = action.payload;
    },

    /** Replace the whole plan (file load, clear). */
    replaceGuidedPlan(state, action: PayloadAction<Array<Partial<GuidedStep> & { type: string }>>) {
      state.steps = action.payload.map((s) => ({ ...makeStep(s.type), ...s, id: newId() }));
      state.selectedIndex = null;
    },
  },
});

export const {
  addGuidedStepAt,
  addGuidedStepBelow,
  moveGuidedStep,
  removeGuidedStep,
  replaceGuidedPlan,
  selectGuidedStep,
  setStartedGuidedPlan,
  updateGuidedStep,
} = actions;

export default reducer;
