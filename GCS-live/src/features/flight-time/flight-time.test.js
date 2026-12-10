/**
 * @file Tests for the "time in air" feature.
 *
 * The project has no test runner of its own, so this file uses the one built
 * into Node.js and a tiny module loader that transpiles the sources on the fly.
 *
 * Run from the `GCS-live` folder with:
 *
 *     node --test src/features/flight-time/
 *
 * The first half tests the pure detector; the second half runs the real saga
 * and slice against a real Redux store, including simulated page reloads (the
 * state is serialized to JSON and restored into a brand new store, exactly
 * like `redux-persist` does).
 */

const assert = require('node:assert/strict');
const fs = require('node:fs');
const Module = require('node:module');
const path = require('node:path');
const { describe, it } = require('node:test');

const babel = require('@babel/core');
const ts = require('typescript');

const SRC = path.resolve(__dirname, '..', '..');

// Stand-ins for modules that would drag half of the application in
const { createAction } = require('@reduxjs/toolkit');

const stubs = {
  '~/features/servers/selectors': {
    getRoundedClockSkewInMilliseconds: () => 0,
  },
  '~/features/uavs/slice': {
    addUAVs: createAction('uavs/addUAVs'),
    updateUAVs: createAction('uavs/updateUAVs'),
  },
};

const originalResolve = Module._resolveFilename;
Module._resolveFilename = function (request, ...rest) {
  if (stubs[request]) {
    return request;
  }

  if (request.startsWith('~/')) {
    request = path.join(SRC, request.slice(2));
  }

  return originalResolve.call(this, request, ...rest);
};

const originalLoad = Module._load;
Module._load = function (request, ...rest) {
  return stubs[request] || originalLoad.call(this, request, ...rest);
};

Module._extensions['.ts'] = function (module, filename) {
  const { outputText } = ts.transpileModule(fs.readFileSync(filename, 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: 'ES2020' },
  });
  module._compile(outputText, filename);
};

const originalJs = Module._extensions['.js'];
Module._extensions['.js'] = function (module, filename) {
  if (!filename.startsWith(__dirname) || filename === __filename) {
    return originalJs(module, filename);
  }

  const { code } = babel.transformSync(fs.readFileSync(filename, 'utf8'), {
    filename,
    babelrc: false,
    configFile: false,
    presets: [
      [
        require.resolve('@babel/preset-env'),
        { targets: { node: 'current' }, modules: 'commonjs' },
      ],
    ],
  });
  module._compile(code, filename);
};

const detector = require('./detector.js');
const flightTimeReducer = require('./slice.ts').default;
const saga = require('./saga.js').default;
const selectors = require('./selectors.js');
const { configureStore } = require('@reduxjs/toolkit');
const createSagaMiddleware = require('redux-saga').default;

const {
  classifySample,
  DEFAULT_THRESHOLDS,
  FlightStatus,
  formatDuration,
  getFlightDisplay,
  processSample,
  Signal,
} = detector;

const GROUND_CODE = 1; // ON_GROUND
const MOTORS_RUNNING = 8; // MOTORS_RUNNING_WHILE_ON_GROUND
const LANDED_CODE = 7;
const TAKEOFF_CODE = 5;

// ---------------------------------------------------------------------------
// Detector
// ---------------------------------------------------------------------------

/** Feeds samples to the pure detector, one per second */
function drive(entry, candidate, samples) {
  for (const [at, signal] of samples) {
    ({ entry, candidate } = processSample(entry, candidate, { at, signal }));
  }

  return { entry, candidate };
}

const secondly = (from, to, signal) => {
  const result = [];
  for (let t = from; t <= to; t += 1000) {
    result.push([t, signal]);
  }

  return result;
};

describe('classifySample', () => {
  it('uses autopilot status codes first', () => {
    assert.equal(classifySample({ errors: [GROUND_CODE] }), Signal.GROUND);
    assert.equal(classifySample({ errors: [MOTORS_RUNNING] }), Signal.GROUND);
    assert.equal(classifySample({ errors: [LANDED_CODE] }), Signal.GROUND);
    assert.equal(classifySample({ errors: [TAKEOFF_CODE] }), Signal.AIR);
  });

  it('does not treat "armed" or a missing status as flying', () => {
    // armed + on ground => MOTORS_RUNNING_WHILE_ON_GROUND, altitude zero
    assert.equal(
      classifySample({ errors: [MOTORS_RUNNING], ahl: 0 }),
      Signal.GROUND
    );
    // no information at all
    assert.equal(classifySample({}), Signal.UNKNOWN);
  });

  it('uses altitude with hysteresis when there is no status code', () => {
    assert.equal(classifySample({ errors: [], ahl: 50 }), Signal.AIR);
    assert.equal(classifySample({ errors: [], ahl: 5 }), Signal.AIR);
    assert.equal(classifySample({ errors: [], ahl: 3.5 }), Signal.UNKNOWN);
    assert.equal(classifySample({ errors: [], ahl: 2 }), Signal.GROUND);
    assert.equal(classifySample({ errors: [], ahl: 0 }), Signal.GROUND);
  });

  it('does not call a UAV below its home altitude landed if it is flying', () => {
    assert.equal(
      classifySample({ errors: [], ahl: -30, airspeed: 18 }),
      Signal.UNKNOWN
    );
  });

  it('does not trust a ground code that contradicts altitude and airspeed', () => {
    assert.equal(
      classifySample({ errors: [GROUND_CODE], ahl: 120, airspeed: 20 }),
      Signal.UNKNOWN
    );
  });

  it('uses airspeed only as a fallback when the altitude is unknown', () => {
    assert.equal(classifySample({ errors: [], airspeed: 18 }), Signal.AIR);
    assert.equal(classifySample({ errors: [], airspeed: 1 }), Signal.UNKNOWN);
    // never overrides a ground code
    assert.equal(
      classifySample({ errors: [GROUND_CODE], airspeed: 18 }),
      Signal.GROUND
    );
  });
});

describe('processSample', () => {
  it('1. armed on the ground: the timer does not start', () => {
    const { entry } = drive(
      undefined,
      undefined,
      secondly(0, 120000, Signal.GROUND)
    );
    assert.equal(entry.status, FlightStatus.UNKNOWN);
    assert.equal(entry.startedAt, undefined);
    assert.equal(getFlightDisplay(entry, 130000, true).durationMs, undefined);
  });

  it('2. takeoff starts the timer, back-dated to the first airborne sample', () => {
    let state = drive(undefined, undefined, secondly(0, 9000, Signal.GROUND));
    state = drive(
      state.entry,
      state.candidate,
      secondly(10000, 11000, Signal.AIR)
    );
    // not confirmed yet after two seconds
    assert.equal(state.entry.status, FlightStatus.UNKNOWN);

    state = drive(
      state.entry,
      state.candidate,
      secondly(12000, 13000, Signal.AIR)
    );
    assert.equal(state.entry.status, FlightStatus.AIRBORNE);
    assert.equal(state.entry.startedAt, 10000);
    assert.equal(state.entry.startEstimated, false);
  });

  it('3. stays airborne and keeps counting from timestamps', () => {
    let state = drive(undefined, undefined, secondly(0, 4000, Signal.GROUND));
    state = drive(
      state.entry,
      state.candidate,
      secondly(5000, 305000, Signal.AIR)
    );
    assert.equal(state.entry.status, FlightStatus.AIRBORNE);
    const display = getFlightDisplay(state.entry, 305000, true);
    assert.equal(formatDuration(display.durationMs), '00:05:00');
    assert.equal(display.estimated, false);
  });

  it('4. landing stops the timer at the first ground sample', () => {
    let state = drive(undefined, undefined, secondly(0, 4000, Signal.GROUND));
    state = drive(
      state.entry,
      state.candidate,
      secondly(5000, 400000, Signal.AIR)
    );
    state = drive(
      state.entry,
      state.candidate,
      secondly(401000, 409000, Signal.GROUND)
    );
    // not confirmed yet: only nine seconds on the ground
    assert.equal(state.entry.status, FlightStatus.AIRBORNE);

    state = drive(
      state.entry,
      state.candidate,
      secondly(410000, 411000, Signal.GROUND)
    );
    assert.equal(state.entry.status, FlightStatus.LANDED);
    assert.equal(state.entry.endedAt, 401000);
    assert.equal(state.entry.previousDurationMs, 396000);
    // the displayed value is frozen, no matter how late we look
    const display = getFlightDisplay(state.entry, 99999999, true);
    assert.equal(formatDuration(display.durationMs), '00:06:36');
  });

  it('5. a second takeoff starts a new flight and keeps the previous one', () => {
    let state = drive(undefined, undefined, secondly(0, 4000, Signal.GROUND));
    state = drive(
      state.entry,
      state.candidate,
      secondly(5000, 100000, Signal.AIR)
    );
    state = drive(
      state.entry,
      state.candidate,
      secondly(101000, 120000, Signal.GROUND)
    );
    assert.equal(state.entry.status, FlightStatus.LANDED);
    const firstDuration = state.entry.previousDurationMs;

    state = drive(
      state.entry,
      state.candidate,
      secondly(121000, 200000, Signal.GROUND)
    );
    state = drive(
      state.entry,
      state.candidate,
      secondly(201000, 210000, Signal.AIR)
    );
    assert.equal(state.entry.status, FlightStatus.AIRBORNE);
    assert.equal(state.entry.startedAt, 201000);
    assert.equal(state.entry.endedAt, undefined);
    assert.equal(state.entry.previousDurationMs, firstDuration);
  });

  it('ignores a short glitch in either direction', () => {
    // one airborne sample on the ground
    let state = drive(undefined, undefined, secondly(0, 10000, Signal.GROUND));
    state = drive(state.entry, state.candidate, [[11000, Signal.AIR]]);
    state = drive(
      state.entry,
      state.candidate,
      secondly(12000, 30000, Signal.GROUND)
    );
    assert.equal(state.entry.status, FlightStatus.UNKNOWN);

    // a few ground samples in flight, then airborne again
    state = drive(undefined, undefined, secondly(0, 10000, Signal.AIR));
    assert.equal(state.entry.status, FlightStatus.AIRBORNE);
    state = drive(
      state.entry,
      state.candidate,
      secondly(11000, 17000, Signal.GROUND)
    );
    state = drive(
      state.entry,
      state.candidate,
      secondly(18000, 40000, Signal.AIR)
    );
    assert.equal(state.entry.status, FlightStatus.AIRBORNE);
    assert.equal(state.entry.startedAt, 0);
  });

  it('does not change anything on unknown samples', () => {
    let state = drive(undefined, undefined, secondly(0, 10000, Signal.AIR));
    state = drive(
      state.entry,
      state.candidate,
      secondly(11000, 600000, Signal.UNKNOWN)
    );
    assert.equal(state.entry.status, FlightStatus.AIRBORNE);
  });

  it('ignores duplicate and out-of-order samples', () => {
    let state = drive(undefined, undefined, secondly(0, 10000, Signal.AIR));
    const before = state.entry;
    state = drive(state.entry, state.candidate, [
      [10000, Signal.GROUND],
      [5000, Signal.GROUND],
    ]);
    assert.deepEqual(state.entry, before);
  });

  it('8/9. a telemetry gap in flight neither lands nor loses the start', () => {
    let state = drive(undefined, undefined, secondly(0, 4000, Signal.GROUND));
    state = drive(
      state.entry,
      state.candidate,
      secondly(5000, 60000, Signal.AIR)
    );
    const started = state.entry.startedAt;

    // five minutes of silence: nothing is processed, and nothing is lost
    const display = getFlightDisplay(state.entry, 360000, false);
    assert.equal(display.status, FlightStatus.AIRBORNE);
    assert.equal(display.estimated, true);
    assert.equal(formatDuration(display.durationMs), '00:05:55');

    // the UAV comes back and is still flying: same flight, still exact
    state = drive(
      state.entry,
      state.candidate,
      secondly(360000, 365000, Signal.AIR)
    );
    assert.equal(state.entry.status, FlightStatus.AIRBORNE);
    assert.equal(state.entry.startedAt, started);
    assert.equal(state.entry.startEstimated, false);
    assert.equal(getFlightDisplay(state.entry, 365000, true).estimated, false);
  });

  it('9b. a landing that happened during a gap is marked as estimated', () => {
    let state = drive(undefined, undefined, secondly(0, 4000, Signal.GROUND));
    state = drive(
      state.entry,
      state.candidate,
      secondly(5000, 60000, Signal.AIR)
    );
    state = drive(
      state.entry,
      state.candidate,
      secondly(300000, 320000, Signal.GROUND)
    );
    assert.equal(state.entry.status, FlightStatus.LANDED);
    assert.equal(state.entry.endEstimated, true);
    assert.equal(getFlightDisplay(state.entry, 400000, true).estimated, true);
  });

  it('a takeoff that happened during a gap is marked as estimated', () => {
    let state = drive(undefined, undefined, secondly(0, 10000, Signal.GROUND));
    state = drive(
      state.entry,
      state.candidate,
      secondly(500000, 510000, Signal.AIR)
    );
    assert.equal(state.entry.status, FlightStatus.AIRBORNE);
    assert.equal(state.entry.startEstimated, true);
  });

  it('a UAV first seen in flight has an estimated start', () => {
    const state = drive(
      undefined,
      undefined,
      secondly(1000, 20000, Signal.AIR)
    );
    assert.equal(state.entry.status, FlightStatus.AIRBORNE);
    assert.equal(state.entry.startEstimated, true);
    assert.equal(getFlightDisplay(state.entry, 20000, true).estimated, true);
  });

  it('a gap restarts a pending confirmation', () => {
    // two airborne samples, a long gap, then one more: not three seconds of
    // continuous evidence
    const state = drive(undefined, undefined, [
      [0, Signal.GROUND],
      [1000, Signal.AIR],
      [2000, Signal.AIR],
      [60000, Signal.AIR],
    ]);
    assert.equal(state.entry.status, FlightStatus.UNKNOWN);
  });

  it('does not modify its inputs', () => {
    const entry = Object.freeze({
      ...drive(undefined, undefined, secondly(0, 10000, Signal.AIR)).entry,
    });
    const candidate = Object.freeze({
      signal: Signal.GROUND,
      startAt: 1,
      lastAt: 1,
      count: 1,
      gapBefore: 0,
    });
    assert.doesNotThrow(() =>
      processSample(entry, candidate, { at: 20000, signal: Signal.GROUND })
    );
  });
});

describe('formatDuration', () => {
  it('formats HH:MM:SS', () => {
    assert.equal(formatDuration(0), '00:00:00');
    assert.equal(formatDuration(999), '00:00:00');
    assert.equal(formatDuration(42 * 60000 + 18000), '00:42:18');
    assert.equal(formatDuration(25 * 60000 + 12000), '00:25:12');
    assert.equal(formatDuration(100 * 3600000 + 5000), '100:00:05');
  });

  it('shows placeholders for invalid values', () => {
    assert.equal(formatDuration(undefined), '--:--:--');
    assert.equal(formatDuration(Number.NaN), '--:--:--');
    assert.equal(formatDuration(-5), '--:--:--');
  });
});

// ---------------------------------------------------------------------------
// Saga + slice + store
// ---------------------------------------------------------------------------

function createTestStore(preloadedState) {
  const sagaMiddleware = createSagaMiddleware();
  const store = configureStore({
    reducer: { flightTime: flightTimeReducer },
    preloadedState,
    middleware: (getDefault) => getDefault().concat(sagaMiddleware),
  });
  const task = sagaMiddleware.run(saga);
  return { store, task };
}

const { updateUAVs, addUAVs } = stubs['~/features/uavs/slice'];

// Realistic timestamps, so that the startup cleanup of old records does not
// (rightly) throw the simulated flights away
const BASE = Date.now() - 2 * 3600000;

const uavSample = (id, at, { errors = [], ahl, airspeed } = {}) => ({
  id,
  lastUpdated: BASE + at,
  errors,
  position: ahl === undefined ? undefined : { lat: 1, lon: 1, ahl },
  airspeed,
});

/** Sends one sample per second for the given UAVs; `spec` is called per UAV */
// eslint-disable-next-line max-params
function feed(store, uavIds, from, to, spec) {
  for (let t = from; t <= to; t += 1000) {
    const payload = {};
    for (const id of uavIds) {
      payload[id] = uavSample(id, t, spec(id, t));
    }

    store.dispatch(updateUAVs(payload));
  }
}

const onGround = () => ({ errors: [MOTORS_RUNNING], ahl: 0 });
const inAir = () => ({ errors: [], ahl: 80, airspeed: 18 });
const landed = () => ({ errors: [GROUND_CODE], ahl: 0 });

const record = (store, id) =>
  selectors.getFlightRecordByUavId(store.getState(), id);

/** Simulates a page reload: serialize, drop the store, restore into a new one */
function reload(store, task) {
  task.cancel();
  const persisted = JSON.parse(JSON.stringify(store.getState()));
  return createTestStore(persisted);
}

describe('saga and store', () => {
  it('2-5. full flight cycle for one UAV through the store', () => {
    const { store } = createTestStore();
    feed(store, ['01'], 0, 9000, onGround);
    assert.equal(record(store, '01').status, FlightStatus.UNKNOWN);

    feed(store, ['01'], 10000, 120000, inAir);
    assert.equal(record(store, '01').status, FlightStatus.AIRBORNE);
    assert.equal(record(store, '01').startedAt, BASE + 10000);

    feed(store, ['01'], 121000, 140000, landed);
    assert.equal(record(store, '01').status, FlightStatus.LANDED);
    assert.equal(record(store, '01').previousDurationMs, 111000);

    feed(store, ['01'], 141000, 200000, landed);
    feed(store, ['01'], 201000, 210000, inAir);
    assert.equal(record(store, '01').status, FlightStatus.AIRBORNE);
    assert.equal(record(store, '01').startedAt, BASE + 201000);
    assert.equal(record(store, '01').previousDurationMs, 111000);
  });

  it('6/7. UAVs are independent, even with simultaneous events', () => {
    const { store } = createTestStore();
    const ids = ['01', '02', '03'];
    feed(store, ids, 0, 9000, onGround);

    // 01 takes off at 10 s, 02 at 20 s, 03 stays on the ground
    feed(store, ids, 10000, 19000, (id) =>
      id === '01' ? inAir() : onGround()
    );
    feed(store, ids, 20000, 100000, (id) =>
      id === '03' ? onGround() : inAir()
    );
    assert.equal(record(store, '01').startedAt, BASE + 10000);
    assert.equal(record(store, '02').startedAt, BASE + 20000);
    assert.equal(record(store, '03').status, FlightStatus.UNKNOWN);

    // 01 lands while 02 keeps flying
    feed(store, ids, 101000, 130000, (id) =>
      id === '01' ? landed() : id === '02' ? inAir() : onGround()
    );
    assert.equal(record(store, '01').status, FlightStatus.LANDED);
    assert.equal(record(store, '01').previousDurationMs, 91000);
    assert.equal(record(store, '02').status, FlightStatus.AIRBORNE);
    assert.equal(record(store, '02').startedAt, BASE + 20000);

    // simultaneous takeoff of 01 and 03
    feed(store, ids, 131000, 140000, (id) =>
      id === '02' ? inAir() : landed()
    );
    feed(store, ids, 141000, 150000, inAir);
    assert.equal(record(store, '01').startedAt, BASE + 141000);
    assert.equal(record(store, '03').startedAt, BASE + 141000);
    assert.equal(record(store, '02').startedAt, BASE + 20000);
  });

  it('8. telemetry loss while airborne does not end the flight', () => {
    const { store } = createTestStore();
    feed(store, ['01'], 0, 9000, onGround);
    feed(store, ['01'], 10000, 60000, inAir);
    const before = record(store, '01');

    // no updates for ten minutes: the saga has nothing to process
    assert.deepEqual(record(store, '01'), before);
    assert.equal(record(store, '01').status, FlightStatus.AIRBORNE);
  });

  it('9. reconnection in flight resumes the same flight', () => {
    const { store } = createTestStore();
    feed(store, ['01'], 0, 9000, onGround);
    feed(store, ['01'], 10000, 60000, inAir);
    feed(store, ['01'], 660000, 700000, inAir);
    assert.equal(record(store, '01').status, FlightStatus.AIRBORNE);
    assert.equal(record(store, '01').startedAt, BASE + 10000);
    assert.equal(record(store, '01').startEstimated, false);
  });

  it('10/12. a reload or restart during a flight keeps the start timestamp', () => {
    let { store, task } = createTestStore();
    feed(store, ['01'], 0, 9000, onGround);
    feed(store, ['01'], 10000, 120000, inAir);
    assert.equal(record(store, '01').startedAt, BASE + 10000);

    ({ store, task } = reload(store, task));
    assert.equal(record(store, '01').status, FlightStatus.AIRBORNE);
    assert.equal(record(store, '01').startedAt, BASE + 10000);

    // after the restart, telemetry resumes and the flight continues unbroken
    feed(store, ['01'], 130000, 200000, inAir);
    assert.equal(record(store, '01').status, FlightStatus.AIRBORNE);
    assert.equal(record(store, '01').startedAt, BASE + 10000);
    assert.equal(record(store, '01').startEstimated, false);

    // a restart during a flight, then landing
    ({ store, task } = reload(store, task));
    feed(store, ['01'], 201000, 230000, landed);
    assert.equal(record(store, '01').status, FlightStatus.LANDED);
    assert.equal(record(store, '01').previousDurationMs, 191000);
  });

  it('a reload does not make a grounded UAV look estimated at takeoff', () => {
    let { store, task } = createTestStore();
    feed(store, ['01'], 0, 60000, onGround);
    ({ store, task } = reload(store, task));
    feed(store, ['01'], 61000, 100000, onGround);
    feed(store, ['01'], 101000, 110000, inAir);
    assert.equal(record(store, '01').status, FlightStatus.AIRBORNE);
    assert.equal(record(store, '01').startEstimated, false);
    task.cancel();
  });

  it('keeps the last flight of a UAV that is long on the ground', () => {
    // ground UAV: the stored "last seen" is not rewritten per sample, but the
    // next takeoff must still be recognized as exact
    const { store } = createTestStore();
    feed(store, ['01'], 0, 600000, onGround);
    feed(store, ['01'], 601000, 610000, inAir);
    assert.equal(record(store, '01').startedAt, BASE + 601000);
    assert.equal(record(store, '01').startEstimated, false);
  });

  it('11. removing and re-adding a UAV keeps its own record only', () => {
    const { store } = createTestStore();
    const ids = ['01', '02'];
    feed(store, ids, 0, 9000, onGround);
    feed(store, ids, 10000, 50000, (id) =>
      id === '01' ? inAir() : onGround()
    );
    feed(store, ids, 51000, 70000, (id) =>
      id === '01' ? landed() : onGround()
    );
    assert.equal(record(store, '01').status, FlightStatus.LANDED);
    const first = record(store, '01');

    // 01 disappears from the UAV list (the saga does not react to removal) and
    // later comes back via an "added" event, while 02 takes off
    feed(store, ['02'], 71000, 400000, inAir);
    store.dispatch(addUAVs({ '01': uavSample('01', 401000, landed()) }));
    assert.equal(record(store, '01').status, FlightStatus.LANDED);
    assert.equal(
      record(store, '01').previousDurationMs,
      first.previousDurationMs
    );
    assert.equal(record(store, '02').status, FlightStatus.AIRBORNE);
    assert.equal(record(store, '02').startedAt, BASE + 71000);
  });

  it('configurable thresholds apply', () => {
    const { store } = createTestStore();
    store.dispatch({
      type: 'flightTime/setFlightThresholds',
      payload: { takeoffConfirmMs: 8000 },
    });
    feed(store, ['01'], 0, 4000, onGround);
    feed(store, ['01'], 5000, 10000, inAir);
    assert.equal(record(store, '01').status, FlightStatus.UNKNOWN);
    feed(store, ['01'], 11000, 14000, inAir);
    assert.equal(record(store, '01').status, FlightStatus.AIRBORNE);
    assert.equal(
      selectors.getFlightThresholds(store.getState()).landingConfirmMs,
      DEFAULT_THRESHOLDS.landingConfirmMs
    );
  });

  it('drops records that are too old at startup', () => {
    const now = Date.now();
    const old = {
      status: 'airborne',
      startedAt: 1,
      lastSeenAt: now - 48 * 3600000,
    };
    const fresh = {
      status: 'airborne',
      startedAt: now - 1000,
      lastSeenAt: now - 1000,
    };
    const { store } = createTestStore({
      flightTime: { byId: { old, fresh }, thresholds: {} },
    });
    assert.equal(record(store, 'old'), undefined);
    assert.deepEqual(record(store, 'fresh'), fresh);
  });
});
