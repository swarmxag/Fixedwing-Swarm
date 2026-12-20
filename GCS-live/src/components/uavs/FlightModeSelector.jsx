/**
 * @file Segmented flight-mode selector for the UAV toolbar.
 *
 * Replaces the three stateless icon buttons (QLoiter / Guided / Auto) that gave
 * no indication of the mode the aircraft were actually in, and covers the rest
 * of the modes a quadplane is flown in (QHover, QLand, QRTL, Manual, FBWA).
 *
 * The lit segment is driven by `getFlightModesOfSelectedUAVs`, i.e. by what the
 * aircraft REPORT, not by the last button someone pressed -- an autopilot can
 * refuse a mode change, and the operator needs to see that it did.
 *
 * Purely presentational: the parent owns the operation thunks so that the
 * broadcast / transport options are built in exactly one place.
 */

import PropTypes from 'prop-types';
import React from 'react';
import { useTranslation } from 'react-i18next';

import Box from '@material-ui/core/Box';
import Typography from '@material-ui/core/Typography';
import { makeStyles } from '@material-ui/core/styles';
import ToggleButton from '@material-ui/lab/ToggleButton';
import ToggleButtonGroup from '@material-ui/lab/ToggleButtonGroup';

import { TooltipWithContainerFromContext as Tooltip } from '~/containerContext';

/**
 * The selectable modes, split into the two families a quadplane actually has.
 *
 * The split is what keeps nine modes readable in one toolbar row: the operator
 * reads "which VTOL mode" or "which plane mode" rather than scanning one long
 * strip. It is also the real distinction -- the left group needs the lift
 * motors, the right group flies on the wing.
 *
 * `id` is the key used by this component and by the parent's handler.
 * `reportedAs` lists every mode name the server may report for that segment;
 * these are the lowercase names from the autopilot layer (ArduPlane's custom
 * mode table), so 'rth' and 'qrth' -- not 'rtl' and 'qrtl'.
 */
export const FLIGHT_MODE_GROUPS = [
  {
    id: 'vtol',
    labelKey: 'flightMode.groups.vtol',
    modes: [
      { id: 'qhover', labelKey: 'flightMode.qhover', reportedAs: ['qhover'] },
      {
        id: 'qloiter',
        labelKey: 'flightMode.qloiter',
        reportedAs: ['qloiter'],
      },
      {
        id: 'qland',
        labelKey: 'flightMode.qland',
        reportedAs: ['qland', 'loitertoqland'],
      },
      { id: 'qrtl', labelKey: 'flightMode.qrtl', reportedAs: ['qrth'] },
    ],
  },
  {
    id: 'plane',
    labelKey: 'flightMode.groups.plane',
    modes: [
      { id: 'manual', labelKey: 'flightMode.manual', reportedAs: ['manual'] },
      { id: 'fbwa', labelKey: 'flightMode.fbwa', reportedAs: ['fbwa'] },
      { id: 'guided', labelKey: 'flightMode.guided', reportedAs: ['guided'] },
      { id: 'auto', labelKey: 'flightMode.auto', reportedAs: ['auto'] },
      { id: 'rth', labelKey: 'flightMode.rth', reportedAs: ['rth'] },
    ],
  },
];

/** Every selectable mode, flattened, in display order. */
export const FLIGHT_MODES = FLIGHT_MODE_GROUPS.flatMap(({ modes }) => modes);

/**
 * Maps a mode name reported by an aircraft onto the id of the segment that
 * should light up, or undefined when no segment covers it (TAKEOFF, CRUISE,
 * THERMAL, ...). An uncovered mode lights nothing, which is correct: the
 * aircraft is in a mode this control cannot command.
 */
export const segmentForReportedMode = (mode) =>
  mode === undefined || mode === null
    ? undefined
    : FLIGHT_MODES.find(({ reportedAs }) =>
        reportedAs.includes(String(mode).toLowerCase())
      )?.id;

const useStyles = makeStyles((theme) => ({
  root: {
    display: 'flex',
    flexDirection: 'column',
    justifyContent: 'center',
  },

  label: {
    fontSize: '0.625rem',
    fontWeight: 600,
    letterSpacing: '0.1em',
    lineHeight: 1,
    marginBottom: theme.spacing(0.5),
    textTransform: 'uppercase',
    whiteSpace: 'nowrap',
  },

  // The two groups sit side by side on one row: a second row would push the
  // dense toolbar (and the map below it) down.
  groups: {
    display: 'flex',
    // Enough of a gap to read as two groups, small enough that the whole
    // control still reads as one control.
    gap: theme.spacing(1),
  },

  group: {
    backgroundColor: theme.palette.action.hover,
  },

  button: {
    fontSize: '0.6875rem',
    fontWeight: 600,
    letterSpacing: '0.02em',
    lineHeight: 1,
    // The default lab padding is tuned for icons; these hold words. Kept tight
    // because nine segments share one toolbar row.
    padding: theme.spacing(0.75, 1),

    '&.Mui-selected': {
      backgroundColor: theme.palette.primary.main,
      color: theme.palette.primary.contrastText,

      '&:hover': {
        backgroundColor: theme.palette.primary.dark,
      },
    },
  },

  buttonSmall: {
    fontSize: '0.625rem',
    padding: theme.spacing(0.5, 0.75),
  },
}));

const FlightModeSelector = ({
  disabled,
  mixed,
  onChange,
  showLabel,
  size,
  value,
}) => {
  const classes = useStyles();
  const { t } = useTranslation();

  const selected = segmentForReportedMode(value);

  // `exclusive` would clear the selection when the lit segment is pressed
  // again. Pressing the mode an aircraft is already in must stay a no-op
  // rather than un-setting it, so the group is driven by `value` and the
  // handler ignores a null.
  const handleChange = (_event, next) => {
    if (next !== null && next !== selected && onChange) {
      onChange(next);
    }
  };

  const caption = mixed
    ? t('flightMode.mixed')
    : selected === undefined && !disabled
      ? t('flightMode.other', { mode: value ?? t('flightMode.unknown') })
      : t('flightMode.heading');

  return (
    <Box className={classes.root}>
      {showLabel && (
        <Typography
          className={classes.label}
          color={mixed ? 'error' : 'textSecondary'}
          component='span'
          variant='caption'
        >
          {caption}
        </Typography>
      )}
      <Tooltip
        content={
          disabled
            ? t('UAVOpButtonGrp.selectFirst')
            : t('flightMode.tooltip', {
                mode: value ?? t('flightMode.unknown'),
              })
        }
      >
        {/* Box so the tooltip still has an enabled anchor when disabled. */}
        <Box className={classes.groups}>
          {FLIGHT_MODE_GROUPS.map((group) => (
            <ToggleButtonGroup
              key={group.id}
              exclusive
              aria-label={t(group.labelKey)}
              className={classes.group}
              size={size === 'small' ? 'small' : 'medium'}
              // Both groups are driven by the one reported mode, so at most one
              // segment across the two is ever lit; the other group gets null.
              value={
                group.modes.some(({ id }) => id === selected) ? selected : null
              }
              onChange={handleChange}
            >
              {group.modes.map(({ id, labelKey }) => (
                <ToggleButton
                  key={id}
                  aria-label={t(labelKey)}
                  className={
                    size === 'small'
                      ? `${classes.button} ${classes.buttonSmall}`
                      : classes.button
                  }
                  disabled={disabled}
                  value={id}
                >
                  {t(labelKey)}
                </ToggleButton>
              ))}
            </ToggleButtonGroup>
          ))}
        </Box>
      </Tooltip>
    </Box>
  );
};

FlightModeSelector.propTypes = {
  disabled: PropTypes.bool,
  mixed: PropTypes.bool,
  onChange: PropTypes.func,
  showLabel: PropTypes.bool,
  size: PropTypes.oneOf(['small', 'medium']),
  value: PropTypes.string,
};

FlightModeSelector.defaultProps = {
  showLabel: true,
};

export default FlightModeSelector;
