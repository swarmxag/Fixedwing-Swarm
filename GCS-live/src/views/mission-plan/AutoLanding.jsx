/**
 * @file Landing part of the auto plan ("Same plan for all UAVs" panel).
 *
 * "Landing" asks the server's landing planner (`X-PLAN-MISSION`, action
 * `landplan`, Xag-Server landing_planner.py) for items 4-8 of each UAV's
 * auto plan:
 *   4. DO_LAND_START at the land point ("Land" jumps here),
 *   5-7. WAYPOINT A, B, C: a rectangular circuit stepping down to the final
 *        altitude, one nested lane per UAV,
 *   8. VTOL_LAND at the UAV's own land point,
 * with the landing order (lowest UAV first), the least gap between two
 * "Land" presses and, per UAV, the safe arc of its loiter ring to start from.
 *
 * Nothing is sent to a UAV from here. The landing items go to the UAVs only
 * through Write (with the rest of the auto plan). "Land" (per UAV, in the
 * table) only makes item 4 the current mission item, through the panel's
 * normal "Go to item" confirm: it never changes a mode.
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
import FlightLand from '@material-ui/icons/FlightLand';

import {
  bearingDeg,
  distanceM,
  planColor,
  planUavIds,
} from '~/features/mission-plan/plan';
import {
  landingStartIndex,
  setAutoLanding,
} from '~/features/mission-plan/slice';
import { showNotification } from '~/features/snackbar/slice';
import { MessageSemantics } from '~/features/snackbar/types';
import { getUAVIdToStateMapping } from '~/features/uavs/selectors';
import messageHub from '~/message-hub';

import { cell, headCell, numberCell, tableStyle } from './common';

const PLAN_TIMEOUT_S = 60;

export const LAND_START_COMMAND = 'DO_LAND_START';

/**
 * Where the landing sits in a UAV's auto plan (which can be edited by hand):
 * `land` = seq of its DO_LAND_START ("Land" jumps there), `loiter` = seq of
 * the last LOITER_UNLIM before it ("Abort" goes back there), each 1-based as
 * on the UAV or null; `takeoff` / `loiterItem` = the items themselves.
 */
export const autoLandingSeqs = (items = []) => {
  const start = landingStartIndex(items);
  const before = start < 0 ? items : items.slice(0, start);
  let loiter = -1;
  for (const [i, item] of before.entries()) {
    if (item.command === 'LOITER_UNLIM') {
      loiter = i;
    }
  }

  return {
    land: start < 0 ? null : start + 1,
    loiter: loiter < 0 ? null : loiter + 1,
    takeoff: before.find((item) => item.command === 'VTOL_TAKEOFF') ?? null,
    loiterItem: loiter < 0 ? null : before[loiter],
  };
};

/** How far from its ring a UAV may be and still count as loitering on it, m */
const ON_RING_TOL_M = 120;

const FIELDS = [
  [
    'finalAlt',
    'Final alt (m)',
    'Height of the whole final leg (relative to home)',
  ],
  [
    'finalLen',
    'Final length (m)',
    'Straight final from the last corner to the land point (at least 350 m)',
  ],
  [
    'laneSpacing',
    'Lane spacing (m)',
    '0 = automatic (the separation minimum with buffers, 140 m)',
  ],
  [
    'landOffset',
    'Land offset (m)',
    'Moves the land points along the final heading (+ = upwind of the pads)',
  ],
  ['cruise', 'Cruise (m/s)', 'Airspeed the planner models the flight with'],
  [
    'roll',
    'Roll limit (°)',
    'Bank angle limit the planner models the turns with',
  ],
];

const initialForm = () => ({
  headingMode: 'wind',
  heading: 0,
  finalAlt: 40,
  finalLen: 400,
  laneSpacing: 0,
  landOffset: 0,
  cruise: 18,
  roll: 30,
});

/** The landing planner's input, from the auto plan in the panel. */
const landingInput = (autoPlan) =>
  planUavIds(autoPlan.uavIds)
    .filter((id) => autoPlan.byUav[id])
    .map((id) => {
      const { takeoff, loiterItem: loiter } = autoLandingSeqs(
        autoPlan.byUav[id]
      );
      if (!takeoff || !loiter) {
        throw new Error(
          `UAV ${id}: its auto plan needs a VTOL_TAKEOFF and a LOITER_UNLIM before the landing`
        );
      }

      return {
        id,
        pad: { lat: takeoff.lat, lon: takeoff.lon },
        loiter: {
          lat: loiter.lat,
          lon: loiter.lon,
          radius: loiter.p3,
          alt: loiter.alt,
        },
        // eslint-disable-next-line camelcase
        radius_flown: autoPlan.summary?.loiter_radius_flown_m ?? null,
      };
    });

export const LandingDialog = ({ open, autoPlan, onClose }) => {
  const dispatch = useDispatch();
  const wpRadius = useSelector(
    (state) => state.missionPlan.settings.wpRadius ?? 90
  );
  const [form, setForm] = useState(initialForm);
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState(null); // { reasons, warnings }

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
          action: 'landplan',
          uavs: landingInput(autoPlan),
          settings: {
            /* eslint-disable camelcase */
            heading_mode: form.headingMode,
            heading_deg: form.headingMode === 'manual' ? number('heading') : 0,
            fallback_heading_deg: autoPlan.summary?.heading_deg ?? null,
            final_alt: number('finalAlt'),
            final_len_m: number('finalLen'),
            lane_spacing_m: number('laneSpacing'),
            land_offset_m: number('landOffset'),
            wp_radius_m: wpRadius,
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
            : ['The planner gave no landing'],
          warnings: result.warnings ?? [],
        });
        return;
      }

      dispatch(
        setAutoLanding({
          plans: result.plans,
          summary: result.summary,
          warnings: result.warnings ?? [],
        })
      );
      dispatch(
        showNotification({
          message:
            `Landing added for UAV ${result.summary.order.join(', ')} — nothing was sent ` +
            'to the UAVs. Check it on the map, then use Write.',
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
      <DialogTitle>Landing for the auto plan</DialogTitle>
      <DialogContent>
        <Typography gutterBottom variant='body2'>
          Each UAV gets its own nested circuit: from its loiter to A at its own
          height, stepping down to the final altitude, a straight final into the
          wind, VTOL landing at its own land point. The lowest UAV lands first.
          Nothing is sent to a UAV here; the landing goes to the UAVs only
          through Write.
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
            aria-label='Final heading'
            onChange={(_event, value) =>
              value && setForm((f) => ({ ...f, headingMode: value }))
            }
          >
            <ToggleButton
              value='wind'
              style={{ textTransform: 'none', padding: '4px 12px' }}
              title='Finals point into the wind the UAVs report (the takeoff heading if there is none)'
            >
              Into the wind
            </ToggleButton>
            <ToggleButton
              value='manual'
              style={{ textTransform: 'none', padding: '4px 12px' }}
              title='Finals point the way typed here'
            >
              Final heading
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

        <Typography
          variant='body2'
          style={{ marginTop: 12, fontSize: 12, opacity: 0.8 }}
        >
          The timing assumes ArduPlane defaults: Q_TRANS_DECEL 2, Q_WP_SPEED_DN
          1.5 m/s, Q_LAND_FINAL_ALT 6 m. Check them on the UAVs; no parameter is
          written.
        </Typography>

        {failure && (
          <Box style={{ marginTop: 12 }}>
            <Typography variant='body2' color='error'>
              No landing:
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
          disabled={busy || invalid}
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

LandingDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  autoPlan: PropTypes.object.isRequired,
  onClose: PropTypes.func.isRequired,
};

/** Is compass bearing `b` inside one of the arcs (each clockwise from -> to)? */
const inArcs = (b, arcs) =>
  arcs.some(({ from, to }) => {
    const span = (to - from + 360) % 360 || 360;
    return (b - from + 360) % 360 <= span;
  });

/** Ticks every second while mounted, so the countdowns move. */
const useNow = () => {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, []);
  return now;
};

/**
 * Why "Land" is not allowed for this UAV right now, or null when it is.
 *
 * In order: the UAV before it must have been sent "Land" at least `gap_s`
 * earlier; the UAV must be connected, in AUTO, on its loiter ring and inside
 * the safe arc of that ring (from which its landing keeps clear of every
 * other loiter).
 */
const landBlock = ({ row, previous, pressedAt, uav, now, radius }) => {
  if (pressedAt[row.id]) {
    return 'Landing';
  }

  if (previous) {
    const at = pressedAt[previous.id];
    if (!at) {
      return `After UAV ${previous.id}`;
    }

    const wait = Math.ceil((at + row.gap_s * 1000 - now) / 1000);
    if (wait > 0) {
      return `Wait ${wait} s`;
    }
  }

  if (!uav?.position) {
    return 'No position';
  }

  if (!/^auto$/i.test(uav.mode ?? '')) {
    return `Not in AUTO (${uav.mode ?? '?'})`;
  }

  const off = Math.abs(distanceM(row.loiter, uav.position) - radius);
  if (off > ON_RING_TOL_M) {
    return 'Not on its loiter';
  }

  if (!inArcs(bearingDeg(row.loiter, uav.position), row.safe_arcs ?? [])) {
    return 'Wait for safe arc';
  }

  return null;
};

/**
 * The landing of the active auto plan: one row per UAV in landing order,
 * with the "Land" button that is enabled only when that UAV may start.
 */
export const LandingTable = ({ autoPlan, busy, onLand, onAbort }) => {
  const now = useNow();
  const uavs = useSelector(getUAVIdToStateMapping);
  const [confirmId, setConfirmId] = useState(null);
  const { summary = {}, warnings = [] } = autoPlan.landing ?? {};
  const pressedAt = autoPlan.landPressedAt ?? {};
  const rows = summary.uavs ?? [];
  const ids = planUavIds(autoPlan.uavIds);
  const wind = summary.wind ?? {};

  // Checked again every second and on every telemetry update, also while
  // the confirm dialog is open
  const blocks = Object.fromEntries(
    rows.map((row, k) => {
      const { land, loiterItem } = autoLandingSeqs(autoPlan.byUav[row.id]);
      const radius = Math.abs(loiterItem?.p3 ?? 0);
      return [
        row.id,
        (land === null && !pressedAt[row.id]
          ? 'No DO_LAND_START in its plan'
          : null) ??
          landBlock({
            row,
            previous: k > 0 ? rows[k - 1] : null,
            pressedAt,
            uav: uavs[row.id],
            now,
            radius: Math.max(
              radius,
              autoPlan.summary?.loiter_radius_flown_m ?? 0
            ),
          }),
      ];
    })
  );
  const confirmBlock = confirmId === null ? null : blocks[confirmId];
  // Plans changed by hand after this landing was generated
  const editedIds = rows
    .map((row) => row.id)
    .filter(
      (id) =>
        (autoPlan.editedAt?.[id] ?? 0) > (autoPlan.landing?.createdAt ?? 0)
    );
  const confirmSeq =
    confirmId === null ? null : autoLandingSeqs(autoPlan.byUav[confirmId]).land;

  return (
    <Box style={{ overflowX: 'auto', marginTop: 8 }}>
      <table style={tableStyle}>
        <thead>
          <tr style={{ textAlign: 'left' }}>
            <th style={headCell}>Land</th>
            <th style={headCell}>UAV</th>
            <th style={{ ...headCell, textAlign: 'right' }}>Gap s</th>
            <th style={headCell}>A → B → C m</th>
            <th style={headCell}>Land point</th>
            <th style={{ ...headCell, textAlign: 'right' }}>Final m</th>
            <th style={{ ...headCell, textAlign: 'right' }}>Safe arc</th>
            <th style={{ ...headCell, textAlign: 'right' }}>Down s</th>
            <th style={headCell} />
          </tr>
        </thead>
        <tbody>
          {rows.map((row, k) => {
            const block = blocks[row.id];
            return (
              <tr key={row.id}>
                <td style={cell}>{row.order}</td>
                <td style={cell}>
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
                  </span>
                </td>
                <td
                  style={numberCell}
                  title={
                    row.separated_by
                      ? `Kept apart by ${row.separated_by}`
                      : 'First to land'
                  }
                >
                  {k === 0 ? '—' : `+${row.gap_s}`}
                </td>
                <td style={cell}>{row.alts.join(' → ')}</td>
                <td style={cell}>
                  {`${row.land.lat.toFixed(6)}, ${row.land.lon.toFixed(6)}`}
                </td>
                <td style={numberCell}>{row.final_straight_m}</td>
                <td
                  style={numberCell}
                  title='Share of its loiter ring from which "Land" may be pressed'
                >
                  {`${row.safe_pct} %`}
                </td>
                <td
                  style={numberCell}
                  title='Seconds from "Land" to touchdown (range over the safe arc)'
                >
                  {`${row.touchdown_s[0] - row.delay_s}–${row.touchdown_s[1] - row.delay_s}`}
                </td>
                <td style={cell}>
                  {pressedAt[row.id] ? (
                    <Button
                      size='small'
                      variant='outlined'
                      color='secondary'
                      title='Back to its loiter (Go to item 3). That path is not separation-checked: watch the map.'
                      disabled={busy}
                      style={{ textTransform: 'none', whiteSpace: 'nowrap' }}
                      onClick={() => onAbort(row.id)}
                    >
                      Abort → loiter
                    </Button>
                  ) : (
                    <Button
                      size='small'
                      variant={block ? 'outlined' : 'contained'}
                      color='primary'
                      disabled={busy || Boolean(block)}
                      startIcon={<FlightLand fontSize='small' />}
                      style={{ textTransform: 'none', whiteSpace: 'nowrap' }}
                      onClick={() => setConfirmId(row.id)}
                    >
                      {block ?? 'Land'}
                    </Button>
                  )}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>

      <Typography variant='body2' style={{ margin: '6px 4px 0', fontSize: 12 }}>
        {`Finals ${summary.final_heading_deg}° at ${summary.final_alt} m, ${summary.final_len_m} m long`}
        {` · lanes ${summary.lane_spacing_m} m apart (${summary.hand}-hand)`}
        {' · wind '}
        {wind.reported_by
          ? `${wind.speed} m/s from ${wind.from_deg}°`
          : 'not reported (planned calm)'}
        {` · all down ≈ ${summary.all_landed_s} s after the first Land`}
      </Typography>
      <Typography
        variant='body2'
        style={{ margin: '2px 4px 0', fontSize: 12, opacity: 0.8 }}
      >
        “Land” turns on for one UAV at a time, lowest first: after the gap since
        the previous UAV’s Land, while the UAV is in AUTO on the safe part of
        its loiter ring. “Abort → loiter” (Go to item 3) sends a landing UAV
        back to its loiter; that path is not separation-checked. To land it
        later, plan the landing again for the UAVs still in the air.
      </Typography>
      {editedIds.length > 0 && (
        <Typography
          variant='body2'
          style={{ margin: '2px 4px 0', fontSize: 12, color: '#ff9100' }}
        >
          {`⚠ UAV ${editedIds.join(', ')}: plan edited by hand after this landing was generated — the gaps and safe arcs above do not cover the change. “Landing again” re-checks it.`}
        </Typography>
      )}
      {warnings.map((w) => (
        <Typography
          key={w}
          variant='body2'
          style={{ margin: '2px 4px 0', fontSize: 12, color: '#ff9100' }}
        >
          ⚠ {w}
        </Typography>
      ))}

      <Dialog open={confirmId !== null} onClose={() => setConfirmId(null)}>
        <DialogTitle>{`Land UAV ${confirmId}?`}</DialogTitle>
        <DialogContent>
          <Typography gutterBottom>
            {`UAV ${confirmId} leaves its loiter and starts its landing: its own circuit A → B → C stepping down to the final, then VTOL land at its land point.`}
          </Typography>
          <Typography gutterBottom variant='body2'>
            {`Sent: make item ${confirmSeq} (${LAND_START_COMMAND}) the current mission item. The mode is not changed; nothing is sent if item ${confirmSeq} on the UAV is not ${LAND_START_COMMAND}. Abort with “Abort → loiter” or a Q mode.`}
          </Typography>
          {confirmBlock && (
            <Typography variant='body2' color='error'>
              {`Not now: ${confirmBlock}. The button turns on again when it may land.`}
            </Typography>
          )}
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setConfirmId(null)}>Cancel</Button>
          <Button
            color='primary'
            variant='contained'
            disabled={busy || Boolean(confirmBlock)}
            startIcon={<FlightLand fontSize='small' />}
            onClick={() => {
              const id = confirmId;
              setConfirmId(null);
              onLand(id);
            }}
          >
            {`Land UAV ${confirmId}`}
          </Button>
        </DialogActions>
      </Dialog>
    </Box>
  );
};

LandingTable.propTypes = {
  autoPlan: PropTypes.object.isRequired,
  busy: PropTypes.bool,
  onLand: PropTypes.func.isRequired,
  onAbort: PropTypes.func.isRequired,
};
