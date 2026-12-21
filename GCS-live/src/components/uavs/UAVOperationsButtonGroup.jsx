import clsx from 'clsx';
import isEmpty from 'lodash-es/isEmpty';
import PropTypes from 'prop-types';
import React from 'react';
import { withTranslation } from 'react-i18next';
import { connect } from 'react-redux';
import { bindActionCreators } from '@reduxjs/toolkit';
import { bindTrigger, usePopupState } from 'material-ui-popup-state/hooks';

import Box from '@material-ui/core/Box';
import Button from '@material-ui/core/Button';
import Chip from '@material-ui/core/Chip';
import Dialog from '@material-ui/core/Dialog';
import DialogActions from '@material-ui/core/DialogActions';
import DialogContent from '@material-ui/core/DialogContent';
import DialogContentText from '@material-ui/core/DialogContentText';
import DialogTitle from '@material-ui/core/DialogTitle';
import Divider from '@material-ui/core/Divider';
import IconButton from '@material-ui/core/IconButton';
import ListItemIcon from '@material-ui/core/ListItemIcon';
import Menu from '@material-ui/core/Menu';
import MenuItem from '@material-ui/core/MenuItem';
import Typography from '@material-ui/core/Typography';
import { makeStyles } from '@material-ui/core/styles';

import Assignment from '@material-ui/icons/Assignment';
import Clear from '@material-ui/icons/Clear';
import Delete from '@material-ui/icons/Delete';
import FlightLand from '@material-ui/icons/FlightLand';
import FlightTakeoff from '@material-ui/icons/FlightTakeoff';
import GpsFixed from '@material-ui/icons/GpsFixed';
import MoreVert from '@material-ui/icons/MoreVert';
import PlayArrow from '@material-ui/icons/PlayArrow';
import PowerSettingsNew from '@material-ui/icons/PowerSettingsNew';
import Refresh from '@material-ui/icons/Refresh';
import Tune from '@material-ui/icons/Tune';

import { TooltipWithContainerFromContext as Tooltip } from '~/containerContext';

import Colors from '~/components/colors';
import FlightModeSelector from '~/components/uavs/FlightModeSelector';
import TakeoffSettingsPopover from '~/components/uavs/TakeoffSettingsPopover';

import {
  requestRemovalOfUAVsByIds,
  requestRemovalOfUAVsMarkedAsGone,
} from '~/features/uavs/actions';
import { openUAVDetailsDialog } from '~/features/uavs/details';
import {
  createUAVOperationThunks,
  getTakeOff,
  getTakeOffDiff,
} from '~/utils/messaging';
import { getPreferredCommunicationChannelIndex } from '~/features/mission/selectors';
import {
  getFlightModesOfSelectedUAVs,
  getUAVIdList,
} from '~/features/uavs/selectors';
import { updateAutoPanSettings, stopAutoPan } from '~/features/map/autopan';
import { showNotification } from '~/features/snackbar/slice';
import { MessageSemantics } from '~/features/snackbar/types';
import {
  changeTakeOffAlt,
  changeTakeOffAltDiff,
} from '~/features/uav-control/slice';
import { requestTerrainCalculation } from '~/features/terrain-safety/request';

const useStyles = makeStyles((theme) => ({
  group: {
    alignItems: 'center',
    display: 'flex',
    gap: theme.spacing(0.5),
  },

  groupLabel: {
    fontSize: '0.625rem',
    fontWeight: 600,
    letterSpacing: '0.1em',
    lineHeight: 1,
    marginBottom: theme.spacing(0.5),
    textTransform: 'uppercase',
    whiteSpace: 'nowrap',
  },

  section: {
    display: 'flex',
    flexDirection: 'column',
    justifyContent: 'center',
    margin: theme.spacing(0, 0.5),
  },

  // Sections of a full-size toolbar. The separator belongs to the section and
  // not between them, so that none is left dangling when the toolbar wraps.
  separatedSection: {
    borderLeft: `1px solid ${theme.palette.divider}`,
    boxSizing: 'border-box',
    display: 'inline-flex',
    margin: 0,
    maxWidth: '100%',
    minHeight: 48,
    padding: theme.spacing(0, 1),
    verticalAlign: 'top',
  },

  actionButton: {
    fontSize: '0.75rem',
    fontWeight: 600,
    whiteSpace: 'nowrap',
  },

  arm: {
    backgroundColor: Colors.warning,
    color: theme.palette.getContrastText(Colors.warning),

    '&:hover': {
      backgroundColor: Colors.seriousWarning,
    },
  },

  destructive: {
    color: Colors.error,
  },
}));

/**
 * Actions that are irreversible, that can spin the propellers up, or that would
 * drop an airborne aircraft out of the sky, and therefore ask before they run.
 * Keyed by the id used below.
 */
const CONFIRMABLE = new Set(['arm', 'disarm', 'reboot', 'shutdown', 'remove']);

/**
 * Flight-mode segment ids whose operation in `OPERATION_MAP` is named something
 * else. Every other segment id (qhover, qloiter, qland, qrtl, manual, fbwa,
 * guided) is already the operation name, so it needs no entry here.
 */
const MODE_OPERATIONS = {
  auto: 'automode',
  rth: 'returnToHome',
};

/**
 * Main toolbar for controlling the UAVs.
 */
// eslint-disable-next-line complexity
const UAVOperationsButtonGroup = ({
  broadcast,
  dispatch,
  flightModes,
  hideSeparators,
  openUAVDetailsDialog,
  requestRemovalOfUAVsByIds,
  requestRemovalOfUAVsMarkedAsGone,
  selectedUAVIds,
  size,
  t,
  autopan,
  changeAlt,
  changeAltDiff,
  takeoffAlts,
  takeoffAltDiff,
}) => {
  const classes = useStyles();
  const isSelectionEmpty = isEmpty(selectedUAVIds) && !broadcast;
  const isSelectionSingle = selectedUAVIds.length === 1 && !broadcast;
  const isCompact = size === 'small';
  const isFollowingSelection = selectedUAVIds[0] === autopan.uavid;

  const [pendingAction, setPendingAction] = React.useState(null);

  const takeoffSettingsPopupState = usePopupState({
    variant: 'popover',
    popupId: 'uav-takeoff-settings',
  });
  const overflowPopupState = usePopupState({
    variant: 'popover',
    popupId: 'uav-more-actions',
  });

  // Auto-pan does not survive a remount of the toolbar: the map would keep
  // following a UAV with nothing left to switch it off. Deliberately runs on
  // mount only, so the dependencies are not listed.
  const isAutoPanOnMount = React.useRef(autopan.isAutoPan);
  React.useEffect(() => {
    if (isAutoPanOnMount.current) {
      dispatch(stopAutoPan());
    }
  }, [dispatch]);

  const handleAutoPan = () => {
    const uavid = selectedUAVIds[0];
    if (autopan.isAutoPan && uavid === autopan.uavid) {
      dispatch(stopAutoPan());
      return;
    }

    dispatch(updateAutoPanSettings({ uavid, isAutoPan: true }));
  };

  const uavOperations = bindActionCreators(
    createUAVOperationThunks({
      getTargetedUAVIds(state) {
        return broadcast ? getUAVIdList(state) : selectedUAVIds;
      },

      getTransportOptions(state) {
        const result = {
          channel: getPreferredCommunicationChannelIndex(state),
        };

        if (broadcast) {
          result.broadcast = true;
          result.ignoreIds = true;
        }

        return result;
      },
    }),
    dispatch
  );

  const { reset, shutdown, turnMotorsOff, turnMotorsOn, takeOff, land } =
    uavOperations;

  const fontSize = isCompact ? 'small' : 'medium';
  const iconSize = size;

  // One handler for every mode segment, so the mode group has a single entry
  // point into the operation thunks. A segment id is the name of its operation,
  // which is why adding a mode needs no change here.
  const handleModeChange = (mode) => {
    const run = uavOperations[MODE_OPERATIONS[mode] ?? mode];
    if (run) {
      run();
    }
  };

  // "Calculate": the Takeoff input becomes the terrain-safety altitude of every
  // UAV (nothing is flown). The Takeoff button itself no longer changes it.
  const isTakeoffAltValid = Number.isFinite(takeoffAlts) && takeoffAlts > 0;
  const calculateTerrain = async () => {
    let body;
    try {
      body = await requestTerrainCalculation(takeoffAlts);
    } catch (error) {
      body = { status: 'error', error: String(error?.message ?? error) };
    }

    const messages = {
      ok: `Terrain calculated for ${takeoffAlts} m`,
      pending: `Terrain will be calculated for ${takeoffAlts} m once the Origin terrain is ready`,
    };
    dispatch(
      showNotification({
        message:
          messages[body.status] ??
          `Terrain calculation failed: ${body.error ?? 'unknown error'}`,
        semantics:
          body.status === 'ok'
            ? MessageSemantics.SUCCESS
            : body.status === 'pending'
              ? MessageSemantics.INFO
              : MessageSemantics.ERROR,
      })
    );
  };

  const removeUAVs = () => {
    if (isSelectionEmpty) {
      requestRemovalOfUAVsMarkedAsGone();
    } else {
      requestRemovalOfUAVsByIds(selectedUAVIds);
    }
  };

  // Shown next to the flight modes instead of in the overflow menu: arming is
  // part of every launch, and disarming has to be within reach right after it.
  const motorActions = [
    {
      id: 'arm',
      label: t('UAVOpButtonGrp.armMotors'),
      shortLabel: t('UAVOpButtonGrp.arm'),
      icon: <PlayArrow />,
      className: classes.arm,
      variant: 'contained',
      run: turnMotorsOn,
    },
    {
      id: 'disarm',
      label: t('UAVOpButtonGrp.disarmMotors'),
      shortLabel: t('UAVOpButtonGrp.disarm'),
      icon: <Clear />,
      variant: 'outlined',
      run: turnMotorsOff,
    },
  ];

  // Every overflow entry in one table, so the menu, the confirmation copy and
  // the handler cannot drift apart.
  const overflowActions = [
    {
      id: 'properties',
      label: t('UAVOpButtonGrp.properties'),
      icon: <Assignment fontSize='small' />,
      disabled: !isSelectionSingle,
      run: () => openUAVDetailsDialog(selectedUAVIds[0]),
    },
    { id: 'divider', divider: true },
    {
      id: 'reboot',
      label: t('UAVOpButtonGrp.reboot'),
      icon: <Refresh fontSize='small' htmlColor={Colors.error} />,
      disabled: isSelectionEmpty,
      danger: true,
      run: reset,
    },
    {
      id: 'shutdown',
      label: t('UAVOpButtonGrp.powerOff'),
      icon: <PowerSettingsNew fontSize='small' htmlColor={Colors.error} />,
      disabled: isSelectionEmpty,
      danger: true,
      run: shutdown,
    },
    {
      id: 'remove',
      label: isSelectionEmpty
        ? t('UAVOpButtonGrp.removeItemsMarkedGone')
        : t('UAVOpButtonGrp.removeSelectedItems'),
      icon: <Delete fontSize='small' />,
      run: removeUAVs,
    },
  ];

  const runAction = (action) => {
    overflowPopupState.close();
    if (CONFIRMABLE.has(action.id)) {
      setPendingAction(action);
    } else {
      action.run();
    }
  };

  const confirmPendingAction = () => {
    pendingAction?.run();
    setPendingAction(null);
  };

  const tools = (
    <>
      <Tooltip
        content={
          isSelectionSingle
            ? t('UAVOpButtonGrp.autoPan')
            : t('UAVOpButtonGrp.autoPanNeedsOne')
        }
      >
        <Box>
          <IconButton
            aria-label={t('UAVOpButtonGrp.autoPan')}
            aria-pressed={isFollowingSelection}
            color={isFollowingSelection ? 'primary' : 'default'}
            disabled={!isSelectionSingle}
            size={iconSize}
            onClick={handleAutoPan}
          >
            <GpsFixed fontSize={fontSize} />
          </IconButton>
        </Box>
      </Tooltip>

      <Tooltip content={t('UAVOpButtonGrp.takeoffSettings')}>
        <IconButton
          aria-label={t('UAVOpButtonGrp.takeoffSettings')}
          size={iconSize}
          {...bindTrigger(takeoffSettingsPopupState)}
        >
          <Tune fontSize={fontSize} />
        </IconButton>
      </Tooltip>

      <Tooltip content={t('UAVOpButtonGrp.more')}>
        <IconButton
          aria-label={t('UAVOpButtonGrp.more')}
          size={iconSize}
          {...bindTrigger(overflowPopupState)}
        >
          <MoreVert fontSize={fontSize} />
        </IconButton>
      </Tooltip>
    </>
  );

  const sectionClass = clsx(
    classes.section,
    !hideSeparators && classes.separatedSection
  );

  return (
    <>
      {!isCompact && (
        <Box className={sectionClass}>
          <Typography
            className={classes.groupLabel}
            color='textSecondary'
            component='span'
            variant='caption'
          >
            {t('UAVOpButtonGrp.selection')}
          </Typography>
          <Chip
            label={
              broadcast
                ? t('UAVOpButtonGrp.broadcast')
                : t('UAVOpButtonGrp.selectionCount', {
                    count: selectedUAVIds.length,
                  })
            }
            size='small'
            variant='outlined'
          />
        </Box>
      )}

      <Box className={sectionClass}>
        {!isCompact && (
          <Typography
            className={classes.groupLabel}
            color='textSecondary'
            component='span'
            variant='caption'
          >
            {t('UAVOpButtonGrp.flight')}
          </Typography>
        )}
        <Box className={classes.group}>
          <Tooltip
            content={
              isSelectionEmpty
                ? t('UAVOpButtonGrp.selectFirst')
                : t('UAVOpButtonGrp.takeOff')
            }
          >
            <Box>
              {isCompact ? (
                <IconButton
                  aria-label={t('UAVOpButtonGrp.takeOff')}
                  disabled={isSelectionEmpty}
                  size={iconSize}
                  onClick={takeOff}
                >
                  <FlightTakeoff fontSize={fontSize} />
                </IconButton>
              ) : (
                <Button
                  className={classes.actionButton}
                  disabled={isSelectionEmpty}
                  size='small'
                  startIcon={<FlightTakeoff />}
                  variant='outlined'
                  onClick={takeOff}
                >
                  {t('UAVOpButtonGrp.takeOff')}
                </Button>
              )}
            </Box>
          </Tooltip>

          <Tooltip
            content={
              isSelectionEmpty
                ? t('UAVOpButtonGrp.selectFirst')
                : t('UAVOpButtonGrp.land')
            }
          >
            <Box>
              {isCompact ? (
                <IconButton
                  aria-label={t('UAVOpButtonGrp.land')}
                  disabled={isSelectionEmpty}
                  size={iconSize}
                  onClick={land}
                >
                  <FlightLand fontSize={fontSize} />
                </IconButton>
              ) : (
                <Button
                  className={classes.actionButton}
                  disabled={isSelectionEmpty}
                  size='small'
                  startIcon={<FlightLand />}
                  variant='outlined'
                  onClick={land}
                >
                  {t('UAVOpButtonGrp.land')}
                </Button>
              )}
            </Box>
          </Tooltip>
        </Box>
      </Box>

      <Box className={sectionClass}>
        <FlightModeSelector
          disabled={isSelectionEmpty}
          mixed={flightModes.mixed}
          showLabel={!isCompact}
          size={size}
          value={flightModes.mode}
          onChange={handleModeChange}
        >
          <Box className={classes.group}>
            {motorActions.map((action) => (
              <Tooltip
                key={action.id}
                content={
                  isSelectionEmpty
                    ? t('UAVOpButtonGrp.selectFirst')
                    : action.label
                }
              >
                <Box>
                  {isCompact ? (
                    <IconButton
                      aria-label={action.label}
                      className={action.className}
                      disabled={isSelectionEmpty}
                      size={iconSize}
                      onClick={() => runAction(action)}
                    >
                      {action.icon}
                    </IconButton>
                  ) : (
                    <Button
                      disableElevation
                      className={clsx(classes.actionButton, action.className)}
                      disabled={isSelectionEmpty}
                      size='small'
                      startIcon={action.icon}
                      variant={action.variant}
                      onClick={() => runAction(action)}
                    >
                      {action.shortLabel}
                    </Button>
                  )}
                </Box>
              </Tooltip>
            ))}
          </Box>
        </FlightModeSelector>
      </Box>

      {hideSeparators ? (
        tools
      ) : (
        <Box className={sectionClass}>
          <Box className={classes.group}>{tools}</Box>
        </Box>
      )}

      <TakeoffSettingsPopover
        altitude={takeoffAlts}
        altitudeDifference={takeoffAltDiff}
        isAltitudeValid={isTakeoffAltValid}
        popupState={takeoffSettingsPopupState}
        onCalculateTerrain={calculateTerrain}
        onChangeAltitude={changeAlt}
        onChangeAltitudeDifference={changeAltDiff}
      />

      <Menu
        anchorEl={overflowPopupState.anchorEl}
        anchorOrigin={{ vertical: 'bottom', horizontal: 'right' }}
        getContentAnchorEl={null}
        open={overflowPopupState.isOpen}
        transformOrigin={{ vertical: 'top', horizontal: 'right' }}
        onClose={overflowPopupState.close}
      >
        {overflowActions.map((action) =>
          action.divider ? (
            <Divider key={action.id} />
          ) : (
            <MenuItem
              key={action.id}
              disabled={action.disabled}
              onClick={() => runAction(action)}
            >
              <ListItemIcon style={{ minWidth: 36 }}>
                {action.icon}
              </ListItemIcon>
              <Typography
                className={action.danger ? classes.destructive : undefined}
                variant='inherit'
              >
                {action.label}
              </Typography>
            </MenuItem>
          )
        )}
      </Menu>

      <Dialog
        maxWidth='xs'
        open={Boolean(pendingAction)}
        onClose={() => setPendingAction(null)}
      >
        <DialogTitle>
          {broadcast
            ? t('UAVOpButtonGrp.confirmTitleBroadcast', {
                action: pendingAction?.label ?? '',
              })
            : t('UAVOpButtonGrp.confirmTitle', {
                action: pendingAction?.label ?? '',
                count: selectedUAVIds.length,
              })}
        </DialogTitle>
        <DialogContent>
          <DialogContentText>
            {t(`UAVOpButtonGrp.confirmBody.${pendingAction?.id ?? 'generic'}`, {
              defaultValue: t('UAVOpButtonGrp.confirmBody.generic'),
            })}
          </DialogContentText>
          {!broadcast && selectedUAVIds.length > 0 && (
            <Typography color='textSecondary' variant='caption'>
              {selectedUAVIds.join(' \u00B7 ')}
            </Typography>
          )}
        </DialogContent>
        <DialogActions>
          {/* A second Enter or Space right after pressing Arm must not arm. */}
          <Button
            autoFocus={pendingAction?.id === 'arm'}
            onClick={() => setPendingAction(null)}
          >
            {t('UAVOpButtonGrp.cancel')}
          </Button>
          <Button
            autoFocus={pendingAction?.id !== 'arm'}
            style={{ color: Colors.error }}
            onClick={confirmPendingAction}
          >
            {pendingAction?.label ?? ''}
          </Button>
        </DialogActions>
      </Dialog>
    </>
  );
};

UAVOperationsButtonGroup.propTypes = {
  autopan: PropTypes.shape({
    isAutoPan: PropTypes.bool,
    uavid: PropTypes.string,
  }),
  broadcast: PropTypes.bool,
  dispatch: PropTypes.func,
  flightModes: PropTypes.shape({
    mixed: PropTypes.bool,
    mode: PropTypes.string,
    perUAV: PropTypes.array,
  }),
  openUAVDetailsDialog: PropTypes.func,
  requestRemovalOfUAVsByIds: PropTypes.func,
  requestRemovalOfUAVsMarkedAsGone: PropTypes.func,
  selectedUAVIds: PropTypes.arrayOf(PropTypes.string),
  hideSeparators: PropTypes.bool,
  size: PropTypes.oneOf(['small', 'medium']),
  t: PropTypes.func,
  changeAlt: PropTypes.func,
  changeAltDiff: PropTypes.func,
  takeoffAlts: PropTypes.number,
  takeoffAltDiff: PropTypes.number,
};

export default connect(
  // mapStateToProps
  (state) => ({
    autopan: state.map.autopan,
    flightModes: getFlightModesOfSelectedUAVs(state),
    takeoffAlts: getTakeOff(state),
    takeoffAltDiff: getTakeOffDiff(state),
  }),
  // mapDispatchToProps
  (dispatch) => ({
    ...bindActionCreators(
      {
        openUAVDetailsDialog,
        requestRemovalOfUAVsMarkedAsGone,
        requestRemovalOfUAVsByIds,
      },
      dispatch
    ),
    changeAlt(alt) {
      dispatch(changeTakeOffAlt(alt));
    },
    changeAltDiff(diff) {
      dispatch(changeTakeOffAltDiff(diff));
    },
    dispatch,
  })
)(withTranslation()(UAVOperationsButtonGroup));
