/**
 * @file Slice of the state object that stores the "time in air" flight records
 * of the UAVs.
 *
 * This slice is persisted (it is not on the blacklist in `store/index.js`),
 * which is what lets the timers survive a page reload or a restart of the GCS.
 * Records are keyed by UAV ID and are intentionally _not_ removed when a UAV
 * disappears from the UAV list: a UAV that comes back with the same ID gets
 * its own record back, and nobody else's.
 */

import { createSlice, type PayloadAction } from '@reduxjs/toolkit';

export type FlightStatusValue = 'airborne' | 'landed' | 'unknown';

/**
 * Persisted flight record of a single UAV. All timestamps are in milliseconds
 * on the server's clock (the same scale as `uav.lastUpdated`).
 */
export type FlightRecord = {
  status: FlightStatusValue;

  /** Timestamp of the start of the current or most recent flight */
  startedAt?: number;

  /** Timestamp of the end of the most recent flight; unset while airborne */
  endedAt?: number;

  /** True if we did not see the takeoff, so the flight may be longer */
  startEstimated?: boolean;

  /** True if the landing happened while we had no telemetry */
  endEstimated?: boolean;

  /** Duration of the last completed flight, in milliseconds */
  previousDurationMs?: number;

  /** True if the last completed flight had an estimated start or end */
  previousEstimated?: boolean;

  /** Timestamp of the last telemetry sample that we have seen */
  lastSeenAt?: number;

  /** Timestamp of the last sample that showed the UAV in the air */
  lastAirborneAt?: number;
};

export type FlightThresholds = {
  takeoffAltitudeM: number;
  landedAltitudeM: number;
  minAirspeedMps: number;
  takeoffConfirmMs: number;
  landingConfirmMs: number;
  minConfirmSamples: number;
  maxSampleGapMs: number;
};

type FlightTimeSliceState = {
  byId: Record<string, FlightRecord>;

  /** User overrides of the detection thresholds; merged over the defaults */
  thresholds: Partial<FlightThresholds>;
};

const initialState: FlightTimeSliceState = {
  byId: {},
  thresholds: {},
};

const { actions, reducer } = createSlice({
  name: 'flightTime',
  initialState,
  reducers: {
    /**
     * Replaces the records of the given UAVs. Records of other UAVs are left
     * untouched, so simultaneous takeoffs and landings of different UAVs
     * cannot interfere with each other.
     */
    applyFlightUpdates(
      state,
      action: PayloadAction<Record<string, FlightRecord>>
    ) {
      for (const [uavId, record] of Object.entries(action.payload)) {
        state.byId[uavId] = record;
      }
    },

    /**
     * Forgets the records of the given UAVs.
     */
    removeFlightRecords(state, action: PayloadAction<string[]>) {
      for (const uavId of action.payload) {
        delete state.byId[uavId];
      }
    },

    /**
     * Overrides some of the thresholds of the flight detection.
     */
    setFlightThresholds(
      state,
      action: PayloadAction<Partial<FlightThresholds>>
    ) {
      state.thresholds = { ...state.thresholds, ...action.payload };
    },
  },
});

export const { applyFlightUpdates, removeFlightRecords, setFlightThresholds } =
  actions;

export default reducer;
