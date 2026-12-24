/**
 * @file "Auto plan" dialog of the "Same plan for all UAVs" panel.
 *
 * Asks the server's auto planner (`X-PLAN-MISSION`, action `autoplan`,
 * Xag-Server auto_planner.py) for one plan per selected UAV:
 *   1. VTOL_TAKEOFF where the UAV is parked,
 *   2. WAYPOINT `wp_distance_m` ahead along the heading,
 *   3. LOITER_UNLIM on a ring of its own, fanned out ahead,
 * each UAV a height step higher, with a launch order and delays.
 *
 * The planner only reads telemetry (position, heading, wind). Nothing is sent
 * to a UAV from here: the plan is shown on the map and in the panel, and goes
 * to the flight controllers only through the panel's Write button.
 */

import PropTypes from 'prop-types';
import React, { useEffect, useState } from 'react';
import { useDispatch, useSelector } from 'react-redux';
import {
  Box,
  Button,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  TextField,
  Typography,
} from '@material-ui/core';
import ToggleButton from '@material-ui/lab/ToggleButton';
import ToggleButtonGroup from '@material-ui/lab/ToggleButtonGroup';

import { planColor, planUavIds } from '~/features/mission-plan/plan';
import { setAutoPlan } from '~/features/mission-plan/slice';
import { showNotification } from '~/features/snackbar/slice';
import { MessageSemantics } from '~/features/snackbar/types';
import messageHub from '~/message-hub';

import { cell, headCell, numberCell, tableStyle } from './common';

/** The planner can take up to ~40 s (server time budget). */
const PLAN_TIMEOUT_S = 60;

const FIELDS = [
  [
    'wpDistance',
    'WP distance (m)',
    'Distance from the takeoff point to the waypoint, along the heading',
  ],
  ['wpRadius', 'WP radius (m)', 'WAYPOINT acceptance radius (param 2)'],
  [
    'loiterRadius',
    'Loiter radius (m)',
    'LOITER_UNLIM radius; the planner picks CW or CCW per UAV',
  ],
  ['baseAlt', 'Base alt (m)', 'Altitude of the lowest UAV (relative to home)'],
  [
    'heightStep',
    'Height step (m)',
    'Each further UAV (in UAV id order) flies this much higher',
  ],
  ['cruise', 'Cruise (m/s)', 'Airspeed the planner models the flight with'],
  [
    'roll',
    'Roll limit (°)',
    'Bank angle limit the planner models the turns with',
  ],
];

const initialForm = (settings) => ({
  headingMode: 'manual',
  heading: 0,
  wpDistance: 350,
  wpRadius: settings.wpRadius ?? 90,
  loiterRadius: 300,
  baseAlt: settings.defaultAlt ?? 100,
  heightStep: settings.heightStep ?? 20,
  cruise: 18,
  roll: 30,
});

const AutoPlanDialog = ({ open, uavIds, onClose }) => {
  const dispatch = useDispatch();
  const settings = useSelector((state) => state.missionPlan.settings);
  const [form, setForm] = useState(() => initialForm(settings));
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState(null); // { reasons, warnings }

  // A fresh dialog each time it opens: no reasons left over from last time
  useEffect(() => {
    if (open) {
      setFailure(null);
    }
  }, [open]);

  const set = (key) => (event) => {
    const { value } = event.target;
    setForm((f) => ({ ...f, [key]: value }));
  };

  const number = (key) => Number.parseFloat(form[key]);
  const invalid =
    FIELDS.some(([key]) => !Number.isFinite(number(key))) ||
    (form.headingMode === 'manual' && !Number.isFinite(number('heading')));

  const generate = async () => {
    setBusy(true);
    setFailure(null);
    try {
      const response = await messageHub.sendMessage(
        {
          type: 'X-PLAN-MISSION',
          action: 'autoplan',
          // eslint-disable-next-line camelcase
          uav_ids: uavIds,
          settings: {
            /* eslint-disable camelcase */
            heading_mode: form.headingMode,
            heading_deg: form.headingMode === 'manual' ? number('heading') : 0,
            wp_distance_m: number('wpDistance'),
            wp_radius_m: number('wpRadius'),
            loiter_radius_m: number('loiterRadius'),
            base_alt: number('baseAlt'),
            height_step: number('heightStep'),
            va_cruise: number('cruise'),
            roll_limit_deg: number('roll'),
            /* eslint-enable camelcase */
          },
        },
        { timeout: PLAN_TIMEOUT_S }
      );
      if (response?.body?.error) {
        throw new Error(response.body.error);
      }

      const result = response?.body?.result ?? {};
      if (!result.ok) {
        setFailure({
          reasons: result.reasons?.length
            ? result.reasons
            : ['The planner gave no plan'],
          warnings: result.warnings ?? [],
        });
        return;
      }

      dispatch(
        setAutoPlan({
          uavIds: [...uavIds],
          plans: result.plans,
          summary: result.summary,
          warnings: result.warnings ?? [],
        })
      );
      dispatch(
        showNotification({
          message:
            `Auto plan ready for UAV ${uavIds.join(', ')} — nothing was sent to the UAVs. ` +
            'Check it on the map, then use Write.',
          semantics: result.warnings?.length
            ? MessageSemantics.WARNING
            : MessageSemantics.SUCCESS,
        })
      );
      onClose();
    } catch (error) {
      setFailure({
        reasons: [`Planner request failed: ${error.message}`],
        warnings: [],
      });
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog open={open} maxWidth='sm' onClose={busy ? undefined : onClose}>
      <DialogTitle>Auto plan for UAV {uavIds.join(', ')}</DialogTitle>
      <DialogContent>
        <Typography gutterBottom variant='body2'>
          Each UAV gets VTOL takeoff where it is parked → waypoint ahead →
          unlimited loiter on a ring of its own. Position, heading and wind are
          read from the UAVs. Nothing is sent to a UAV here; the plan goes to
          the UAVs only through Write.
        </Typography>

        <Box
          style={{
            display: 'flex',
            alignItems: 'flex-end',
            gap: 12,
            margin: '12px 0 4px',
          }}
        >
          <ToggleButtonGroup
            exclusive
            size='small'
            value={form.headingMode}
            aria-label='Heading'
            onChange={(_event, value) =>
              value && setForm((f) => ({ ...f, headingMode: value }))
            }
          >
            <ToggleButton
              value='manual'
              style={{ textTransform: 'none', padding: '4px 12px' }}
              title='Every UAV heads the same way: the heading typed here'
            >
              Heading for all
            </ToggleButton>
            <ToggleButton
              value='nose'
              style={{ textTransform: 'none', padding: '4px 12px' }}
              title='Each UAV heads the way its nose points now (from its telemetry)'
            >
              Each UAV’s nose
            </ToggleButton>
          </ToggleButtonGroup>
          {form.headingMode === 'manual' && (
            <TextField
              label='Heading (°)'
              type='number'
              value={form.heading}
              style={{ width: 100 }}
              InputLabelProps={{ shrink: true }}
              inputProps={{ style: { fontSize: 13 }, min: 0, max: 359 }}
              onChange={set('heading')}
            />
          )}
        </Box>

        <Box
          style={{ display: 'flex', flexWrap: 'wrap', gap: 12, marginTop: 12 }}
        >
          {FIELDS.map(([key, label, title]) => (
            <TextField
              key={key}
              label={label}
              title={title}
              type='number'
              value={form[key]}
              style={{ width: 118 }}
              InputLabelProps={{ shrink: true }}
              inputProps={{ style: { fontSize: 13 } }}
              onChange={set(key)}
            />
          ))}
        </Box>

        {failure && (
          <Box style={{ marginTop: 12 }}>
            <Typography variant='body2' color='error'>
              No plan:
            </Typography>
            {failure.reasons.map((r) => (
              <Typography key={r} variant='body2' color='error'>
                • {r}
              </Typography>
            ))}
            {failure.warnings.map((w) => (
              <Typography key={w} variant='body2' style={{ color: '#ff9100' }}>
                • {w}
              </Typography>
            ))}
          </Box>
        )}
      </DialogContent>
      <DialogActions>
        <Button disabled={busy} onClick={onClose}>
          Cancel
        </Button>
        <Button
          color='primary'
          variant='contained'
          disabled={busy || invalid || uavIds.length === 0}
          startIcon={
            busy ? <CircularProgress size={16} color='inherit' /> : undefined
          }
          onClick={generate}
        >
          {busy ? 'Planning…' : 'Generate'}
        </Button>
      </DialogActions>
    </Dialog>
  );
};

const ll = (item) =>
  item ? `${item.lat.toFixed(6)}, ${item.lon.toFixed(6)}` : '';

/**
 * Read-only view of the active auto plan: one row per UAV in launch order,
 * then the planner's summary and warnings. To change it, generate it again.
 */
export const AutoPlanTable = ({ autoPlan, connectedIds }) => {
  const { summary = {}, byUav, warnings = [] } = autoPlan;
  const rows = summary.uavs ?? [];
  const ids = planUavIds(autoPlan.uavIds);
  const wind = summary.wind ?? {};
  const first = rows[0]?.launch_s ?? 0;

  return (
    <Box style={{ overflowX: 'auto', marginTop: 4 }}>
      <table style={tableStyle}>
        <thead>
          <tr style={{ textAlign: 'left' }}>
            <th style={headCell}>Launch</th>
            <th style={headCell}>UAV</th>
            <th style={{ ...headCell, textAlign: 'right' }}>Delay s</th>
            <th style={{ ...headCell, textAlign: 'right' }}>Alt m</th>
            <th style={headCell}>1 VTOL_TAKEOFF</th>
            <th style={headCell}>2 WAYPOINT</th>
            <th style={headCell}>3 LOITER_UNLIM centre</th>
            <th style={headCell}>Dir</th>
            <th style={{ ...headCell, textAlign: 'right' }}>In loiter s</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((row, k) => {
            const items = byUav[row.id] ?? [];
            const connected = connectedIds.includes(row.id);
            return (
              <tr key={row.id} style={{ opacity: connected ? 1 : 0.5 }}>
                <td style={cell}>{k + 1}</td>
                <td
                  style={cell}
                  title={
                    connected ? undefined : 'Not connected: will not be written'
                  }
                >
                  <span
                    style={{
                      display: 'inline-flex',
                      alignItems: 'center',
                      gap: 6,
                    }}
                  >
                    <span
                      style={{
                        width: 10,
                        height: 10,
                        borderRadius: '50%',
                        background: planColor(row.id, ids),
                        border: '1px solid rgba(0, 0, 0, 0.6)',
                      }}
                    />
                    {`UAV ${row.id}`}
                    {!connected && ' (not connected)'}
                  </span>
                </td>
                <td style={numberCell}>
                  {k === 0 ? '0' : `+${Math.round(row.launch_s - first)}`}
                </td>
                <td style={numberCell}>{Math.round(row.alt)}</td>
                <td style={cell}>{ll(items[0])}</td>
                <td
                  style={cell}
                  title={
                    items[1] ? `Acceptance radius ${items[1].p2} m` : undefined
                  }
                >
                  {ll(items[1])}
                </td>
                <td style={cell}>{ll(items[2])}</td>
                <td
                  style={cell}
                  title={
                    items[2] ? `Radius ${items[2].p3} (+ CW, − CCW)` : undefined
                  }
                >
                  {row.direction}
                </td>
                <td style={numberCell}>
                  {Math.round(row.loiter_entry_s - first)}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>

      <Typography variant='body2' style={{ margin: '6px 4px 0', fontSize: 12 }}>
        {summary.heading_mode === 'nose'
          ? 'Each UAV’s own nose heading'
          : `Heading ${summary.heading_deg}° for all`}
        {` · WP ${summary.wp_distance_m} m ahead · loiter ${summary.loiter_radius_m} m`}
        {summary.loiter_radius_flown_m
          ? ` (flown ≈ ${summary.loiter_radius_flown_m} m)`
          : ''}
        {' · wind '}
        {wind.reported_by
          ? `${wind.speed} m/s from ${wind.from_deg}° (${wind.reported_by} UAV${wind.reported_by === 1 ? '' : 's'})`
          : 'not reported (planned calm)'}
      </Typography>
      <Typography variant='body2' style={{ margin: '2px 4px 0', fontSize: 12 }}>
        {summary.worst_index === null || summary.worst_index === undefined
          ? 'Single UAV: no pair to separate'
          : `Separation index ${summary.worst_index} (≥ 1 = every pair clear, all the way into the loiters)`}
        {summary.closest_ring_gap_m
          ? ` · closest rings ${summary.closest_ring_gap_m} m apart`
          : ''}
        {` · all loitering ≈ ${Math.round((summary.all_loitering_s ?? 0) - first)} s after the first launch`}
      </Typography>
      <Typography
        variant='body2'
        style={{ margin: '2px 4px 0', fontSize: 12, opacity: 0.8 }}
      >
        Launch order and delays are advice: start each UAV’s AUTO mission
        yourself, in this order, after the delay shown. The separation assumes
        it.
      </Typography>
      {warnings.map((w) => (
        <Typography
          key={w}
          variant='body2'
          style={{ margin: '2px 4px 0', fontSize: 12, color: '#ff9100' }}
        >
          ⚠ {w}
        </Typography>
      ))}
    </Box>
  );
};

AutoPlanTable.propTypes = {
  autoPlan: PropTypes.object.isRequired,
  connectedIds: PropTypes.arrayOf(PropTypes.string).isRequired,
};

AutoPlanDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  uavIds: PropTypes.arrayOf(PropTypes.string).isRequired,
  onClose: PropTypes.func.isRequired,
};

export default AutoPlanDialog;
