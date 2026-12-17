/**
 * @file Guided mission part of the Plan Mission panel: the step table and
 * the run controls (Start / Continue / Resume / Skip / Abort) of the plan
 * runner on the swarm computer (X-GUIDED-PLAN, Xag-Server guided_plan.py).
 *
 * Start = confirm -> the server loads the plan on the swarm computers and
 * starts it; if it begins with TAKEOFF, this panel then sends the GCS's
 * normal arm (UAV-MOTOR) and takeoff (X-UAV-TAKEOFF) messages, and the plan
 * goes on by itself once every UAV reached its takeoff height.
 */

import PropTypes from 'prop-types';
import React, { useEffect, useMemo, useRef, useState } from 'react';
import { useDispatch, useSelector } from 'react-redux';
import {
  Box,
  Button,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  MenuItem,
  Select,
  TextField,
  Typography,
} from '@material-ui/core';

import {
  STEP_TYPES,
  fromPlanFile,
  hasStepPosition,
  planFingerprint,
  planProblems,
  stepFields,
  stepPoints,
  stepsFingerprint,
  toPlanFile,
  toServerItems,
  uses,
} from '~/features/guided-plan/steps';
import {
  addGuidedStepBelow,
  moveGuidedStep,
  removeGuidedStep,
  replaceGuidedPlan,
  selectGuidedStep,
  setStartedGuidedPlan,
  updateGuidedStep,
} from '~/features/guided-plan/slice';
import { getFeaturesInOrder } from '~/features/map-features/selectors';
import { bearingDeg, distanceM, pointInPolygon } from '~/features/mission-plan/plan';
import { showError } from '~/features/snackbar/actions';
import { getSwarmStatus } from '~/features/swarm-status/selectors';
import { showNotification } from '~/features/snackbar/slice';
import { MessageSemantics } from '~/features/snackbar/types';
import { getSelectedUAVIds, getUAVIdList } from '~/features/uavs/selectors';
import messageHub from '~/message-hub';

import {
  ClickMapSwitch,
  NumberInput,
  RowActions,
  SectionTitle,
  Toolbar,
  cell,
  headCell,
  muted,
  numberCell,
  readChosenFile,
  rowBackground,
  saveTextFile,
  tableStyle,
} from './common';

const STATE_TEXT = {
  idle: 'Loaded, not started',
  running: 'Running',
  waiting_continue: 'Loitering — press Continue',
  server_step: 'GCS server step',
  holding: 'HOLDING',
  finished: 'Finished',
  aborted: 'Aborted',
};

const STATUS_COLORS = {
  error: '#f44336',
  warning: '#ffa000',
  ok: '#4caf50',
  idle: 'rgba(128, 128, 128, 0.6)',
};

const send = (action, extra = {}) =>
  messageHub.sendMessage({ type: 'X-GUIDED-PLAN', action, ...extra });

/** The outer geofence drawn on the map (the one Set Origin uses). */
const getOuterFence = (features) =>
  features.find((f) => f.label === 'outer' && f.type === 'polygon' && f.points?.length >= 3)?.points ?? null;

// --- one step's settings ---------------------------------------------------------

const StepSettings = ({ step, onChange }) => {
  const fields = stepFields(step);
  if (fields.length === 0) {
    return <span style={muted}>{step.type === 'RTL' ? 'Return home' : '—'}</span>;
  }

  return (
    <Box display='flex' alignItems='center' flexWrap='wrap' style={{ gap: '2px 8px' }}>
      {fields.map((f) => {
        if (f.options) {
          return (
            <Select
              key={f.key}
              value={step[f.key]}
              style={{ fontSize: 12 }}
              onClick={(e) => e.stopPropagation()}
              onChange={(e) => onChange({ [f.key]: e.target.value })}
            >
              {f.options.map(([value, label]) => (
                <MenuItem key={value} value={value}>{label}</MenuItem>
              ))}
            </Select>
          );
        }

        return (
          <Box key={f.key} display='inline-flex' alignItems='center' style={{ gap: 3 }}>
            <span style={muted}>{f.label}</span>
            {f.text ? (
              <TextField
                value={step[f.key] ?? ''}
                placeholder={f.placeholder}
                inputProps={{ style: { width: f.width, fontSize: 12, padding: '2px 0' } }}
                onClick={(e) => e.stopPropagation()}
                onChange={(e) => onChange({ [f.key]: e.target.value })}
              />
            ) : (
              <NumberInput value={step[f.key]} width={f.width} onChange={(v) => onChange({ [f.key]: v })} />
            )}
            {f.unit && <span style={muted}>{f.unit}</span>}
          </Box>
        );
      })}
    </Box>
  );
};

StepSettings.propTypes = {
  step: PropTypes.object.isRequired,
  onChange: PropTypes.func.isRequired,
};

// --- the editor ------------------------------------------------------------------

const GuidedPlanEditor = () => {
  const dispatch = useDispatch();
  const { steps, selectedIndex, started } = useSelector((state) => state.guidedPlan);
  const allUavIds = useSelector(getUAVIdList);
  const selectedUavIds = useSelector(getSelectedUAVIds);
  const features = useSelector(getFeaturesInOrder);
  const fileInput = useRef(null);
  const [run, setRun] = useState(null); // X-GUIDED-PLAN status
  const [confirm, setConfirm] = useState(null);
  const [busy, setBusy] = useState(false);

  const uavIds = useMemo(
    () => [...(selectedUavIds?.length ? selectedUavIds : allUavIds)].sort(),
    [selectedUavIds, allUavIds]
  );
  const update = (index, changes) => dispatch(updateGuidedStep({ index, changes }));
  const problems = useMemo(() => planProblems(steps), [steps]);
  const problemRows = useMemo(() => new Set(problems.map((p) => p.index)), [problems]);

  // Run status, every 2 s while this editor is shown.
  useEffect(() => {
    let alive = true;
    const poll = async () => {
      try {
        const response = await send('status');
        if (alive) {
          setRun(response?.body?.result ?? null);
        }
      } catch {
        if (alive) {
          setRun(null);
        }
      }
    };

    poll();
    const timer = setInterval(poll, 2000);
    return () => {
      alive = false;
      clearInterval(timer);
    };
  }, []);

  const { legs, total } = useMemo(() => {
    let previous = null;
    let sum = 0;
    const out = steps.map((step) => {
      if (!hasStepPosition(step)) {
        return null;
      }

      const here = { lat: step.lat, lon: step.lon };
      const leg = previous ? { dist: distanceM(previous, here), az: bearingDeg(previous, here) } : null;
      sum += leg?.dist ?? 0;
      previous = here;
      return leg;
    });
    return { legs: out, total: sum };
  }, [steps]);

  // --- run state -------------------------------------------------------------

  const status = run?.status;
  const runState = status?.state;
  const active = ['running', 'waiting_continue', 'server_step', 'holding'].includes(runState);
  // The server refuses a new plan only while one is moving; a holding plan can
  // be replaced (Start) without Abort, which would also send the UAVs home.
  const moving = ['running', 'waiting_continue', 'server_step'].includes(runState);
  const unreachable = status?.reachable === false;
  // Single-laptop mode starts the runner with the first plan, so "not
  // answering" is only an alarm once the server has a plan.
  const runnerAlarm = unreachable && Boolean(run?.plan);
  // The swarm master changed: the new master has this plan but never ran it.
  // Resume goes on from the step the previous master was on.
  const resumeStep = run?.resume_step;
  const takeover =
    runState === 'idle' &&
    Boolean(run?.plan) &&
    status?.plan_id === run.plan.plan_id &&
    Number.isInteger(resumeStep);
  // Where the server looks for the plan runner (from the node table)
  const swarm = useSelector(getSwarmStatus);
  const runnerPlace = (() => {
    if (!swarm) {
      return '';
    }

    if (swarm.legacy) {
      return 'Single-laptop mode: the plan runner is started on this laptop with the first plan.';
    }

    const master = swarm.nodes?.find((node) => node.id === swarm.master);
    if (!master) {
      return 'Onboard mode, but no swarm master is selected (Swarm Panel → node table).';
    }

    return (
      `Onboard mode: the plan runner must run on the master, UAV ${master.id} (${master.ip}), ` +
      `next to its swarm program${master.reachable ? '' : ' — that swarm computer is NOT answering either'}.`
    );
  })();
  const labelOf = (index) => status?.steps?.[index]?.label ?? `step ${index + 1}`;
  // Edits in the table never reach a started plan: the runner flies what was
  // sent at Start. Known exactly for a plan started here; otherwise (another
  // GCS) by the runner's step labels.
  const currentFingerprint = useMemo(() => stepsFingerprint(steps), [steps]);
  const flownPlanId = status?.plan_id;
  const changedSinceStart =
    (active || takeover) &&
    (started?.planId && started.planId === flownPlanId
      ? started.fingerprint !== currentFingerprint
      : Array.isArray(status?.steps) &&
        (status.steps.length !== steps.length ||
          status.steps.some((s, i) => s.label !== `${i + 1} ${steps[i]?.type}`)));
  // The running row is marked only while the table is the flown plan.
  const runningLabel = active && !changedSinceStart ? status?.steps?.[status.step]?.label : null;

  // --- edit ------------------------------------------------------------------

  const clearPlan = () => {
    if (window.confirm('Clear the guided plan?')) {
      dispatch(replaceGuidedPlan([]));
    }
  };

  const saveFile = () => saveTextFile(toPlanFile(steps), 'guided_plan.json', 'application/json');

  const loadFile = async (event) => {
    const chosen = await readChosenFile(event);
    if (!chosen) {
      return;
    }

    try {
      const loaded = fromPlanFile(chosen.text);
      dispatch(replaceGuidedPlan(loaded));
      const takeoff = loaded.some((s) => s.type === 'TAKEOFF');
      dispatch(
        showNotification({
          message: `Loaded ${loaded.length} steps from ${chosen.name}${takeoff ? ' — enter the TAKEOFF height' : ''}`,
          semantics: takeoff ? MessageSemantics.WARNING : MessageSemantics.SUCCESS,
        })
      );
    } catch (error) {
      dispatch(showError(`Cannot load ${chosen.name}: ${error.message}`));
    }
  };

  // --- start -----------------------------------------------------------------

  const prepareStart = () => {
    if (problems.length > 0) {
      dispatch(showError(problems[0].text));
      return;
    }

    if (uavIds.length === 0) {
      dispatch(showError('No UAV connected'));
      return;
    }

    const outer = getOuterFence(features);
    if (outer) {
      for (const [i, step] of steps.entries()) {
        for (const [lat, lon] of stepPoints(step)) {
          if (!pointInPolygon(lon, lat, outer)) {
            dispatch(showError(`Step ${i + 1} (${step.type}) is outside the "outer" geofence`));
            return;
          }
        }
      }
    }

    setConfirm({
      items: toServerItems(steps),
      uavIds,
      fenced: Boolean(outer),
      takeoff: steps[0]?.type === 'TAKEOFF',
    });
  };

  const start = async () => {
    const { items, uavIds: ids, takeoff } = confirm;
    setConfirm(null);
    setBusy(true);
    try {
      const response = await send('start', { items, uav_ids: ids });
      const out = response?.body?.result;
      if (!out?.ok) {
        dispatch(showError(`Plan not started: ${out?.reason ?? 'no answer from the server'}`));
        return;
      }

      dispatch(setStartedGuidedPlan({ planId: out.plan_id, fingerprint: planFingerprint(items) }));

      dispatch(
        showNotification({
          message:
            `Guided plan started on UAV ${ids.join(', ')}` +
            (out.standbys_without_plan?.length
              ? ` (not loaded on standby ${out.standbys_without_plan.join(', ')})`
              : ''),
          semantics: MessageSemantics.SUCCESS,
        })
      );

      if (takeoff && out.takeoff) {
        // The GCS's own arm + takeoff messages, exactly as the takeoff buttons send them.
        await messageHub.startAsyncOperation({ type: 'UAV-MOTOR', ids, start: true });
        await messageHub.startAsyncOperation({
          type: 'X-UAV-TAKEOFF',
          ids,
          coords: out.takeoff.coords,
          alt: out.takeoff.alt,
          alt_diff: out.takeoff.alt_diff,
        });
      }
    } catch (error) {
      dispatch(
        showError(
          `Guided plan: ${error?.message ?? error} — the plan holds at its takeoff step until it times out; use Abort if needed`
        )
      );
    } finally {
      setBusy(false);
    }
  };

  // --- run controls ----------------------------------------------------------

  const control = async (action) => {
    if (action === 'abort' && !window.confirm('Abort the plan and send its UAVs home (RTL)?')) {
      return;
    }

    if (
      action === 'resume' &&
      takeover &&
      !window.confirm(`The swarm master changed. Resume the plan on the new master from ${labelOf(resumeStep)}?`)
    ) {
      return;
    }

    try {
      const response = await send(action);
      const out = response?.body?.result;
      if (out?.ok) {
        dispatch(showNotification({ message: `Plan: ${action} sent`, semantics: MessageSemantics.SUCCESS }));
      } else {
        dispatch(showError(`Plan ${action} refused: ${out?.reason ?? 'no answer'}`));
      }
    } catch (error) {
      dispatch(showError(`Plan ${action} failed: ${error?.message}`));
    }
  };

  // --- status line -----------------------------------------------------------

  let statusText;
  let statusColor = STATUS_COLORS.idle;
  if (!status) {
    statusText = 'No plan runner status yet.';
  } else if (runnerAlarm) {
    statusText = `The plan runner of the swarm master is NOT answering. ${runnerPlace}`;
    statusColor = STATUS_COLORS.error;
  } else if (unreachable) {
    statusText = `No plan runner answering yet. ${runnerPlace}`;
  } else if (takeover) {
    statusText = `Swarm master changed — the new master has this plan. Resume goes on from ${labelOf(resumeStep)}.`;
    statusColor = STATUS_COLORS.warning;
  } else {
    statusText = [
      STATE_TEXT[runState] ?? runState,
      status.steps?.length ? `step ${Math.min(status.step + 1, status.steps.length)}/${status.steps.length}` : '',
      runningLabel ? `(${runningLabel})` : '',
      status.reason ? `· ${status.reason}` : '',
      run?.note ? `· ${run.note}` : '',
      status.swarm ? `· swarm ${status.swarm.legacy ? 'single-laptop' : status.swarm.role ?? '?'}` : '',
    ]
      .filter(Boolean)
      .join(' ');
    statusColor =
      runState === 'holding'
        ? STATUS_COLORS.error
        : runState === 'waiting_continue'
          ? STATUS_COLORS.warning
          : moving
            ? STATUS_COLORS.ok
            : STATUS_COLORS.idle;
  }

  // --- render ----------------------------------------------------------------

  return (
    <Box>
      <Toolbar
        style={{ margin: '4px 0' }}
        right={
          <span style={muted}>
            {steps.length} steps · {(total / 1000).toFixed(2)} km
          </span>
        }
      >
        <ClickMapSwitch />
        <Button size='small' variant='outlined' onClick={() => dispatch(addGuidedStepBelow(selectedIndex))}>
          Add below
        </Button>
        <RowActions
          index={selectedIndex}
          count={steps.length}
          onMove={(by) => dispatch(moveGuidedStep({ index: selectedIndex, by }))}
          onDelete={() => dispatch(removeGuidedStep(selectedIndex))}
        />
      </Toolbar>

      <Box style={{ overflowX: 'auto' }}>
        <table style={tableStyle}>
          <thead>
            <tr style={{ textAlign: 'left' }}>
              <th style={headCell}>#</th>
              <th style={headCell}>Step</th>
              <th style={headCell}>Lat</th>
              <th style={headCell}>Long</th>
              <th style={headCell}>Settings</th>
              <th style={{ ...headCell, textAlign: 'right' }} title='Distance and bearing from the previous point'>
                Leg
              </th>
            </tr>
          </thead>
          <tbody>
            {steps.map((step, index) => (
              <tr
                key={step.id}
                style={{
                  background: rowBackground({
                    running: runningLabel === `${index + 1} ${step.type}`,
                    selected: index === selectedIndex,
                  }),
                  boxShadow: problemRows.has(index) ? `inset 3px 0 0 ${STATUS_COLORS.error}` : undefined,
                }}
                onClick={() => dispatch(selectGuidedStep(index))}
              >
                <td style={cell}>{index + 1}</td>
                <td style={cell}>
                  <Select
                    value={step.type}
                    style={{ fontSize: 12, width: 118 }}
                    onClick={(e) => e.stopPropagation()}
                    onChange={(e) => update(index, { type: e.target.value })}
                  >
                    {STEP_TYPES.map((t) => (
                      <MenuItem key={t} value={t}>{t}</MenuItem>
                    ))}
                  </Select>
                </td>
                {['lat', 'lon'].map((key) => (
                  <td key={key} style={cell}>
                    {uses(step, 'position') ? (
                      <NumberInput value={step[key]} width={88} onChange={(v) => update(index, { [key]: v })} />
                    ) : (
                      <span style={muted}>—</span>
                    )}
                  </td>
                ))}
                <td style={{ ...cell, whiteSpace: 'normal', minWidth: 160 }}>
                  <StepSettings step={step} onChange={(changes) => update(index, changes)} />
                </td>
                <td style={numberCell}>
                  {legs[index] ? `${legs[index].dist.toFixed(0)} m · ${legs[index].az.toFixed(0)}°` : ''}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        {steps.length === 0 && (
          <Typography variant='body2' style={{ margin: 8, opacity: 0.8 }}>
            Empty plan. Turn on “Click map to add” (first point = TAKEOFF) or use Add below.
            Typical: TAKEOFF → ALTITUDE → WAYPOINT → LOITER_UNLIM → SEARCH → WAYPOINT → RTL.
          </Typography>
        )}
      </Box>

      {problems.length > 0 && (
        <Box style={{ marginTop: 6 }}>
          {problems.slice(0, 4).map((p) => (
            <Typography key={p.text} variant='body2' style={{ color: STATUS_COLORS.error, fontSize: 12 }}>
              {p.text}
            </Typography>
          ))}
          {problems.length > 4 && (
            <Typography variant='body2' style={{ color: STATUS_COLORS.error, fontSize: 12 }}>
              … and {problems.length - 4} more
            </Typography>
          )}
        </Box>
      )}

      <SectionTitle>File</SectionTitle>
      <Toolbar>
        <Button size='small' variant='outlined' disabled={steps.length === 0} onClick={saveFile}>
          Save file
        </Button>
        <Button size='small' variant='outlined' onClick={() => fileInput.current?.click()}>
          Load file
        </Button>
        <input ref={fileInput} hidden type='file' accept='.json' onChange={loadFile} />
        <Button size='small' variant='outlined' disabled={steps.length === 0} onClick={clearPlan}>
          Clear
        </Button>
      </Toolbar>

      <SectionTitle>Run · UAV {uavIds.join(', ') || '—'}</SectionTitle>
      <Toolbar>
        <Button
          size='small'
          variant='contained'
          color='primary'
          disabled={busy || moving || takeover || steps.length === 0 || problems.length > 0}
          onClick={prepareStart}
        >
          {busy ? 'Working…' : 'Start mission'}
        </Button>
        <Button size='small' variant='outlined' disabled={runState !== 'waiting_continue'} onClick={() => control('continue')}>
          Continue
        </Button>
        <Button size='small' variant='outlined' disabled={runState !== 'holding' && !takeover} onClick={() => control('resume')}>
          Resume
        </Button>
        <Button size='small' variant='outlined' disabled={!['holding', 'waiting_continue'].includes(runState)} onClick={() => control('skip')}>
          Skip step
        </Button>
        <Button size='small' variant='outlined' color='secondary' disabled={!active && !takeover} onClick={() => control('abort')}>
          Abort (RTL)
        </Button>
      </Toolbar>

      <Box
        style={{
          marginTop: 8,
          padding: '4px 8px',
          borderLeft: `3px solid ${statusColor}`,
          background: 'rgba(128, 128, 128, 0.08)',
        }}
      >
        <Typography variant='body2' style={{ fontSize: 12 }}>
          {statusText}
        </Typography>
        {changedSinceStart ? (
          <Typography variant='body2' style={{ fontSize: 12, color: STATUS_COLORS.warning, marginTop: 2 }}>
            Plan changed since Start — the UAVs are still flying the started plan
            {status?.steps?.[status.step] ? ` (now: ${status.steps[status.step].label})` : ''}. To fly the
            changes, Start again once the plan is holding or finished.
          </Typography>
        ) : null}
      </Box>

      <Dialog open={Boolean(confirm)} onClose={() => setConfirm(null)}>
        <DialogTitle>Start the guided mission?</DialogTitle>
        <DialogContent>
          <Typography gutterBottom>
            UAV {confirm?.uavIds.join(', ')} will fly these {confirm?.items.length} steps one after another
            without further input, except Continue at each LOITER_UNLIM.
          </Typography>
          {confirm?.takeoff && (
            <Typography gutterBottom color='error'>
              The plan starts with TAKEOFF: these UAVs will be ARMED and take off now
              ({confirm.items[0].alt} m, +{confirm.items[0].alt_diff} m per UAV).
            </Typography>
          )}
          <Typography variant='body2' color={confirm?.fenced ? 'initial' : 'error'}>
            {confirm?.fenced
              ? 'All points are inside the "outer" geofence (the server checks again).'
              : 'No "outer" geofence is drawn here — the server still checks against the fence set with Set Origin.'}
          </Typography>
          <Typography variant='body2' style={{ marginTop: 8 }}>
            Any problem stops the plan at that step (UAVs keep their current task) and shows the reason here.
            Your normal swarm commands still work at any time and pause the plan.
          </Typography>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setConfirm(null)}>Cancel</Button>
          <Button color='primary' variant='contained' onClick={start}>
            {confirm?.takeoff ? 'Arm, take off and start' : 'Start'}
          </Button>
        </DialogActions>
      </Dialog>
    </Box>
  );
};

export default GuidedPlanEditor;
