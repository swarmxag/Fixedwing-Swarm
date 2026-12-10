/**
 * The `swarm_status` answer of the server, or null.
 */
export const getSwarmStatus = (state) => state.swarmStatus?.status ?? null;

/**
 * Status that the active master swarm computer reported about itself, or
 * undefined if there is no reachable master.
 */
const getMasterNodeStatus = (state) => {
  const status = getSwarmStatus(state);
  const nodes = status?.nodes ?? [];
  const master =
    nodes.find((node) => node.id === status?.master) ??
    nodes.find((node) => node.status?.role === 'master');
  return master?.status;
};

/**
 * Signed loiter radius (WP_LOITER_RAD, negative = anticlockwise) of the given
 * UAV as the master swarm computer last read it from the flight controller.
 * Returns undefined if unknown (no master, UAV not connected to it, or the
 * parameter not read yet).
 *
 * GUI UAV ids are zero-padded ("01"); the swarm uses plain numbers ("1").
 */
export const getLoiterRadiusByUavId = (state, uavId) => {
  const radii = getMasterNodeStatus(state)?.loiter_radius;
  const number = Number(uavId);
  if (!radii || !Number.isFinite(number)) {
    return undefined;
  }

  const value = radii[String(number)];
  return typeof value === 'number' && value !== 0 ? value : undefined;
};
