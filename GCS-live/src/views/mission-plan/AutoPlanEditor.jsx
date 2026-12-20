/**
 * @file Auto mission part of the Plan Mission panel: a Mission Planner style
 * mission table for one common plan (all UAVs) or one plan per UAV, written
 * to and read from the flight controllers through the server
 * (`X-PLAN-MISSION`, Xag-Server mission_plan.py).
 *
 * This writes / reads / checks missions, and "Go to item" sets the current
 * mission item (Mission Planner's "Set WP"). It never arms a UAV, changes
 * its mode or starts a mission.
 */

import PropTypes from 'prop-types';
import React, { useMemo, useRef, useState } from 'react';
import { useDispatch, useSelector } from 'react-redux';
import {
  Box,
  Button,
  Checkbox,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormControlLabel,
  MenuItem,
  Radio,
  RadioGroup,
  Select,
  TextField,
  Typography,
} from '@material-ui/core';

import { getFeaturesInOrder } from '~/features/map-features/selectors';
import {
  COMMANDS,
  NO_ALTITUDE,
  NO_POSITION,
  PARAM_LABELS,
  fenceProblems,
  fromWaypointsFile,
  legInfo,
  plansForUavs,
  toServerPlan,
  toWaypointsFile,
} from '~/features/mission-plan/plan';
import {
  addPlanItemBelow,
  forgetUavPlans,
  movePlanItem,
  removePlanItem,
  replacePlan,
  replaceUavPlans,
  selectPlanItem,
  setEditUav,
  setPlanSetting,
  setScope,
  updatePlanItem,
} from '~/features/mission-plan/slice';
import { showError } from '~/features/snackbar/actions';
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

const REASONS = {
  no_such_uav: 'UAV not connected',
  invalid: 'Plan not valid',
  terrain: 'Too close to terrain',
  verify_failed: 'Read-back did not match',
  mismatch: 'Mission on the UAV differs from this table',
  error: 'Transfer failed',
};

const FRAMES = [
  ['relative', 'Relative', 'Rel'],
  ['absolute', 'Absolute', 'Abs'],
  ['terrain', 'Terrain', 'Terr'],
];

const EMPTY = [];

/**
 * When this panel was loaded, i.e. roughly when the GCS started.
 *
 * The Plan Mission state is persisted, so a per-UAV plan built in an earlier
 * session is still a write target today. Any plan whose `updatedAt` predates
 * this was not touched in this session, and the write dialog says so instead
 * of quietly including it.
 */
const SESSION_STARTED_AT = Date.now();

const fmt = (value, digits = 1) =>
  value === null || value === undefined || !Number.isFinite(value) ? '' : value.toFixed(digits);

/** The fence the Swarm panel's Set Origin uses: the polygon labelled "outer". */
const getOuterFence = (features) =>
  features.find((f) => f.label === 'outer' && f.type === 'polygon' && f.points?.length >= 3)?.points ?? null;

/** One "new item" default in the settings row. */
const Setting = ({ label, value, onChange, width = 112 }) => (
  <TextField
    label={label}
    type='number'
    value={value}
    style={{ width }}
    InputLabelProps={{ shrink: true }}
    inputProps={{ style: { fontSize: 13 } }}
    onChange={onChange}
  />
);

Setting.propTypes = {
  label: PropTypes.string.isRequired,
  value: PropTypes.number,
  onChange: PropTypes.func.isRequired,
  width: PropTypes.number,
};

const AutoPlanEditor = () => {
  const dispatch = useDispatch();
  const plan = useSelector((state) => state.missionPlan);
  const allUavIds = useSelector(getUAVIdList);
  const selectedUavIds = useSelector(getSelectedUAVIds);
  const features = useSelector(getFeaturesInOrder);
  const fileInput = useRef(null);
  const [confirm, setConfirm] = useState(null); // { plans, fenceNote }
  const [busy, setBusy] = useState(false);
  const [gotoConfirm, setGotoConfirm] = useState(null); // { seq, command, uavIds }

  const { scope, settings, editUavId, selectedIndex } = plan;
  const items = scope === 'common' ? plan.common : plan.byUav[editUavId] ?? EMPTY;
  const { rows, total } = useMemo(() => legInfo(items), [items]);
  const editable = scope === 'common' || editUavId !== null;
  const paramLabels = selectedIndex !== null && items[selectedIndex] ? PARAM_LABELS[items[selectedIndex].command] : null;

  // Who gets the plan: common -> the selected UAVs, else every UAV;
  // individual -> every UAV that has a plan.
  const targets = useMemo(() => {
    if (scope === 'common') {
      const ids = selectedUavIds?.length ? selectedUavIds : allUavIds;
      return [...ids].sort();
    }

    return Object.keys(plan.byUav)
      .filter((id) => plan.byUav[id]?.length)
      .sort();
  }, [scope, selectedUavIds, allUavIds, plan.byUav]);

  // Per-UAV plans that were last changed before this session started: they
  // come from the persisted state, not from anything done today.
  const staleTargets = useMemo(() => {
    if (scope !== 'individual') {
      return EMPTY;
    }

    return targets.filter((id) => (plan.updatedAt?.[id] ?? 0) < SESSION_STARTED_AT);
  }, [scope, targets, plan.updatedAt]);
  const isStale = (id) => staleTargets.includes(id);

  // "Read all": only CONNECTED UAVs. A UAV that has a plan in the panel but
  // is not connected has nothing to read, and asking would only produce a
  // guaranteed "UAV not connected" for it.
  const readAllIds = useMemo(() => [...allUavIds].sort(), [allUavIds]);

  // "Go to item": the UAVs whose mission this table shows.
  const gotoTargets = scope === 'common' ? targets : editUavId ? [editUavId] : EMPTY;
  const gotoItem = selectedIndex !== null && items[selectedIndex] ? items[selectedIndex] : null;

  const update = (index, changes) => dispatch(updatePlanItem({ index, changes }));
  const setSetting = (key) => (e) => {
    const v = e.target.value;
    dispatch(setPlanSetting({ key, value: key === 'frame' ? v : Number.parseFloat(v) || 0 }));
  };

  // --- file ------------------------------------------------------------------

  const saveFile = () =>
    saveTextFile(
      toWaypointsFile(items),
      scope === 'common' ? 'plan_common.waypoints' : `plan_uav_${editUavId}.waypoints`
    );

  const loadFile = async (event) => {
    const chosen = await readChosenFile(event);
    if (!chosen) {
      return;
    }

    try {
      const loaded = fromWaypointsFile(chosen.text);
      dispatch(replacePlan(loaded));
      dispatch(
        showNotification({
          message: `Loaded ${loaded.length} items from ${chosen.name}`,
          semantics: MessageSemantics.SUCCESS,
        })
      );
    } catch (error) {
      dispatch(showError(`Cannot load ${chosen.name}: ${error.message}`));
    }
  };

  const clearPlan = () => {
    if (window.confirm('Clear this plan?')) {
      dispatch(replacePlan([]));
    }
  };

  // --- server ----------------------------------------------------------------

  const readFromUav = async () => {
    // Common plan: the lowest UAV, the one written without a height step, so
    // a read -> write round trip does not add the step twice.
    const uavId = scope === 'individual' ? editUavId : targets[0] ?? null;
    if (!uavId) {
      dispatch(showError('Select a UAV to read its mission from'));
      return;
    }

    setBusy(true);
    try {
      const response = await messageHub.sendMessage({ type: 'X-PLAN-MISSION', action: 'read', uav_id: uavId });
      if (response?.body?.error) {
        throw new Error(response.body.error);
      }

      const loaded = response?.body?.result ?? [];
      const unknown = loaded.filter((i) => !COMMANDS.includes(i.command));
      dispatch(replacePlan(loaded.filter((i) => COMMANDS.includes(i.command))));
      dispatch(
        showNotification({
          message:
            `Read ${loaded.length} items from UAV ${uavId}` +
            (unknown.length
              ? ` (${unknown.length} unsupported item(s) left out: ${unknown.map((i) => i.command).join(', ')})`
              : ''),
          semantics: unknown.length ? MessageSemantics.WARNING : MessageSemantics.SUCCESS,
        })
      );
    } catch (error) {
      dispatch(showError(`Reading the mission of UAV ${uavId} failed: ${error.message}`));
    } finally {
      setBusy(false);
    }
  };

  /**
   * Reads the mission off every UAV that is a write target, into that UAV's
   * own plan.
   *
   * The server downloads them one at a time (a mission download is a round
   * trip per waypoint, and parallel downloads would interleave on one radio
   * link), so this can take a while with several UAVs.
   */
  const readAllFromUavs = async () => {
    if (readAllIds.length === 0) {
      dispatch(showError('No UAV connected'));
      return;
    }

    setBusy(true);
    try {
      const response = await messageHub.sendMessage({
        type: 'X-PLAN-MISSION',
        action: 'read',
        uav_ids: readAllIds,
      });
      if (response?.body?.error) {
        throw new Error(response.body.error);
      }

      const results = response?.body?.result ?? {};
      const plans = {};
      const empty = [];
      let dropped = 0;
      for (const [id, r] of Object.entries(results)) {
        if (!r?.ok) {
          continue;
        }

        const loaded = r.plan ?? [];
        const usable = loaded.filter((i) => COMMANDS.includes(i.command));
        dropped += loaded.length - usable.length;
        if (usable.length > 0) {
          plans[id] = usable;
        } else {
          empty.push(id);
        }
      }

      if (Object.keys(plans).length > 0) {
        dispatch(replaceUavPlans(plans));
        dispatch(
          showNotification({
            message:
              `Read ${Object.entries(plans)
                .map(([id, p]) => `UAV ${id}: ${p.length}`)
                .join(', ')} items` +
              (dropped > 0 ? ` (${dropped} unsupported item(s) left out)` : ''),
            semantics:
              dropped > 0 ? MessageSemantics.WARNING : MessageSemantics.SUCCESS,
          })
        );
      }

      if (empty.length > 0) {
        dispatch(showError(`No mission stored on UAV ${empty.join(', ')}`));
      }

      for (const [id, r] of Object.entries(results)) {
        if (!r?.ok) {
          dispatch(
            showError(
              `UAV ${id}: ${REASONS[r?.reason] ?? r?.reason ?? 'read failed'}` +
                (r?.detail ? ` — ${r.detail}` : '')
            )
          );
        }
      }
    } catch (error) {
      dispatch(showError(`Reading the missions failed: ${error.message}`));
    } finally {
      setBusy(false);
    }
  };

  /**
   * Checks that need no server, then the confirm dialog.
   *
   * `ids` names the UAVs to write; it defaults to every UAV that has a plan,
   * which is what the batch button sends. "Write this UAV only" passes the one
   * being edited.
   */
  const prepareWrite = (ids = targets) => {
    if (ids.length === 0) {
      dispatch(showError(scope === 'common' ? 'No UAV connected' : 'No UAV has a plan'));
      return;
    }

    const plans = plansForUavs(plan, ids);
    const empty = ids.filter((id) => !plans[id].length);
    if (empty.length) {
      dispatch(showError(`No plan for UAV ${empty.join(', ')}`));
      return;
    }

    const outer = getOuterFence(features);
    const problems = [];
    for (const id of ids) {
      for (const p of fenceProblems(plans[id], outer) ?? []) {
        problems.push(`UAV ${id}: ${p}`);
      }
    }

    if (problems.length) {
      dispatch(
        showError(
          `Not written — geofence: ${problems.slice(0, 3).join('; ')}` +
            (problems.length > 3 ? ` (+${problems.length - 3} more)` : '')
        )
      );
      return;
    }

    setConfirm({
      plans,
      // Every named UAV starts included, so the dialog matches the button that
      // opened it; each one can be unticked before writing.
      included: [...ids],
      fenceNote: outer
        ? 'Inside the "outer" geofence.'
        : 'No "outer" geofence is drawn — the plan was NOT checked against a fence.',
    });
  };

  const write = async () => {
    const { plans, included } = confirm;
    setConfirm(null);
    setBusy(true);
    try {
      const response = await messageHub.sendMessage({
        type: 'X-PLAN-MISSION',
        action: 'upload',
        plans: Object.fromEntries(
          Object.entries(plans)
            .filter(([id]) => included.includes(id))
            .map(([id, p]) => [id, toServerPlan(p)])
        ),
      });
      if (response?.body?.error) {
        throw new Error(response.body.error);
      }

      const results = response?.body?.result ?? {};
      const ok = Object.keys(results).filter((id) => results[id]?.ok);
      const failed = Object.keys(results).filter((id) => !results[id]?.ok);
      if (ok.length) {
        dispatch(
          showNotification({
            message: `Mission written and verified on UAV ${ok.join(', ')}`,
            semantics: MessageSemantics.SUCCESS,
          })
        );
      }

      for (const id of failed) {
        const r = results[id] ?? {};
        const detail = Array.isArray(r.detail) ? r.detail.slice(0, 3).join('; ') : r.detail;
        dispatch(showError(`UAV ${id}: ${REASONS[r.reason] ?? r.reason}${detail ? ` — ${detail}` : ''}`));
      }
    } catch (error) {
      dispatch(showError(`Writing the mission failed: ${error.message}`));
    } finally {
      setBusy(false);
    }
  };

  /** Mission Planner's "Set WP": row N (seq N on the UAV) becomes current. */
  const goToItem = async () => {
    const { seq, command, uavIds } = gotoConfirm;
    setGotoConfirm(null);
    setBusy(true);
    try {
      const response = await messageHub.sendMessage({
        type: 'X-PLAN-MISSION',
        action: 'set_current',
        uav_ids: uavIds,
        seq,
        command,
      });
      if (response?.body?.error) {
        throw new Error(response.body.error);
      }

      const results = response?.body?.result ?? {};
      const ok = Object.keys(results).filter((id) => results[id]?.ok);
      const failed = Object.keys(results).filter((id) => !results[id]?.ok);
      if (ok.length) {
        dispatch(
          showNotification({
            message: `UAV ${ok.join(', ')}: item ${seq} (${command}) is now the current item`,
            semantics: MessageSemantics.SUCCESS,
          })
        );
      }

      for (const id of failed) {
        const r = results[id] ?? {};
        dispatch(showError(`UAV ${id}: ${REASONS[r.reason] ?? r.reason}${r.detail ? ` — ${r.detail}` : ''}`));
      }
    } catch (error) {
      dispatch(showError(`Go to item ${seq} failed: ${error.message}`));
    } finally {
      setBusy(false);
    }
  };

  // --- render ----------------------------------------------------------------

  return (
    <Box>
      <Toolbar style={{ marginTop: 4 }}>
        <RadioGroup row value={scope} onChange={(e) => dispatch(setScope(e.target.value))}>
          <FormControlLabel value='common' control={<Radio size='small' color='primary' />} label='Common plan' />
          <FormControlLabel value='individual' control={<Radio size='small' color='primary' />} label='Plan per UAV' />
        </RadioGroup>
        {scope === 'individual' && (
          <Select
            displayEmpty
            value={editUavId ?? ''}
            style={{ fontSize: 13, minWidth: 120 }}
            onChange={(e) => dispatch(setEditUav(e.target.value || null))}
          >
            <MenuItem value=''>
              <em>Choose UAV</em>
            </MenuItem>
            {[...new Set([...allUavIds, ...Object.keys(plan.byUav)])].sort().map((id) => (
              <MenuItem key={id} value={id}>
                UAV {id}
                {plan.byUav[id]?.length ? ` (${plan.byUav[id].length} items)` : ''}
              </MenuItem>
            ))}
          </Select>
        )}
      </Toolbar>

      <SectionTitle>New items</SectionTitle>
      <Toolbar style={{ alignItems: 'flex-end', gap: 12 }}>
        <Setting label='WP radius (m)' value={settings.wpRadius} onChange={setSetting('wpRadius')} />
        <Setting label='Loiter radius (m)' value={settings.loiterRadius} onChange={setSetting('loiterRadius')} width={124} />
        <Setting label='Altitude (m)' value={settings.defaultAlt} onChange={setSetting('defaultAlt')} />
        <TextField
          select
          label='Frame'
          value={settings.frame}
          style={{ width: 96 }}
          InputLabelProps={{ shrink: true }}
          SelectProps={{ style: { fontSize: 13 } }}
          onChange={setSetting('frame')}
        >
          {FRAMES.map(([value, label]) => (
            <MenuItem key={value} value={value}>{label}</MenuItem>
          ))}
        </TextField>
        {scope === 'common' && (
          <Setting label='Height step / UAV (m)' value={settings.heightStep} onChange={setSetting('heightStep')} width={160} />
        )}
      </Toolbar>

      <SectionTitle>Plan</SectionTitle>
      <Toolbar
        right={
          <span style={muted}>
            {items.length} items · {(total / 1000).toFixed(2)} km
          </span>
        }
      >
        <ClickMapSwitch disabled={!editable} />
        <Button size='small' variant='outlined' disabled={!editable} onClick={() => dispatch(addPlanItemBelow(selectedIndex))}>
          Add below
        </Button>
        <RowActions
          index={editable ? selectedIndex : null}
          count={items.length}
          onMove={(by) => dispatch(movePlanItem({ index: selectedIndex, by }))}
          onDelete={() => dispatch(removePlanItem(selectedIndex))}
        />
      </Toolbar>

      {editable ? (
        <Box style={{ overflowX: 'auto', marginTop: 4 }}>
          <table style={tableStyle}>
            <thead>
              <tr style={{ textAlign: 'left' }}>
                <th style={headCell}>#</th>
                <th style={headCell}>Command</th>
                {[1, 2, 3, 4].map((n) => (
                  <th key={n} style={headCell} title={paramLabels ? undefined : 'Select a row to see its parameter names'}>
                    {paramLabels?.[n - 1] || `P${n}`}
                  </th>
                ))}
                <th style={headCell}>Lat</th>
                <th style={headCell}>Long</th>
                <th style={headCell}>Alt m</th>
                <th style={headCell}>Frame</th>
                <th style={{ ...headCell, textAlign: 'right' }}>Grad %</th>
                <th style={{ ...headCell, textAlign: 'right' }}>Angle</th>
                <th style={{ ...headCell, textAlign: 'right' }}>Dist m</th>
                <th style={{ ...headCell, textAlign: 'right' }}>AZ°</th>
              </tr>
            </thead>
            <tbody>
              {items.map((item, index) => {
                const labels = PARAM_LABELS[item.command] ?? ['', '', '', ''];
                const noPos = NO_POSITION.has(item.command);
                const row = rows[index];
                return (
                  <tr
                    key={item.id}
                    style={{ background: rowBackground({ selected: index === selectedIndex }) }}
                    onClick={() => dispatch(selectPlanItem(index))}
                  >
                    <td style={cell}>{index + 1}</td>
                    <td style={cell}>
                      <Select
                        value={item.command}
                        style={{ fontSize: 12, width: 140 }}
                        onClick={(e) => e.stopPropagation()}
                        onChange={(e) => update(index, { command: e.target.value })}
                      >
                        {COMMANDS.map((c) => (
                          <MenuItem key={c} value={c}>{c}</MenuItem>
                        ))}
                      </Select>
                    </td>
                    {['p1', 'p2', 'p3', 'p4'].map((p, i) => (
                      <td key={p} style={cell}>
                        <NumberInput
                          width={46}
                          emptyValue={0}
                          title={labels[i] || undefined}
                          value={item[p]}
                          disabled={!labels[i]}
                          onChange={(v) => update(index, { [p]: v })}
                        />
                      </td>
                    ))}
                    <td style={cell}>
                      <NumberInput width={88} emptyValue={0} value={item.lat} disabled={noPos} onChange={(v) => update(index, { lat: v })} />
                    </td>
                    <td style={cell}>
                      <NumberInput width={88} emptyValue={0} value={item.lon} disabled={noPos} onChange={(v) => update(index, { lon: v })} />
                    </td>
                    <td style={cell}>
                      <NumberInput width={46} emptyValue={0} value={item.alt} disabled={NO_ALTITUDE.has(item.command)} onChange={(v) => update(index, { alt: v })} />
                    </td>
                    <td style={cell}>
                      <Select
                        value={item.frame}
                        style={{ fontSize: 12 }}
                        onClick={(e) => e.stopPropagation()}
                        onChange={(e) => update(index, { frame: e.target.value })}
                      >
                        {FRAMES.map(([value, label, short]) => (
                          <MenuItem key={value} value={value} title={label}>{short}</MenuItem>
                        ))}
                      </Select>
                    </td>
                    <td style={numberCell}>{fmt(row?.grad)}</td>
                    <td style={numberCell}>{fmt(row?.angle)}</td>
                    <td style={numberCell}>{fmt(row?.dist, 0)}</td>
                    <td style={numberCell}>{fmt(row?.az, 0)}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
          {items.length === 0 && (
            <Typography variant='body2' style={{ margin: 8, opacity: 0.8 }}>
              Empty plan. Turn on “Click map to add” and click the map (the first point becomes
              VTOL_TAKEOFF), use Add below, load a .waypoints file or read a UAV’s mission.
            </Typography>
          )}
        </Box>
      ) : (
        <Typography variant='body2' style={{ margin: 8, opacity: 0.8 }}>
          Choose the UAV whose plan you want to edit.
        </Typography>
      )}

      <SectionTitle>File · UAV</SectionTitle>
      <Toolbar>
        <Button size='small' variant='outlined' disabled={!editable || items.length === 0} onClick={saveFile}>
          Save file
        </Button>
        <Button size='small' variant='outlined' disabled={!editable} onClick={() => fileInput.current?.click()}>
          Load file
        </Button>
        <input ref={fileInput} hidden type='file' accept='.waypoints,.txt' onChange={loadFile} />
        <Button size='small' variant='outlined' disabled={!editable || items.length === 0} onClick={clearPlan}>
          Clear
        </Button>
        <Box style={{ width: 1, alignSelf: 'stretch', background: 'rgba(128, 128, 128, 0.35)', margin: '0 4px' }} />
        <Button size='small' variant='outlined' disabled={!editable || busy} onClick={readFromUav}>
          Read from UAV
        </Button>
        {scope === 'individual' && readAllIds.length > 1 && (
          <Button
            size='small'
            variant='outlined'
            disabled={busy}
            title='Read the mission off every connected UAV into its own plan. The UAVs are read one at a time, so this can take a while.'
            onClick={readAllFromUavs}
          >
            {`Read all ${readAllIds.length} plans`}
          </Button>
        )}
        {scope === 'individual' && editUavId !== null && (
          <Button
            size='small'
            variant='outlined'
            color='primary'
            disabled={busy || items.length === 0}
            title={`Write only the plan shown above, to UAV ${editUavId}.`}
            onClick={() => prepareWrite([editUavId])}
          >
            {`Write UAV ${editUavId} only`}
          </Button>
        )}
        <Button
          size='small'
          variant='contained'
          color='primary'
          disabled={busy || targets.length === 0}
          title={
            scope === 'individual'
              ? 'Write every per-UAV plan at once. Each UAV gets its own plan, not the one shown above.'
              : 'Write this plan to every target UAV.'
          }
          onClick={() => prepareWrite()}
        >
          {busy
            ? 'Working…'
            : scope === 'individual'
              ? `Write ${targets.length} plan${targets.length === 1 ? '' : 's'} (${targets.join(', ') || '—'})`
              : `Write to UAV${targets.length === 1 ? '' : 's'} (${targets.join(', ') || '—'})`}
        </Button>
        <Button
          size='small'
          variant='outlined'
          disabled={busy || !gotoItem || gotoTargets.length === 0}
          title='Make the selected row the current mission item on the UAV (Mission Planner "Set WP"). In AUTO the UAV flies to it now.'
          onClick={() =>
            setGotoConfirm({ seq: selectedIndex + 1, command: gotoItem.command, uavIds: [...gotoTargets] })
          }
        >
          {gotoItem ? `Go to item ${selectedIndex + 1}` : 'Go to item'}
        </Button>
      </Toolbar>

      {scope === 'individual' && targets.length > 0 && (
        <Typography variant='caption' component='p' style={{ margin: '0 8px 8px', opacity: 0.8 }}>
          Each UAV gets its own plan — the table above shows only the one being edited.
          {staleTargets.length > 0 &&
            ` UAV ${staleTargets.join(', ')} ${staleTargets.length === 1 ? 'has a plan' : 'have plans'} from an earlier session.`}
        </Typography>
      )}

      <Dialog open={Boolean(gotoConfirm)} onClose={() => setGotoConfirm(null)}>
        <DialogTitle>Go to item {gotoConfirm?.seq}?</DialogTitle>
        <DialogContent>
          <Typography gutterBottom>
            UAV {gotoConfirm?.uavIds.join(', ')}: make item {gotoConfirm?.seq} ({gotoConfirm?.command}) the current
            mission item. A UAV in AUTO leaves what it is doing (e.g. a loiter) and flies to it now.
          </Typography>
          <Typography variant='body2'>
            The mode is not changed. Nothing is sent to a UAV whose item {gotoConfirm?.seq} is not{' '}
            {gotoConfirm?.command}.
          </Typography>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setGotoConfirm(null)}>Cancel</Button>
          <Button color='primary' variant='contained' onClick={goToItem}>
            Go to item {gotoConfirm?.seq}
          </Button>
        </DialogActions>
      </Dialog>

      <Dialog open={Boolean(confirm)} onClose={() => setConfirm(null)}>
        <DialogTitle>
          {confirm?.included.length === 1 ? 'Write the mission?' : `Write ${confirm?.included.length ?? 0} missions?`}
        </DialogTitle>
        <DialogContent>
          <Typography gutterBottom>
            {scope === 'individual'
              ? 'Each UAV below is written its own plan. This replaces the mission stored on it. Nothing is started; each UAV is checked against the terrain, written and read back.'
              : 'This replaces the mission stored on these UAVs. Nothing is started; each UAV is checked against the terrain, written and read back.'}
          </Typography>

          {confirm &&
            Object.entries(confirm.plans).map(([id, p]) => {
              const alts = p.filter((i) => !NO_ALTITUDE.has(i.command)).map((i) => i.alt);
              const checked = confirm.included.includes(id);
              return (
                <Box key={id} style={{ display: 'flex', alignItems: 'center' }}>
                  <Checkbox
                    size='small'
                    color='primary'
                    checked={checked}
                    inputProps={{ 'aria-label': `Write to UAV ${id}` }}
                    onChange={() =>
                      setConfirm((c) => ({
                        ...c,
                        included: checked
                          ? c.included.filter((other) => other !== id)
                          : [...c.included, id],
                      }))
                    }
                  />
                  <Typography variant='body2' style={{ opacity: checked ? 1 : 0.5 }}>
                    UAV {id}: {p.length} items
                    {alts.length ? `, ${Math.min(...alts)}–${Math.max(...alts)} m` : ''}
                    {isStale(id) && (
                      <Typography component='span' variant='body2' color='error'>
                        {' — from an earlier session'}
                      </Typography>
                    )}
                  </Typography>
                </Box>
              );
            })}

          {confirm && confirm.included.length === 0 && (
            <Typography variant='body2' color='error' style={{ marginTop: 8 }}>
              Nothing is selected — no mission will be written.
            </Typography>
          )}

          <Typography
            variant='body2'
            style={{ marginTop: 8 }}
            color={confirm?.fenceNote.startsWith('No') ? 'error' : 'initial'}
          >
            {confirm?.fenceNote}
          </Typography>
        </DialogContent>
        <DialogActions>
          {confirm && staleTargets.some((id) => id in confirm.plans) && (
            <Button
              style={{ marginRight: 'auto' }}
              title='Remove the earlier-session plans from the panel, so they stop appearing as write targets.'
              onClick={() => {
                const drop = staleTargets.filter((id) => id in confirm.plans);
                dispatch(forgetUavPlans(drop));
                setConfirm((c) => {
                  const plans = { ...c.plans };
                  for (const id of drop) {
                    delete plans[id];
                  }

                  return {
                    ...c,
                    plans,
                    included: c.included.filter((id) => !drop.includes(id)),
                  };
                });
              }}
            >
              Forget earlier plans
            </Button>
          )}
          <Button onClick={() => setConfirm(null)}>Cancel</Button>
          <Button
            color='primary'
            variant='contained'
            disabled={!confirm || confirm.included.length === 0}
            onClick={write}
          >
            {confirm?.included.length === 1 ? 'Write' : `Write ${confirm?.included.length ?? 0}`}
          </Button>
        </DialogActions>
      </Dialog>
    </Box>
  );
};

export default AutoPlanEditor;
