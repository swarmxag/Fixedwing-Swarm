/**
 * @file Polls `swarm_status` from the server while connected and keeps the
 * answer in the store. One poll for every component that shows it (master
 * selector, per-UAV loiter radius), instead of one per component.
 */

import { call, delay, put, select } from 'redux-saga/effects';

import { isConnected } from '~/features/servers/selectors';
import messageHub from '~/message-hub';

import { setSwarmStatus } from './slice';

export const SWARM_STATUS_POLL_MS = 3000;

/**
 * Asks the server for the current swarm status. Resolves to the status object,
 * or null if the answer is not usable.
 */
export async function fetchSwarmStatus() {
  const res = await messageHub.sendMessage({
    type: 'X-UAV-socket',
    message: 'swarm_status',
    ids: [],
  });
  const message = res?.body?.message;
  return message && typeof message === 'object' ? message : null;
}

export default function* swarmStatusSaga() {
  while (true) {
    if (yield select(isConnected)) {
      try {
        const status = yield call(fetchSwarmStatus);
        yield put(setSwarmStatus(status));
      } catch {
        yield put(setSwarmStatus(null));
      }
    } else {
      yield put(setSwarmStatus(null));
    }

    yield delay(SWARM_STATUS_POLL_MS);
  }
}
