import { type ErrorCode } from '~/flockwave/errors';
import { type GPSPosition, type GPSFix } from '~/model/position';
import {
  type UAVAge,
  type UAVBattery,
  type UAVBatteryWithId,
} from '~/model/uav';
import { type Identifier } from '~/utils/collections';
import { type Coordinate3D } from '~/utils/math';

/**
 * Serialized information about a UAV.
 *
 * @example
 * {
 *     id: "01",
 *     lastUpdated: 1580225775722,
 *     position: {
 *         lat: 47.4732476,
 *         lon: 19.0618718,
 *         amsl: undefined,
 *         ahl: 0,
 *         agl: undefined,
 *     },
 *     gpsFix: ['3D', 17, 0.25, 0.56],
 *     heading: 210,
 *     errors: [],
 *     battery: {
 *         voltage: 10.4,
 *         percentage: 41,
 *         charging: true
 *     },
 *     localPosition: [1, 2, 3],
 *     age: "active" // one of 'active', 'inactive', 'gone'
 * }
 */
export type StoredUAV = {
  age?: UAVAge;
  battery: UAVBattery;
  /** Per-battery status from MAVLink BATTERY_STATUS (empty if not reported) */
  batteries?: UAVBatteryWithId[];
  linkQuality?: number;
  debugString?: string;
  errors: ErrorCode[];
  gpsFix: GPSFix;
  heading?: number;
  id: Identifier;
  lastUpdated?: number;
  light: number /* RGB565 */;
  localPosition?: Coordinate3D;
  mode?: string;
  position?: GPSPosition;
  airspeed?: number;
  gimbalHeading?: number;
  throttle?: number;
  distance_from_GCS?: number;
  bearing_from_GCS?: number;
  homePosition?: { lat: number; lon: number };
  SwarmChainLink?: boolean;
  distance_from_home?: number;
  bearing_from_home?: number;
};

export enum UAVDetailsDialogTab {
  LOGS = 'logs',
  MESSAGES = 'messages',
  PREFLIGHT = 'preflight',
  TESTS = 'tests',
}
