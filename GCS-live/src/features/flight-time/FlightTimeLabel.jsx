/**
 * @file Components that show the "time in air" of a UAV.
 */

import clsx from 'clsx';
import PropTypes from 'prop-types';
import React, { useEffect, useState } from 'react';
import { useSelector } from 'react-redux';

import { makeStyles } from '@material-ui/core/styles';

import { getRoundedClockSkewInMilliseconds } from '~/features/servers/selectors';
import { getUAVById } from '~/features/uavs/selectors';
import { UAVAge } from '~/model/uav';

import { FlightStatus, formatDuration, getFlightDisplay } from './detector';
import { getFlightRecordByUavId } from './selectors';

/* One shared timer drives all the labels on the page so that they tick in
 * sync and we do not create one interval per UAV. It runs only while at
 * least one label is mounted. */
const tickListeners = new Set();
let tickTimer;

function subscribeToTicks(listener) {
  tickListeners.add(listener);

  if (tickTimer === undefined) {
    tickTimer = setInterval(() => {
      for (const callback of tickListeners) {
        callback();
      }
    }, 1000);
  }

  return () => {
    tickListeners.delete(listener);

    if (tickListeners.size === 0 && tickTimer !== undefined) {
      clearInterval(tickTimer);
      tickTimer = undefined;
    }
  };
}

/**
 * Hook that returns the current time on the server's clock, refreshed every
 * second. The flight records use server timestamps, so the clock skew between
 * the GCS and the server is taken into account.
 */
function useServerNow() {
  const clockSkew = useSelector(getRoundedClockSkewInMilliseconds) || 0;
  const [now, setNow] = useState(() => Date.now());

  useEffect(() => subscribeToTicks(() => setNow(Date.now())), []);

  return now + clockSkew;
}

const useStyles = makeStyles(
  (theme) => ({
    root: {
      fontVariantNumeric: 'lining-nums tabular-nums',
      whiteSpace: 'pre',
    },
    airborne: {},
    landed: {
      color: theme.palette.text.secondary,
    },
    unknown: {
      color: theme.palette.text.disabled,
    },
    estimated: {
      color: theme.palette.warning.main,
    },
  }),
  { name: 'FlightTimeLabel' }
);

const statusLabels = {
  [FlightStatus.AIRBORNE]: 'Airborne',
  [FlightStatus.LANDED]: 'Landed',
  [FlightStatus.UNKNOWN]: 'No flight recorded',
};

/**
 * Returns the tooltip that explains where the displayed value comes from.
 */
function getTitle(record, display, live) {
  const lines = ['Time in air'];

  lines.push(statusLabels[display.status]);

  if (display.status === FlightStatus.AIRBORNE && !live) {
    lines.push('Estimated: no telemetry at the moment');
  }

  if (record?.startEstimated) {
    lines.push('Estimated: takeoff was not observed');
  }

  if (record?.endEstimated) {
    lines.push('Estimated: landing happened without telemetry');
  }

  return lines.join('\n');
}

/**
 * Component that shows the current flight duration of a UAV while it is
 * airborne, or the duration of its last completed flight after landing.
 * Shows `--:--:--` if there is no valid flight duration. Durations that are
 * only estimates are prefixed with `~` and colored.
 *
 * Optionally prefixed with the status ("AIRBORNE 00:42:18").
 */
export const FlightTimeLabel = ({ className, showStatus, uavId }) => {
  const classes = useStyles();
  const now = useServerNow();
  const record = useSelector((state) => getFlightRecordByUavId(state, uavId));
  const live = useSelector(
    (state) => getUAVById(state, uavId)?.age === UAVAge.ACTIVE
  );

  const display = getFlightDisplay(record, now, live);
  const text = formatDuration(display.durationMs);

  return (
    <span
      className={clsx(
        classes.root,
        classes[display.status],
        display.estimated && classes.estimated,
        className
      )}
      title={getTitle(record, display, live)}
    >
      {showStatus && display.status !== FlightStatus.UNKNOWN
        ? `${statusLabels[display.status].toUpperCase()} `
        : ''}
      {display.estimated ? '~' : ' '}
      {text}
    </span>
  );
};

FlightTimeLabel.propTypes = {
  className: PropTypes.string,
  showStatus: PropTypes.bool,
  uavId: PropTypes.string,
};

/**
 * Component that shows the duration of the last _completed_ flight of a UAV.
 * Shows `--:--:--` if there is none.
 */
export const PreviousFlightTimeLabel = ({ className, uavId }) => {
  const classes = useStyles();
  const record = useSelector((state) => getFlightRecordByUavId(state, uavId));
  const estimated = Boolean(record?.previousEstimated);

  return (
    <span
      className={clsx(
        classes.root,
        estimated && classes.estimated,
        record?.previousDurationMs === undefined && classes.unknown,
        className
      )}
      title={
        estimated
          ? 'Estimated: takeoff or landing happened without telemetry'
          : undefined
      }
    >
      {estimated ? '~' : ''}
      {formatDuration(record?.previousDurationMs)}
    </span>
  );
};

PreviousFlightTimeLabel.propTypes = {
  className: PropTypes.string,
  uavId: PropTypes.string,
};

export default FlightTimeLabel;
