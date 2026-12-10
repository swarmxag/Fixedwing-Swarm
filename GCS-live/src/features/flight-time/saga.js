/**
 * @file Saga that feeds the telemetry of the UAVs to the flight detector and
 * stores the resulting "time in air" flight records in Redux.
 *
 * It listens to the same actions that the UAV synchronization saga dispatches
 * (`addUAVs` and `updateUAVs`), so there is no extra telemetry handler.
 */

import { put, select, take } from 'redux-saga/effects';

import { getRoundedClockSkewInMilliseconds } from '~/features/servers/selectors';
import { addUAVs, updateUAVs } from '~/features/uavs/slice';

import {
  classifySample,
  createEmptyEntry,
  FlightStatus,
  processSample,
} from './detector';
import { getFlightRecords, getFlightThresholds } from './selectors';
import { applyFlightUpdates, removeFlightRecords } from './slice';

/**
 * Records that were not updated for this long are dropped at startup; a flight
 * that long cannot be real and the UAV ID may belong to another airframe by now.
 */
const MAX_RECORD_AGE_MS = 24 * 3600 * 1000;

/**
 * While a UAV is airborne, the "last seen" timestamp of its record is written
 * to the store (and thus persisted) at most this often.
 */
const LAST_SEEN_PERSIST_INTERVAL_MS = 5000;

/**
 * Saga that updates the flight records.
 */
export default function* flightTimeSaga() {
  // Pending (unconfirmed) state changes by UAV ID. Kept in memory only; after a
  // reload the confirmation simply starts again.
  const candidates = new Map();

  // Timestamp of the most recent sample of each UAV, and the same value as it
  // was when the record was last written to the store.
  const lastSeen = new Map();
  const lastPersistedSeen = new Map();

  // Drop records that are too old to be meaningful
  {
    const records = yield select(getFlightRecords);
    const clockSkew = (yield select(getRoundedClockSkewInMilliseconds)) || 0;
    const now = Date.now() + clockSkew;
    const stale = Object.entries(records)
      .filter(
        ([, record]) =>
          typeof record.lastSeenAt !== 'number' ||
          now - record.lastSeenAt > MAX_RECORD_AGE_MS
      )
      .map(([uavId]) => uavId);
    if (stale.length > 0) {
      yield put(removeFlightRecords(stale));
    }
  }

  while (true) {
    const { payload } = yield take([addUAVs.type, updateUAVs.type]);
    const records = yield select(getFlightRecords);
    const thresholds = yield select(getFlightThresholds);
    const clockSkew = (yield select(getRoundedClockSkewInMilliseconds)) || 0;

    const updates = {};

    for (const [uavId, uav] of Object.entries(payload)) {
      // The timestamp of the sample is the one assigned by the server so that
      // all UAVs and all GCS instances agree on the same time scale
      const at =
        typeof uav.lastUpdated === 'number'
          ? uav.lastUpdated
          : Date.now() + clockSkew;

      const signal = classifySample(
        {
          errors: uav.errors,
          ahl: uav.position?.ahl,
          airspeed: uav.airspeed,
        },
        thresholds
      );

      // The stored record is not rewritten for every sample, so its
      // `lastSeenAt` may lag behind; the in-memory value is the accurate one
      const stored = records[uavId];
      const before = stored
        ? { ...stored, lastSeenAt: lastSeen.get(uavId) ?? stored.lastSeenAt }
        : { ...createEmptyEntry(), lastSeenAt: lastSeen.get(uavId) };
      const result = processSample(
        before,
        candidates.get(uavId),
        { at, signal },
        thresholds
      );

      if (result.candidate) {
        candidates.set(uavId, result.candidate);
      } else {
        candidates.delete(uavId);
      }

      lastSeen.set(uavId, result.entry.lastSeenAt);

      // Write to the store when the status or the timestamps changed, or, while
      // airborne, periodically so that "last seen" survives a reload
      const lastWritten =
        lastPersistedSeen.get(uavId) ?? stored?.lastSeenAt ?? 0;
      const refreshDue =
        result.entry.status === FlightStatus.AIRBORNE &&
        result.entry.lastSeenAt - lastWritten >= LAST_SEEN_PERSIST_INTERVAL_MS;

      if (result.changed || refreshDue || !stored) {
        updates[uavId] = result.entry;
        lastPersistedSeen.set(uavId, result.entry.lastSeenAt);
      }
    }

    if (Object.keys(updates).length > 0) {
      yield put(applyFlightUpdates(updates));
    }
  }
}
