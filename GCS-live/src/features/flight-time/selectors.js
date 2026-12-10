import { createSelector } from '@reduxjs/toolkit';

import { DEFAULT_THRESHOLDS } from './detector';

/**
 * Returns all the flight records, keyed by UAV ID.
 */
export const getFlightRecords = (state) => state.flightTime.byId;

/**
 * Returns the flight record of the UAV with the given ID, or `undefined` if we
 * have no information about its flights.
 */
export const getFlightRecordByUavId = (state, uavId) =>
  state.flightTime.byId[uavId];

/**
 * Returns the effective thresholds of the flight detection (user overrides
 * merged over the defaults).
 */
export const getFlightThresholds = createSelector(
  (state) => state.flightTime.thresholds,
  (overrides) => ({ ...DEFAULT_THRESHOLDS, ...overrides })
);
