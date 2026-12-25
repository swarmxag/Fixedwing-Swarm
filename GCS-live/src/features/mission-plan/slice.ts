/**
 * @file Plan Mission panel state: the plan being edited (one common plan for
 * all UAVs, or one plan per UAV) and the toolbar defaults. Nothing here talks
 * to the server; the panel sends the plan when the operator writes it.
 */

import { createSlice, type PayloadAction } from '@reduxjs/toolkit';

export type PlanItem = {
  id: string;
  command: string;
  lat: number;
  lon: number;
  alt: number;
  frame: 'relative' | 'absolute' | 'terrain';
  p1: number;
  p2: number;
  p3: number;
  p4: number;
};

export type PlanSettings = {
  /** Acceptance radius given to new WAYPOINT items (param 2), m */
  wpRadius: number;
  /** Radius given to new loiter items (param 3), m; negative = anticlockwise */
  loiterRadius: number;
  /** Altitude of new items, m */
  defaultAlt: number;
  /** Frame of new items */
  frame: PlanItem['frame'];
  /** Common plan: each further UAV flies this many metres higher */
  heightStep: number;
  /**
   * Low-altitude warning, m (Mission Planner's "Alt Warn"): waypoints and
   * loiters below it are flagged. A warning only; 0 = off.
   */
  altWarn: number;
};

/**
 * A plan made by the server's auto planner ("Same plan for all UAVs" panel):
 * one 3-item plan per selected UAV (VTOL takeoff where it is parked, a
 * waypoint ahead, an unlimited loiter on its own ring), plus the planner's
 * summary (launch order and delays, wind used, separation).
 *
 * Kept apart from `common` and `byUav`, which it never changes. Not
 * persisted: it depends on where the UAVs were parked when it was made.
 */
export type AutoPlan = {
  uavIds: string[];
  byUav: Record<string, PlanItem[]>;
  summary: Record<string, unknown>;
  warnings: string[];
  /** When it was generated, ms */
  createdAt: number;
  /**
   * The landing planner's result, once "Landing" was generated: its items
   * are appended to each UAV's plan in `byUav` (items 4-8), this holds the
   * order, gaps and safe arcs. Absent without a landing.
   */
  landing?: {
    summary: Record<string, unknown>;
    warnings: string[];
    createdAt: number;
  };
  /** When "Land" was confirmed for each UAV, ms (the next UAV's gap counts from it) */
  landPressedAt?: Record<string, number>;
  /** UAV whose auto plan the table and the map edit; absent = view all */
  editUavId?: string;
  /**
   * When each UAV's auto plan was last changed by hand, ms. A change after
   * `createdAt` (or after `landing.createdAt`) is not covered by the
   * planner's separation check.
   */
  editedAt?: Record<string, number>;
};

/** Items of the auto plan before the landing: takeoff, waypoint, loiter. */
export const AUTO_PLAN_ITEMS = 3;

/** Index of the landing's DO_LAND_START in a UAV's auto plan, or -1. */
export const landingStartIndex = (items: PlanItem[]): number =>
  items.findIndex((item) => item.command === 'DO_LAND_START');

/** A UAV's auto plan without its landing (all of it when there is none). */
const withoutLanding = (auto: AutoPlan, items: PlanItem[]): PlanItem[] => {
  const at = auto.landing ? landingStartIndex(items) : -1;
  return at < 0 ? items : items.slice(0, at);
};

export type MissionPlanSliceState = {
  /** 'auto': uploaded to the flight controller; 'guided': stepped by the GCS */
  missionType: 'auto' | 'guided';
  /** 'common': one plan for every UAV; 'individual': one plan per UAV */
  scope: 'common' | 'individual';
  common: PlanItem[];
  byUav: Record<string, PlanItem[]>;
  /**
   * When each per-UAV plan was last changed, as a timestamp in ms.
   *
   * This slice is persisted, so `byUav` survives a restart of the GCS and a
   * plan built in an earlier session still counts as a write target. The panel
   * compares these against the time it was loaded so it can mark those plans
   * in the write dialog instead of sending them unannounced.
   */
  updatedAt: Record<string, number>;
  /** UAV whose plan is shown in 'individual' scope */
  editUavId: string | null;
  /**
   * 'individual' scope: UAVs whose plans are NOT drawn on the map while
   * another UAV's plan is edited. Hidden rather than shown, so every plan is
   * on the map by default and a new UAV's plan appears without asking. The
   * plan being edited is always drawn.
   */
  hiddenPlans: string[];
  settings: PlanSettings;
  /** Map clicks add items while true */
  addOnMap: boolean;
  selectedIndex: number | null;
  /** 'common' scope: the active auto plan, or null (see AutoPlan) */
  autoPlan: AutoPlan | null;
};

const initialState: MissionPlanSliceState = {
  missionType: 'auto',
  scope: 'common',
  common: [],
  byUav: {},
  updatedAt: {},
  editUavId: null,
  hiddenPlans: [],
  settings: {
    wpRadius: 90,
    loiterRadius: 60,
    defaultAlt: 100,
    frame: 'relative',
    heightStep: 20,
    altWarn: 0,
  },
  addOnMap: false,
  selectedIndex: null,
  autoPlan: null,
};

let nextId = 1;
const newId = () => `wp${Date.now().toString(36)}${(nextId++).toString(36)}`;

/** Commands whose param 3 is a loiter radius (negative = anticlockwise). */
export const LOITER_RADIUS_COMMANDS = new Set([
  'LOITER_UNLIM',
  'LOITER_TIME',
  'LOITER_TURNS',
]);

/** A new item with the toolbar defaults for its command. */
export const makeItem = (
  settings: PlanSettings,
  command: string,
  lat: number,
  lon: number
): PlanItem => ({
  id: newId(),
  command,
  lat,
  lon,
  alt: settings.defaultAlt,
  frame: settings.frame,
  p1: 0,
  p2: command === 'WAYPOINT' ? settings.wpRadius : 0,
  p3: LOITER_RADIUS_COMMANDS.has(command) ? settings.loiterRadius : 0,
  p4: 0,
});

/**
 * Records that the operator has just worked on this UAV's plan in this
 * session. A state persisted before this field existed has no map at all, so
 * it is created on first use rather than assumed.
 */
const touch = (state: MissionPlanSliceState, uavId: string) => {
  state.updatedAt ??= {};
  state.updatedAt[uavId] = Date.now();
};

/** The list the panel is editing right now (draft-safe). */
const current = (state: MissionPlanSliceState): PlanItem[] | null => {
  if (state.scope === 'common') {
    // With an auto plan: the auto plan of the UAV picked for editing (none
    // picked = nothing is edited). The common plan is kept, unchanged.
    const auto = state.autoPlan;
    if (auto) {
      const id = auto.editUavId;
      const list = id === undefined ? undefined : auto.byUav[id];
      if (id === undefined || !list) {
        return null;
      }

      auto.editedAt = { ...auto.editedAt, [id]: Date.now() };
      return list;
    }

    return state.common;
  }

  if (state.editUavId === null) {
    return null;
  }

  const list = state.byUav[state.editUavId] ?? [];
  state.byUav[state.editUavId] = list;
  touch(state, state.editUavId);
  return list;
};

const { actions, reducer } = createSlice({
  name: 'missionPlan',
  initialState,
  reducers: {
    setMissionType(state, action: PayloadAction<'auto' | 'guided'>) {
      // Map clicks must never land in the other plan unnoticed.
      if (state.missionType !== action.payload) {
        state.addOnMap = false;
      }

      state.missionType = action.payload;
    },
    setScope(state, action: PayloadAction<'common' | 'individual'>) {
      state.scope = action.payload;
      state.selectedIndex = null;
    },
    setEditUav(state, action: PayloadAction<string | null>) {
      state.editUavId = action.payload;
      state.selectedIndex = null;
    },
    /** Show or hide one UAV's plan on the map ('individual' scope). */
    togglePlanHidden(state, action: PayloadAction<string>) {
      const hidden = state.hiddenPlans ?? [];
      state.hiddenPlans = hidden.includes(action.payload)
        ? hidden.filter((id) => id !== action.payload)
        : [...hidden, action.payload];
    },
    /** Replace the list of hidden plans ([] = show every plan). */
    setHiddenPlans(state, action: PayloadAction<string[]>) {
      state.hiddenPlans = [...action.payload];
    },
    setPlanSetting(
      state,
      action: PayloadAction<{ key: keyof PlanSettings; value: any }>
    ) {
      (state.settings as any)[action.payload.key] = action.payload.value;
    },
    setAddOnMap(state, action: PayloadAction<boolean>) {
      state.addOnMap = action.payload;
    },
    selectPlanItem(state, action: PayloadAction<number | null>) {
      state.selectedIndex = action.payload;
    },

    /** New item at a map position: after the selected row, else at the end.
     * The first item of an empty plan is a VTOL takeoff. */
    addPlanItemAt(state, action: PayloadAction<{ lat: number; lon: number }>) {
      const list = current(state);
      if (!list) {
        return;
      }

      const command = list.length === 0 ? 'VTOL_TAKEOFF' : 'WAYPOINT';
      // 7 decimals (about 1 cm): what MISSION_ITEM_INT carries anyway.
      const round7 = (value: number) => Math.round(value * 1e7) / 1e7;
      const item = makeItem(
        state.settings,
        command,
        round7(action.payload.lat),
        round7(action.payload.lon)
      );
      const at =
        state.selectedIndex === null ? list.length : state.selectedIndex + 1;
      list.splice(at, 0, item);
      state.selectedIndex = at;
    },

    /** "Add Below": copy of the row (or of the last row) right under it. */
    addPlanItemBelow(state, action: PayloadAction<number | null>) {
      const list = current(state);
      if (!list) {
        return;
      }

      const index = action.payload ?? list.length - 1;
      const base = list[index];
      const item = base
        ? { ...makeItem(state.settings, 'WAYPOINT', base.lat, base.lon), alt: base.alt, frame: base.frame }
        : makeItem(state.settings, 'VTOL_TAKEOFF', 0, 0);
      list.splice(index + 1, 0, item);
      state.selectedIndex = index + 1;
    },

    updatePlanItem(
      state,
      action: PayloadAction<{ index: number; changes: Partial<PlanItem> }>
    ) {
      const list = current(state);
      const item = list?.[action.payload.index];
      if (!item) {
        return;
      }

      const changes = { ...action.payload.changes };
      // A command change brings that command's default parameters with it:
      // a value that meant something else must not become the new command's
      // parameter (e.g. the WAYPOINT acceptance radius in param 2 would be
      // LOITER_TURNS "heading required"). Only a loiter radius carries over
      // from one loiter command to another.
      if (changes.command && changes.command !== item.command) {
        const defaults = makeItem(state.settings, changes.command, item.lat, item.lon);
        for (const p of ['p1', 'p2', 'p3', 'p4'] as const) {
          if (changes[p] === undefined) {
            changes[p] = defaults[p];
          }
        }

        if (
          LOITER_RADIUS_COMMANDS.has(changes.command) &&
          LOITER_RADIUS_COMMANDS.has(item.command) &&
          action.payload.changes.p3 === undefined &&
          item.p3
        ) {
          changes.p3 = item.p3;
        }
      }

      Object.assign(item, changes);
    },

    removePlanItem(state, action: PayloadAction<number>) {
      const list = current(state);
      if (!list) {
        return;
      }

      list.splice(action.payload, 1);
      state.selectedIndex = null;
    },

    movePlanItem(state, action: PayloadAction<{ index: number; by: -1 | 1 }>) {
      const list = current(state);
      const { index, by } = action.payload;
      if (!list || index + by < 0 || index + by >= list.length) {
        return;
      }

      const [item] = list.splice(index, 1);
      if (item) {
        list.splice(index + by, 0, item);
      }

      state.selectedIndex = index + by;
    },

    /**
     * Drop these UAVs' plans from the panel entirely.
     *
     * The write dialog offers this for plans left behind by an earlier
     * session: excluding one from a single write would otherwise leave it to
     * reappear as a target on every write that follows.
     */
    forgetUavPlans(state, action: PayloadAction<string[]>) {
      for (const uavId of action.payload) {
        delete state.byUav[uavId];
        state.hiddenPlans = (state.hiddenPlans ?? []).filter((id) => id !== uavId);
        if (state.updatedAt) {
          delete state.updatedAt[uavId];
        }

        if (state.editUavId === uavId) {
          state.editUavId = null;
          state.selectedIndex = null;
        }
      }
    },

    /**
     * Replace several UAVs' plans at once ("Read all plans").
     *
     * Each plan goes into its own UAV's slot, so the panel does not have to
     * step the dropdown through every UAV to store what was read. The plan
     * on screen is left alone unless the UAV being edited is among them.
     */
    replaceUavPlans(
      state,
      action: PayloadAction<Record<string, Array<Omit<PlanItem, 'id'>>>>
    ) {
      for (const [uavId, items] of Object.entries(action.payload)) {
        state.byUav[uavId] = items.map((item) => ({ ...item, id: newId() }));
        touch(state, uavId);
      }

      if (state.editUavId !== null && state.editUavId in action.payload) {
        state.selectedIndex = null;
      }
    },

    /** Replace the edited plan (file load, read from UAV, clear). */
    replacePlan(state, action: PayloadAction<Array<Omit<PlanItem, 'id'>>>) {
      const items = action.payload.map((item) => ({ ...item, id: newId() }));
      const auto = state.autoPlan;
      if (state.scope === 'common' && auto) {
        // Into the auto plan of the UAV being edited, never the hidden common plan
        const id = auto.editUavId;
        if (id !== undefined && auto.byUav[id]) {
          auto.byUav[id] = items;
          auto.editedAt = { ...auto.editedAt, [id]: Date.now() };
        }
      } else if (state.scope === 'common') {
        state.common = items;
      } else if (state.editUavId !== null) {
        state.byUav[state.editUavId] = items;
        touch(state, state.editUavId);
      }

      state.selectedIndex = null;
    },

    /** Store the auto planner's result ('common' scope). */
    setAutoPlan(
      state,
      action: PayloadAction<{
        uavIds: string[];
        plans: Record<string, Array<Omit<PlanItem, 'id'>>>;
        summary: Record<string, unknown>;
        warnings?: string[];
      }>
    ) {
      const { uavIds, plans, summary, warnings } = action.payload;
      state.autoPlan = {
        uavIds: [...uavIds],
        byUav: Object.fromEntries(
          Object.entries(plans).map(([uavId, items]) => [
            uavId,
            items.map((item) => ({ ...item, id: newId() })),
          ])
        ),
        summary,
        warnings: [...(warnings ?? [])],
        createdAt: Date.now(),
      };
      state.selectedIndex = null;
      state.addOnMap = false;
    },

    /** Pick the UAV whose auto plan is edited (undefined = view all). */
    setAutoEditUav(state, action: PayloadAction<string | undefined>) {
      if (state.autoPlan) {
        state.autoPlan.editUavId =
          action.payload !== undefined && state.autoPlan.byUav[action.payload]
            ? action.payload
            : undefined;
        state.selectedIndex = null;
        state.addOnMap = false;
      }
    },

    /** Drop the auto plan: the common table comes back as it was. */
    clearAutoPlan(state) {
      state.autoPlan = null;
      state.selectedIndex = null;
    },

    /**
     * Append the landing planner's items to each UAV's auto plan (replacing
     * an earlier landing: everything from its DO_LAND_START on).
     */
    setAutoLanding(
      state,
      action: PayloadAction<{
        plans: Record<string, Array<Omit<PlanItem, 'id'>>>;
        summary: Record<string, unknown>;
        warnings?: string[];
      }>
    ) {
      const auto = state.autoPlan;
      if (!auto) {
        return;
      }

      const { plans, summary, warnings } = action.payload;
      for (const [uavId, items] of Object.entries(plans)) {
        const base = withoutLanding(auto, auto.byUav[uavId] ?? []);
        auto.byUav[uavId] = [...base, ...items.map((item) => ({ ...item, id: newId() }))];
      }

      auto.landing = { summary, warnings: [...(warnings ?? [])], createdAt: Date.now() };
      auto.landPressedAt = {};
    },

    /** Remove the landing items (from each DO_LAND_START on). */
    clearAutoLanding(state) {
      const auto = state.autoPlan;
      if (!auto) {
        return;
      }

      for (const [uavId, items] of Object.entries(auto.byUav)) {
        auto.byUav[uavId] = withoutLanding(auto, items);
      }

      auto.landing = undefined;
      auto.landPressedAt = {};
    },

    /** "Land" was confirmed and accepted for this UAV, now. */
    markLandPressed(state, action: PayloadAction<string>) {
      if (state.autoPlan) {
        state.autoPlan.landPressedAt = {
          ...state.autoPlan.landPressedAt,
          [action.payload]: Date.now(),
        };
      }
    },
  },
});

export const {
  addPlanItemAt,
  addPlanItemBelow,
  clearAutoLanding,
  clearAutoPlan,
  forgetUavPlans,
  markLandPressed,
  movePlanItem,
  removePlanItem,
  replacePlan,
  replaceUavPlans,
  selectPlanItem,
  setAddOnMap,
  setAutoLanding,
  setAutoEditUav,
  setAutoPlan,
  setEditUav,
  setHiddenPlans,
  setMissionType,
  setPlanSetting,
  setScope,
  togglePlanHidden,
  updatePlanItem,
} = actions;

export default reducer;
