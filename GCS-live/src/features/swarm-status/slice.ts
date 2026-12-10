/**
 * @file Last swarm status reported by the swarm computers (polled by
 * `./saga.js`): node roles, master health and, per UAV, the loiter radius the
 * master is planning with. Live data only, never persisted.
 */

import { createSlice, type PayloadAction } from '@reduxjs/toolkit';

type SwarmStatusSliceState = {
  /** The `swarm_status` answer of the server, or null if not available */
  status: any;
};

const initialState: SwarmStatusSliceState = {
  status: null,
};

const { actions, reducer } = createSlice({
  name: 'swarmStatus',
  initialState,
  reducers: {
    setSwarmStatus(state, action: PayloadAction<any>) {
      state.status = action.payload ?? null;
    },
  },
});

export const { setSwarmStatus } = actions;

export default reducer;
