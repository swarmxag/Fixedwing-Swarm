/**
 * @file Shows the loiter radius of a UAV as the master swarm computer reads it
 * from the flight controller (WP_LOITER_RAD), e.g. "R 300↻".
 */

import padStart from 'lodash-es/padStart';
import PropTypes from 'prop-types';
import React from 'react';
import { useSelector } from 'react-redux';

import { makeStyles } from '@material-ui/core/styles';

import { getLoiterRadiusByUavId } from './selectors';

const useStyles = makeStyles(
  (theme) => ({
    root: {
      fontVariantNumeric: 'lining-nums tabular-nums',
      whiteSpace: 'pre',
    },
    unknown: {
      color: theme.palette.text.disabled,
    },
  }),
  { name: 'LoiterRadiusLabel' }
);

/**
 * Text of the label: radius in metres and the direction (↻ clockwise,
 * ↺ anticlockwise when WP_LOITER_RAD is negative), or "———" if unknown.
 */
export const formatLoiterRadius = (radius) =>
  typeof radius === 'number'
    ? `R ${padStart(String(Math.round(Math.abs(radius))), 4)}${
        radius < 0 ? '↺' : '↻'
      }`
    : 'R  ———';

export const LoiterRadiusLabel = ({ uavId }) => {
  const classes = useStyles();
  const radius = useSelector((state) => getLoiterRadiusByUavId(state, uavId));
  const known = typeof radius === 'number';
  const title = known
    ? `Loiter radius ${Math.round(Math.abs(radius))} m, ${
        radius < 0 ? 'anticlockwise' : 'clockwise'
      } (WP_LOITER_RAD read from the flight controller by the swarm master)`
    : 'Loiter radius unknown: the swarm master is not connected to this UAV ' +
      'or has not read WP_LOITER_RAD yet';
  return (
    <span
      className={known ? classes.root : `${classes.root} ${classes.unknown}`}
      title={title}
    >
      {formatLoiterRadius(radius)}
    </span>
  );
};

LoiterRadiusLabel.propTypes = {
  uavId: PropTypes.string.isRequired,
};
