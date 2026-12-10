/**
 * @file Pure functions that implement the "time in air" flight detection logic.
 *
 * Nothing in this file touches Redux, the DOM or the clock, so the logic can
 * be tested in isolation (see `detector.test.js`).
 *
 * The idea: every telemetry sample of a UAV is classified into one of three
 * signals (AIR / GROUND / UNKNOWN). A change between "airborne" and "landed" is
 * confirmed only after the same signal was seen continuously for a configurable
 * amount of time (hysteresis), so single noisy samples cannot start or stop the
 * timer. Missing telemetry never counts as a landing.
 */

/**
 * Numeric UAV status codes that we care about. These are copies of the values
 * in `~/flockwave/UAVErrorCode` (kept here so that this module has no imports).
 */
const CODE_ON_GROUND = 1;
const CODE_TAKEOFF = 5;
const CODE_LANDING = 6;
const CODE_LANDED = 7;
const CODE_MOTORS_RUNNING_WHILE_ON_GROUND = 8;

/** Codes that mean "the autopilot says that we are on the ground". */
const GROUND_CODES = new Set([
  CODE_ON_GROUND,
  CODE_LANDED,
  CODE_MOTORS_RUNNING_WHILE_ON_GROUND,
]);

/** Codes that mean "the autopilot says that we are in a flight phase". */
const AIR_CODES = new Set([CODE_TAKEOFF, CODE_LANDING]);

/**
 * Flight status of a single UAV.
 */
export const FlightStatus = {
  AIRBORNE: 'airborne',
  LANDED: 'landed',
  UNKNOWN: 'unknown',
};

/**
 * Classification of a single telemetry sample.
 */
export const Signal = {
  AIR: 'air',
  GROUND: 'ground',
  UNKNOWN: 'unknown',
};

/**
 * Default thresholds of the flight detection.
 */
export const DEFAULT_THRESHOLDS = {
  /** Altitude above home (m) at or above which a UAV is considered flying */
  takeoffAltitudeM: 5,

  /** Altitude above home (m) at or below which a UAV is considered landed */
  landedAltitudeM: 2,

  /** Airspeed (m/s) at or above which a UAV is considered to be flying */
  minAirspeedMps: 8,

  /** How long the AIR signal must be seen continuously to confirm takeoff */
  takeoffConfirmMs: 3000,

  /** How long the GROUND signal must be seen continuously to confirm landing */
  landingConfirmMs: 10000,

  /** At least this many samples are needed to confirm a state change */
  minConfirmSamples: 2,

  /**
   * If two consecutive samples are further apart than this, telemetry was
   * interrupted: pending confirmations are restarted and the timestamps of any
   * state change that follows are marked as estimated.
   */
  maxSampleGapMs: 10000,
};

const isNumber = (x) => typeof x === 'number' && Number.isFinite(x);

/**
 * Classifies a single telemetry sample.
 *
 * Signals in order of preference:
 *
 * 1. Autopilot status codes (TAKEOFF / LANDING => AIR; ON_GROUND / LANDED /
 *    MOTORS_RUNNING_WHILE_ON_GROUND => GROUND). The server derives these from
 *    the MAVLink HEARTBEAT, so the autopilot decides whether it is flying.
 * 2. Altitude above home with hysteresis (>= takeoff altitude => AIR,
 *    <= landed altitude => GROUND, in between => UNKNOWN).
 * 3. Airspeed. It is only supporting evidence, because the stored airspeed is
 *    not reset to zero by the client. It can (a) flag a contradiction with an
 *    "on ground" status code, (b) stand in for the altitude if the altitude
 *    is not known, and (c) block an altitude-only landing decision, as a UAV
 *    flying below its home altitude would otherwise look landed.
 *
 * Armed/disarmed state is deliberately not used on its own.
 *
 * @param {object} sample  the telemetry sample
 * @param {number[]} [sample.errors]  status codes reported by the UAV
 * @param {number} [sample.ahl]  altitude above home, in meters
 * @param {number} [sample.airspeed]  airspeed in m/s
 * @param {object} [thresholds]  thresholds, merged over the defaults
 * @returns {string} one of the values of `Signal`
 */
export function classifySample(sample, thresholds) {
  const th = { ...DEFAULT_THRESHOLDS, ...thresholds };
  const errors = Array.isArray(sample?.errors) ? sample.errors : [];
  const ahl = isNumber(sample?.ahl) ? sample.ahl : undefined;
  const airspeed = isNumber(sample?.airspeed) ? sample.airspeed : undefined;

  const altitudeSaysAir = ahl !== undefined && ahl >= th.takeoffAltitudeM;
  const altitudeSaysGround = ahl !== undefined && ahl <= th.landedAltitudeM;
  const airspeedSaysAir =
    airspeed !== undefined && airspeed >= th.minAirspeedMps;

  if (errors.some((code) => GROUND_CODES.has(code))) {
    // The autopilot says that it is on the ground. If the altitude and the
    // airspeed both disagree, we do not trust either source and do not change
    // anything.
    return altitudeSaysAir && airspeedSaysAir ? Signal.UNKNOWN : Signal.GROUND;
  }

  if (errors.some((code) => AIR_CODES.has(code))) {
    return Signal.AIR;
  }

  if (ahl !== undefined) {
    if (altitudeSaysAir) {
      return Signal.AIR;
    }

    if (altitudeSaysGround) {
      // A UAV flying below its home altitude has a small or negative AHL; do
      // not call that "landed" unless the airspeed agrees
      return airspeedSaysAir ? Signal.UNKNOWN : Signal.GROUND;
    }

    return Signal.UNKNOWN;
  }

  return airspeedSaysAir ? Signal.AIR : Signal.UNKNOWN;
}

/**
 * Creates an empty flight record for a UAV that we know nothing about.
 */
export const createEmptyEntry = () => ({
  status: FlightStatus.UNKNOWN,
  startedAt: undefined,
  endedAt: undefined,
  startEstimated: false,
  endEstimated: false,
  previousDurationMs: undefined,
  previousEstimated: false,
  lastSeenAt: undefined,
  lastAirborneAt: undefined,
});

/**
 * Adds a sample to the pending state change, or starts a new pending state
 * change if the signal changed or the telemetry was interrupted. `gapBefore`
 * remembers how long the silence was before the first sample of the run.
 */
function extendCandidate(candidate, { at, signal, gap }, th) {
  if (
    candidate &&
    candidate.signal === signal &&
    at - candidate.lastAt <= th.maxSampleGapMs
  ) {
    return { ...candidate, lastAt: at, count: candidate.count + 1 };
  }

  return { signal, startAt: at, lastAt: at, count: 1, gapBefore: gap };
}

/**
 * Returns whether a pending state change has been seen for long enough, with
 * enough samples, to be believed.
 */
function isConfirmed(candidate, confirmMs, th) {
  return (
    candidate.count >= th.minConfirmSamples &&
    candidate.lastAt - candidate.startAt >= confirmMs
  );
}

/**
 * Feeds a new telemetry sample of a single UAV to the detector.
 *
 * Does not modify its arguments.
 *
 * @param {object|undefined} entry  the persisted flight record of the UAV;
 *        `undefined` if there is none yet
 * @param {object|undefined} candidate  the pending (not yet confirmed) state
 *        change of the UAV; kept in memory by the caller
 * @param {object} sample  the new sample
 * @param {number} sample.at  timestamp of the sample, in milliseconds
 * @param {string} sample.signal  classification of the sample (see `Signal`)
 * @param {object} [thresholds]  thresholds, merged over the defaults
 * @returns {{entry: object, candidate: (object|undefined), changed: boolean}}
 *          the new flight record and candidate. `changed` is true if the
 *          status or the timestamps of the record changed; it is not set if
 *          only `lastSeenAt` / `lastAirborneAt` was refreshed.
 */
export function processSample(entry, candidate, sample, thresholds) {
  const th = { ...DEFAULT_THRESHOLDS, ...thresholds };
  const { at, signal } = sample;
  const current = entry ?? createEmptyEntry();
  const previousSeen = current.lastSeenAt;

  // Duplicate or out-of-order sample; ignore it
  if (isNumber(previousSeen) && at <= previousSeen) {
    return { entry: current, candidate, changed: false };
  }

  const gap = isNumber(previousSeen)
    ? at - previousSeen
    : Number.POSITIVE_INFINITY;
  let next = { ...current, lastSeenAt: at };

  if (signal === Signal.UNKNOWN) {
    // Neither confirms nor contradicts anything, but a long silence invalidates
    // a pending confirmation because we cannot tell what happened meanwhile
    return {
      entry: next,
      candidate: candidate && gap > th.maxSampleGapMs ? undefined : candidate,
      changed: false,
    };
  }

  candidate = extendCandidate(candidate, { at, signal, gap }, th);

  if (signal === Signal.AIR) {
    if (current.status === FlightStatus.AIRBORNE) {
      next.lastAirborneAt = at;
      return { entry: next, candidate, changed: false };
    }

    if (isConfirmed(candidate, th.takeoffConfirmMs, th)) {
      // Confirmed takeoff. The flight starts when we first saw the UAV in the
      // air, not when we gained confidence. If we did not have continuous
      // telemetry just before that, the real takeoff was possibly earlier.
      next = {
        ...next,
        status: FlightStatus.AIRBORNE,
        startedAt: candidate.startAt,
        endedAt: undefined,
        startEstimated: candidate.gapBefore > th.maxSampleGapMs,
        endEstimated: false,
        lastAirborneAt: at,
      };
      return { entry: next, candidate: undefined, changed: true };
    }

    return { entry: next, candidate, changed: false };
  }

  // signal === Signal.GROUND
  if (
    current.status === FlightStatus.AIRBORNE &&
    isConfirmed(candidate, th.landingConfirmMs, th)
  ) {
    // Confirmed landing. The flight ended when we first saw the UAV on the
    // ground. If there was a telemetry gap right before that, the real landing
    // happened somewhere in that gap and the end time is only an estimate.
    const endedAt = Math.max(candidate.startAt, current.startedAt ?? 0);
    const durationMs = Math.max(0, endedAt - (current.startedAt ?? endedAt));
    const endEstimated = candidate.gapBefore > th.maxSampleGapMs;
    next = {
      ...next,
      status: FlightStatus.LANDED,
      endedAt,
      endEstimated,
      previousDurationMs: durationMs,
      previousEstimated: Boolean(current.startEstimated) || endEstimated,
    };
    return { entry: next, candidate: undefined, changed: true };
  }

  return { entry: next, candidate, changed: false };
}

/**
 * Calculates what should be displayed for a flight record at the given time.
 *
 * The duration is always derived from timestamps (never from a counter), so it
 * does not drift and survives reloads.
 *
 * @param {object|undefined} entry  the flight record
 * @param {number} now  the current time in milliseconds (server time scale)
 * @param {boolean} live  whether we are currently receiving telemetry from the
 *        UAV; while a flight is in progress and telemetry is missing, the
 *        duration is only an estimate
 * @returns {{status: string, durationMs: (number|undefined),
 *          estimated: boolean}}
 */
export function getFlightDisplay(entry, now, live) {
  if (!entry || entry.status === FlightStatus.UNKNOWN) {
    return {
      status: FlightStatus.UNKNOWN,
      durationMs: undefined,
      estimated: false,
    };
  }

  if (entry.status === FlightStatus.AIRBORNE && isNumber(entry.startedAt)) {
    return {
      status: FlightStatus.AIRBORNE,
      durationMs: Math.max(0, now - entry.startedAt),
      estimated: Boolean(entry.startEstimated) || !live,
    };
  }

  if (entry.status === FlightStatus.LANDED) {
    const durationMs =
      isNumber(entry.startedAt) && isNumber(entry.endedAt)
        ? Math.max(0, entry.endedAt - entry.startedAt)
        : entry.previousDurationMs;
    return {
      status: FlightStatus.LANDED,
      durationMs,
      estimated: Boolean(entry.startEstimated) || Boolean(entry.endEstimated),
    };
  }

  return {
    status: FlightStatus.UNKNOWN,
    durationMs: undefined,
    estimated: false,
  };
}

/**
 * Formats a duration in milliseconds as HH:MM:SS. Hours are not capped at 99.
 * Returns `--:--:--` if the duration is not a valid number.
 *
 * @param {number|undefined} durationMs
 * @returns {string}
 */
export function formatDuration(durationMs) {
  if (!isNumber(durationMs) || durationMs < 0) {
    return '--:--:--';
  }

  const totalSeconds = Math.floor(durationMs / 1000);
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const seconds = totalSeconds % 60;
  const pad = (x) => String(x).padStart(2, '0');
  return `${pad(hours)}:${pad(minutes)}:${pad(seconds)}`;
}
