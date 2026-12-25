import clsx from 'clsx';
import PropTypes from 'prop-types';
import React from 'react';

import { makeStyles } from '@material-ui/core/styles';
import Box from '@material-ui/core/Box';

import Colors from '~/components/colors';

import { BatteryFormatter, DEFAULT_BATTERY_FORMATTER } from './battery';

const useStyles = makeStyles(
  (theme) => ({
    root: {
      marginTop: theme.spacing(0.5),
      padding: '0 2px',
      textAlign: 'center',
      userSelect: 'none',
      width: '100%',
    },

    batteryFull: {
      color: Colors.success,
      fontWeight: 'bold',
    },

    batteryWarning: {
      backgroundColor: Colors.warning,
      borderRadius: `${theme.shape.borderRadius * 2}px`,
      color: theme.palette.getContrastText(Colors.warning),
    },

    name: {
      fontWeight: 'bold',
      marginRight: 2,
    },

    batteryError: {
      backgroundColor: Colors.error,
      borderRadius: `${theme.shape.borderRadius * 2}px`,
      color: theme.palette.getContrastText(Colors.error),
      fontWeight: 'bold',
    },
  }),
  { name: 'BatteryIndicator' }
);

/**
 * Presentational component for a battery charge indicator.
 */
const BatteryIndicator = ({
  charging,
  className,
  cellCount,
  formatter,
  name,
  percentage,
  voltage,
}) => {
  const status = formatter.getBatteryStatus(voltage, percentage, cellCount);
  const label = formatter.getBatteryLabel(voltage, percentage, cellCount);
  const batteryIcon = formatter.getBatteryIcon(percentage, status, charging);

  const classes = useStyles();
  const rootClass = clsx(className, classes.root, classes[`battery${status}`]);

  // Battery percentage hidden until the calculation is confirmed
  // let batteryPercent = (parseFloat(label) / 25.2) * 100;

  return (
    <Box fontSize='small' className={rootClass}>
      {batteryIcon}
      {name && <span className={classes.name}>{name}</span>}
      {label}
      {/* <Box>{batteryPercent.toFixed(2)} %</Box> */}
    </Box>
  );
};

BatteryIndicator.propTypes = {
  cellCount: PropTypes.number,
  className: PropTypes.string,
  charging: PropTypes.bool,
  formatter: PropTypes.instanceOf(BatteryFormatter),
  /** Optional battery name shown before the value, e.g. "FW" or "Quad" */
  name: PropTypes.string,
  percentage: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
  voltage: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
};

BatteryIndicator.defaultProps = {
  formatter: DEFAULT_BATTERY_FORMATTER,
};

export default BatteryIndicator;
