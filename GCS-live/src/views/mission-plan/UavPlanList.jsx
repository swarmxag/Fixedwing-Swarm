/**
 * @file "Plan per UAV" overview of the Auto mission editor: one row per UAV
 * with its plan colour, a short summary, an Edit button and a map visibility
 * toggle. The plan being edited is drawn solid on the map; the plans shown
 * with the eye are drawn dashed beside it, for reference, so a new plan can
 * be kept clear of the ones already made.
 */

import PropTypes from 'prop-types';
import React, { useMemo } from 'react';
import { useDispatch, useSelector } from 'react-redux';
import { Box, Button, IconButton, Tooltip, Typography } from '@material-ui/core';
import { alpha, makeStyles } from '@material-ui/core/styles';
import Edit from '@material-ui/icons/Edit';
import Visibility from '@material-ui/icons/Visibility';
import VisibilityOff from '@material-ui/icons/VisibilityOff';

import { planColor, planSummary, planUavIds } from '~/features/mission-plan/plan';
import { setEditUav, setHiddenPlans, togglePlanHidden } from '~/features/mission-plan/slice';
import { getUAVIdList } from '~/features/uavs/selectors';

import { SectionTitle, Toolbar } from './common';

const EMPTY = [];

const useStyles = makeStyles((theme) => ({
  list: {
    border: '1px solid rgba(128, 128, 128, 0.35)',
    borderRadius: 4,
    overflow: 'hidden',
  },
  row: {
    display: 'flex',
    alignItems: 'center',
    gap: 10,
    padding: '3px 4px 3px 10px',
    cursor: 'pointer',
    borderLeft: '3px solid transparent',
    '&:not(:last-child)': {
      borderBottom: '1px solid rgba(128, 128, 128, 0.2)',
    },
    '&:hover': {
      background: theme.palette.action.hover,
    },
  },
  editing: {
    borderLeftColor: theme.palette.primary.main,
    background: alpha(theme.palette.primary.main, 0.12),
    '&:hover': {
      background: alpha(theme.palette.primary.main, 0.16),
    },
  },
  swatch: {
    width: 12,
    height: 12,
    borderRadius: '50%',
    flexShrink: 0,
    border: '1px solid rgba(0, 0, 0, 0.6)',
  },
  name: {
    fontWeight: 600,
    fontSize: 13,
    minWidth: 52,
  },
  summary: {
    flex: 1,
    fontSize: 12,
    opacity: 0.75,
    whiteSpace: 'nowrap',
    overflow: 'hidden',
    textOverflow: 'ellipsis',
  },
  badge: {
    fontSize: 11,
    fontWeight: 600,
    letterSpacing: 0.3,
    textTransform: 'uppercase',
    color: theme.palette.primary.main,
    width: 64,
    textAlign: 'center',
  },
  editButton: {
    width: 64,
    textTransform: 'none',
    padding: '1px 8px',
  },
  hidden: {
    opacity: 0.45,
  },
}));

const describe = (summary) => {
  if (!summary) {
    return 'No plan yet';
  }

  const parts = [`${summary.count} item${summary.count === 1 ? '' : 's'}`, `${(summary.lengthM / 1000).toFixed(2)} km`];
  if (summary.minAlt !== null) {
    parts.push(
      summary.minAlt === summary.maxAlt ? `${summary.minAlt} m` : `${summary.minAlt}–${summary.maxAlt} m`
    );
  }

  return parts.join(' · ');
};

/** Wrapper so a tooltip still shows on a disabled button. */
const Tip = ({ title, children }) => (
  <Tooltip arrow title={title} enterDelay={400}>
    <span style={{ display: 'inline-flex' }}>{children}</span>
  </Tooltip>
);

Tip.propTypes = { title: PropTypes.node.isRequired, children: PropTypes.node };

const UavPlanList = ({ staleIds = EMPTY }) => {
  const classes = useStyles();
  const dispatch = useDispatch();
  const allUavIds = useSelector(getUAVIdList);
  const byUav = useSelector((state) => state.missionPlan.byUav);
  const editUavId = useSelector((state) => state.missionPlan.editUavId);
  const hidden = useSelector((state) => state.missionPlan.hiddenPlans ?? EMPTY);

  const ids = useMemo(() => planUavIds(allUavIds), [allUavIds]);
  const rows = useMemo(
    () =>
      ids.map((id) => ({
        id,
        color: planColor(id, ids),
        summary: planSummary(byUav[id]),
      })),
    [ids, byUav]
  );

  // Plans that can be shown or hidden: every other UAV that has a plan
  const others = rows.filter((r) => r.summary && r.id !== editUavId).map((r) => r.id);
  const anyHidden = others.some((id) => hidden.includes(id));
  const anyShown = others.some((id) => !hidden.includes(id));

  return (
    <Box>
      <Toolbar
        style={{ marginTop: 4 }}
        right={
          <Box style={{ display: 'flex', gap: 4 }}>
            <Tip title='Draw every UAV’s plan on the map'>
              <Button
                size='small'
                style={{ textTransform: 'none' }}
                startIcon={<Visibility fontSize='small' />}
                disabled={!anyHidden}
                onClick={() => dispatch(setHiddenPlans([]))}
              >
                Show all
              </Button>
            </Tip>
            <Tip title='Draw only the plan being edited'>
              <Button
                size='small'
                style={{ textTransform: 'none' }}
                startIcon={<VisibilityOff fontSize='small' />}
                disabled={!anyShown}
                onClick={() => dispatch(setHiddenPlans(others))}
              >
                Hide others
              </Button>
            </Tip>
          </Box>
        }
      >
        <SectionTitle>UAV plans</SectionTitle>
      </Toolbar>

      {rows.length === 0 ? (
        <Typography variant='body2' style={{ margin: 8, opacity: 0.8 }}>
          No UAV connected. Connect a UAV to make a plan for it.
        </Typography>
      ) : (
        <Box className={classes.list}>
          {rows.map(({ id, color, summary }) => {
            const editing = id === editUavId;
            const isHidden = !editing && hidden.includes(id);
            const stale = staleIds.includes(id);
            const eyeTip = editing
              ? 'The plan being edited is always shown'
              : summary === null
                ? 'Nothing to show yet'
                : isHidden
                  ? `Show UAV ${id}’s plan on the map`
                  : `Hide UAV ${id}’s plan from the map`;
            return (
              <Box
                key={id}
                className={`${classes.row} ${editing ? classes.editing : ''}`}
                onClick={() => !editing && dispatch(setEditUav(id))}
              >
                <span className={`${classes.swatch} ${isHidden ? classes.hidden : ''}`} style={{ background: color }} />
                <span className={classes.name}>UAV {id}</span>
                <span className={classes.summary}>
                  {describe(summary)}
                  {stale && (
                    <Typography component='span' color='error' style={{ fontSize: 12 }}>
                      {' · from an earlier session'}
                    </Typography>
                  )}
                </span>
                {editing ? (
                  <span className={classes.badge}>Editing</span>
                ) : (
                  <Button
                    size='small'
                    variant='outlined'
                    color='primary'
                    className={classes.editButton}
                    startIcon={<Edit style={{ fontSize: 14 }} />}
                    onClick={(e) => {
                      e.stopPropagation();
                      dispatch(setEditUav(id));
                    }}
                  >
                    {summary ? 'Edit' : 'Plan'}
                  </Button>
                )}
                <Tip title={eyeTip}>
                  <IconButton
                    size='small'
                    aria-label={eyeTip}
                    disabled={editing || !summary}
                    onClick={(e) => {
                      e.stopPropagation();
                      dispatch(togglePlanHidden(id));
                    }}
                  >
                    {isHidden ? <VisibilityOff fontSize='small' /> : <Visibility fontSize='small' />}
                  </IconButton>
                </Tip>
              </Box>
            );
          })}
        </Box>
      )}

      <Typography variant='caption' component='p' style={{ margin: '4px 2px 0', opacity: 0.75 }}>
        On the map, the plan being edited is a solid line; the other UAVs’ plans are dashed lines in their own
        colour, for reference only.
      </Typography>
    </Box>
  );
};

UavPlanList.propTypes = {
  staleIds: PropTypes.arrayOf(PropTypes.string),
};

export default UavPlanList;
