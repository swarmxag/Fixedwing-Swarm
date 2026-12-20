/**
 * @file The takeoff-height settings that used to sit as two unlabelled number
 * boxes in the middle of the UAV toolbar.
 *
 * Same two values and the same terrain "Calculate" action as before -- only
 * labelled, given their unit, and told what the height difference actually
 * does, which was impossible to guess from a box with the placeholder "Diff".
 */

import PropTypes from 'prop-types';
import React from 'react';
import { useTranslation } from 'react-i18next';
import { bindPopover } from 'material-ui-popup-state/hooks';

import Box from '@material-ui/core/Box';
import Button from '@material-ui/core/Button';
import Divider from '@material-ui/core/Divider';
import InputAdornment from '@material-ui/core/InputAdornment';
import Popover from '@material-ui/core/Popover';
import TextField from '@material-ui/core/TextField';
import Typography from '@material-ui/core/Typography';
import { makeStyles } from '@material-ui/core/styles';

const useStyles = makeStyles((theme) => ({
  root: {
    padding: theme.spacing(2),
    width: 320,
  },

  field: {
    marginTop: theme.spacing(1.5),
  },

  footer: {
    alignItems: 'center',
    display: 'flex',
    gap: theme.spacing(1.5),
    justifyContent: 'space-between',
    marginTop: theme.spacing(1),
  },
}));

const TakeoffSettingsPopover = ({
  altitude,
  altitudeDifference,
  isAltitudeValid,
  onCalculateTerrain,
  onChangeAltitude,
  onChangeAltitudeDifference,
  popupState,
}) => {
  const classes = useStyles();
  const { t } = useTranslation();

  const hasDifference = Number.isFinite(altitudeDifference);
  const hasAltitude = Number.isFinite(altitude);

  return (
    <Popover
      {...bindPopover(popupState)}
      anchorOrigin={{ vertical: 'bottom', horizontal: 'right' }}
      transformOrigin={{ vertical: 'top', horizontal: 'right' }}
    >
      <Box className={classes.root}>
        <Typography variant='subtitle2'>
          {t('takeoffSettings.title')}
        </Typography>
        <Typography color='textSecondary' variant='caption'>
          {t('takeoffSettings.subtitle')}
        </Typography>

        <TextField
          fullWidth
          className={classes.field}
          helperText={t('takeoffSettings.altitudeHelp')}
          InputProps={{
            endAdornment: <InputAdornment position='end'>m</InputAdornment>,
          }}
          inputProps={{ inputMode: 'numeric', min: 0 }}
          label={t('takeoffSettings.altitude')}
          size='small'
          type='number'
          value={hasAltitude ? altitude : ''}
          variant='outlined'
          onChange={({ target: { value } }) =>
            onChangeAltitude(Number.parseInt(value, 10))
          }
        />

        <TextField
          fullWidth
          className={classes.field}
          helperText={
            hasAltitude && hasDifference
              ? t('takeoffSettings.differenceExample', {
                  second: altitude + altitudeDifference,
                  third: altitude + 2 * altitudeDifference,
                })
              : t('takeoffSettings.differenceHelp')
          }
          InputProps={{
            endAdornment: <InputAdornment position='end'>m</InputAdornment>,
          }}
          inputProps={{ inputMode: 'numeric', min: 0 }}
          label={t('takeoffSettings.difference')}
          size='small'
          type='number'
          value={hasDifference ? altitudeDifference : ''}
          variant='outlined'
          onChange={({ target: { value } }) =>
            onChangeAltitudeDifference(Number.parseFloat(value))
          }
        />

        <Box my={2}>
          <Divider />
        </Box>

        <Box className={classes.footer}>
          <Box>
            <Typography variant='body2'>
              {t('takeoffSettings.terrain')}
            </Typography>
            <Typography color='textSecondary' variant='caption'>
              {isAltitudeValid
                ? t('takeoffSettings.terrainAgainst', { altitude })
                : t('takeoffSettings.terrainNeedsAltitude')}
            </Typography>
          </Box>
          <Button
            color='primary'
            disabled={!isAltitudeValid}
            size='small'
            variant='outlined'
            onClick={() => {
              onCalculateTerrain();
              popupState.close();
            }}
          >
            {t('takeoffSettings.calculate')}
          </Button>
        </Box>
      </Box>
    </Popover>
  );
};

TakeoffSettingsPopover.propTypes = {
  altitude: PropTypes.number,
  altitudeDifference: PropTypes.number,
  isAltitudeValid: PropTypes.bool,
  onCalculateTerrain: PropTypes.func,
  onChangeAltitude: PropTypes.func,
  onChangeAltitudeDifference: PropTypes.func,
  popupState: PropTypes.object.isRequired,
};

export default TakeoffSettingsPopover;
