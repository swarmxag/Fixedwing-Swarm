/**
 * @file Auto mission part of the Plan Mission panel: a Mission Planner style
 * mission table for one common plan (all UAVs) or one plan per UAV, written
 * to and read from the flight controllers through the server
 * (`X-PLAN-MISSION`, Xag-Server mission_plan.py).
 *
 * "Same plan for all UAVs" also offers "Auto plan" (AutoPlanDialog.jsx): the
 * server plans the selected UAVs together, and while that plan is active it
 * replaces the common table (read-only) and is what Write sends, each UAV its
 * own plan. "Separate plan per UAV" does not use it.
 *
 * This writes / reads / checks missions, and "Go to item" sets the current
 * mission item (Mission Planner's "Set WP"). It never arms a UAV, changes
 * its mode or starts a mission.
 */

import PropTypes from 'prop-types';
import React, { useEffect, useMemo, useRef, useState } from 'react';
import { useDispatch, useSelector } from 'react-redux';
import {
  Box,
  Button,
  Checkbox,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  MenuItem,
  Select,
  TextField,
  Tooltip,
  Typography,
} from '@material-ui/core';
import ToggleButton from '@material-ui/lab/ToggleButton';
import ToggleButtonGroup from '@material-ui/lab/ToggleButtonGroup';
import Add from '@material-ui/icons/Add';
import Clear from '@material-ui/icons/Clear';
import CloudDownload from '@material-ui/icons/CloudDownload';
import CloudUpload from '@material-ui/icons/CloudUpload';
import DeleteSweep from '@material-ui/icons/DeleteSweep';
import FlightLand from '@material-ui/icons/FlightLand';
import FlightTakeoff from '@material-ui/icons/FlightTakeoff';
import FolderOpen from '@material-ui/icons/FolderOpen';
import Group from '@material-ui/icons/Group';
import Person from '@material-ui/icons/Person';
import SaveAlt from '@material-ui/icons/SaveAlt';
import SkipNext from '@material-ui/icons/SkipNext';
import Warning from '@material-ui/icons/Warning';

import { getFeaturesInOrder } from '~/features/map-features/selectors';
import {
  COMMANDS,
  NO_ALTITUDE,
  NO_POSITION,
  PARAM_LABELS,
  TERRAIN_FLAG_TEXT,
  fenceProblems,
  fromWaypointsFile,
  legInfo,
  lowAltItems,
  planColor,
  planUavIds,
  plansForUavs,
  terrainFlags,
  toServerPlan,
  toWaypointsFile,
} from '~/features/mission-plan/plan';
import {
  addPlanItemBelow,
  clearAutoLanding,
  clearAutoPlan,
  forgetUavPlans,
  markLandPressed,
  movePlanItem,
  removePlanItem,
  replacePlan,
  replaceUavPlans,
  selectPlanItem,
  setEditUav,
  setPlanSetting,
  setAutoEditUav,
  setScope,
  updatePlanItem,
} from '~/features/mission-plan/slice';
import { showError } from '~/features/snackbar/actions';
import { showNotification } from '~/features/snackbar/slice';
import { MessageSemantics } from '~/features/snackbar/types';
import { getUnsafeTerrain } from '~/features/terrain-safety/selectors';
import { getSelectedUAVIds, getUAVIdList } from '~/features/uavs/selectors';
import messageHub from '~/message-hub';

import {
  ActionButton,
  ClickMapSwitch,
  NumberInput,
  RowActions,
  SectionTitle,
  Toolbar,
  ToolbarDivider,
  cell,
  headCell,
  muted,
  numberCell,
  readChosenFile,
  rowBackground,
  saveTextFile,
  tableStyle,
} from './common';
import { LAND_START_COMMAND, LandingDialog, LandingTable, autoLandingSeqs } from './AutoLanding';
import AutoPlanDialog, { AutoPlanTable } from './AutoPlanDialog';
import UavPlanList from './UavPlanList';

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

/** Terrain warning colours (same as the red / yellow areas on the map). */
const TERRAIN_TINT = { red: 'rgba(255, 23, 68, 0.16)', yellow: 'rgba(255, 214, 0, 0.16)' };
const TERRAIN_ICON = { red: '#ff1744', yellow: '#ffc400' };

/** "items 3, 4" / "item 3" */
const itemList = (numbers) => `item${numbers.length === 1 ? '' : 's'} ${numbers.join(', ')}`;

/** Low-altitude warning colours (amber, apart from the red / yellow terrain). */
const LOW_ALT_TINT = 'rgba(255, 145, 0, 0.18)';
const LOW_ALT_COLOR = '#ff9100';

/** Numbers (1-based) of the items with this terrain flag. */
const flagged = (flags, flag) => flags.flatMap((f, i) => (f === flag ? [i + 1] : []));

const scopeButton = { textTransform: 'none', padding: '4px 14px', fontSize: 13 };
const icon = (Icon) => <Icon fontSize='small' />;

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
  const [autoDialog, setAutoDialog] = useState(false);
  const [landDialog, setLandDialog] = useState(false);

  const { scope, settings, editUavId, selectedIndex } = plan;
  // 'common' scope only: the auto planner's per-UAV plans replace the common
  // table (which is kept, unchanged) until "Clear auto plan".
  const autoPlan = scope === 'common' ? plan.autoPlan ?? null : null;
  // Auto plan: the UAV whose auto plan the table and the map edit (none = all
  // are shown read-only)
  const autoEditId = autoPlan?.editUavId && autoPlan.byUav[autoPlan.editUavId] ? autoPlan.editUavId : null;
  const items = autoPlan
    ? autoEditId
      ? autoPlan.byUav[autoEditId]
      : EMPTY
    : scope === 'common'
      ? plan.common
      : plan.byUav[editUavId] ?? EMPTY;
  const { rows, total } = useMemo(() => legInfo(items), [items]);
  // Warning only: items inside the red / yellow unsafe terrain areas
  const unsafeTerrain = useSelector(getUnsafeTerrain);
  const flags = useMemo(() => terrainFlags(items, unsafeTerrain), [items, unsafeTerrain]);
  const redItems = flagged(flags, 'red');
  const yellowItems = flagged(flags, 'yellow');
  // Mission Planner "Alt Warn", as a warning only
  const altWarn = settings.altWarn ?? 0;
  const lowAlt = useMemo(() => lowAltItems(items, altWarn), [items, altWarn]);

  // Per-UAV plans are shown only for UAVs in the UAV slice: when the UAV being
  // edited is removed from it, stop editing its plan (the plan stays stored).
  useEffect(() => {
    if (scope === 'individual' && editUavId !== null && !allUavIds.includes(editUavId)) {
      dispatch(setEditUav(null));
    }
  }, [scope, editUavId, allUavIds, dispatch]);
  const editable = scope === 'common' ? !autoPlan || autoEditId !== null : editUavId !== null;
  // Auto plans changed by hand since they were generated
  const autoEdited = useMemo(
    () =>
      autoPlan
        ? planUavIds(autoPlan.uavIds).filter((id) => (autoPlan.editedAt?.[id] ?? 0) > autoPlan.createdAt)
        : EMPTY,
    [autoPlan]
  );
  const paramLabels = selectedIndex !== null && items[selectedIndex] ? PARAM_LABELS[items[selectedIndex].command] : null;

  // Who gets the plan: common -> the selected UAVs, else every UAV;
  // individual -> every connected UAV that has a plan.
  const targets = useMemo(() => {
    // Auto plan: the UAVs it was made for, those still connected
    if (autoPlan) {
      return planUavIds(autoPlan.uavIds.filter((id) => allUavIds.includes(id)));
    }

    if (scope === 'common') {
      const ids = selectedUavIds?.length ? selectedUavIds : allUavIds;
      return [...ids].sort();
    }

    // Connected UAVs only, like the list: a stored plan of a UAV that is not
    // connected is neither shown nor written.
    return Object.keys(plan.byUav)
      .filter((id) => plan.byUav[id]?.length && allUavIds.includes(id))
      .sort();
  }, [scope, selectedUavIds, allUavIds, plan.byUav, autoPlan]);

  // Auto plan: the UAVs to plan for are the map selection, never "all"
  const autoCandidates = useMemo(() => planUavIds(selectedUavIds ?? EMPTY), [selectedUavIds]);
  // What changed since the auto plan was generated (shown in the write dialog)
  const autoChanges = useMemo(() => {
    if (!autoPlan) {
      return null;
    }

    const planned = planUavIds(autoPlan.uavIds);
    const gone = planned.filter((id) => !allUavIds.includes(id));
    const selectionChanged =
      planned.length !== autoCandidates.length || planned.some((id, i) => id !== autoCandidates[i]);
    return { gone, selectionChanged };
  }, [autoPlan, allUavIds, autoCandidates]);

  // Per-UAV plans that were last changed before this session started: they
  // come from the persisted state, not from anything done today.
  const staleTargets = useMemo(() => {
    if (scope !== 'individual') {
      return EMPTY;
    }

    return targets.filter((id) => (plan.updatedAt?.[id] ?? 0) < SESSION_STARTED_AT);
  }, [scope, targets, plan.updatedAt]);
  const isStale = (id) => staleTargets.includes(id);
  const editColor = useMemo(
    () => (editUavId === null ? null : planColor(editUavId, planUavIds(allUavIds))),
    [editUavId, allUavIds]
  );
  // The UAV "Read from UAV" reads (see readFromUav)
  const readUavId = scope === 'individual' ? editUavId : autoPlan ? autoEditId : targets[0] ?? null;

  // "Read all": only CONNECTED UAVs. A UAV that has a plan in the panel but
  // is not connected has nothing to read, and asking would only produce a
  // guaranteed "UAV not connected" for it.
  const readAllIds = useMemo(() => [...allUavIds].sort(), [allUavIds]);

  // "Go to item": the UAVs whose mission this table shows.
  const gotoTargets = autoPlan
    ? autoEditId
      ? [autoEditId]
      : EMPTY
    : scope === 'common'
      ? targets
      : editUavId
        ? [editUavId]
        : EMPTY;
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

      // Written anyway: the terrain check is a warning, not a gate
      for (const id of ok) {
        const warnings = results[id]?.terrain_warnings ?? [];
        if (warnings.length > 0) {
          dispatch(
            showNotification({
              message:
                `UAV ${id} terrain warning: ${warnings.slice(0, 3).join('; ')}` +
                (warnings.length > 3 ? ` (+${warnings.length - 3} more)` : ''),
              semantics: MessageSemantics.WARNING,
            })
          );
        }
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
  const goToItem = () => {
    const request = gotoConfirm;
    setGotoConfirm(null);
    sendGoTo(request);
  };

  /**
   * Send `set_current` (confirmed by the operator before). `landing`: it is
   * the auto plan's "Land", so its time is kept for the next UAV's gap.
   */
  const sendGoTo = async ({ seq, command, uavIds, landing = false }) => {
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
        if (landing) {
          // The next UAV's gap counts from here (the actual "Land")
          for (const id of ok) {
            dispatch(markLandPressed(id));
          }
        }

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
        <ToggleButtonGroup
          exclusive
          size='small'
          value={scope}
          aria-label='Plan type'
          // Clicking the lit button gives null: keep the current choice
          onChange={(_event, value) => value && dispatch(setScope(value))}
        >
          <ToggleButton value='common' style={scopeButton} title='Every UAV flies the same plan, each one a height step higher'>
            <Group fontSize='small' style={{ marginRight: 6 }} />
            Same plan for all UAVs
          </ToggleButton>
          <ToggleButton value='individual' style={scopeButton} title='Each UAV gets a plan of its own'>
            <Person fontSize='small' style={{ marginRight: 6 }} />
            Separate plan per UAV
          </ToggleButton>
        </ToggleButtonGroup>
        {scope === 'common' && (
          <>
            <ToolbarDivider />
            <ActionButton
              tip={
                autoCandidates.length === 0
                  ? 'Select UAVs on the map'
                  : `Plan UAV ${autoCandidates.join(', ')} together: VTOL takeoff where each is parked → waypoint ahead → loiter on its own ring, with a launch order. Reads position, heading and wind from the UAVs; sends nothing to them.`
              }
              disabled={busy || autoCandidates.length === 0}
              startIcon={icon(FlightTakeoff)}
              onClick={() => setAutoDialog(true)}
            >
              {autoPlan ? 'Auto plan again' : 'Auto plan'}
            </ActionButton>
            {autoPlan && (
              <ActionButton
                tip='Drop the auto plan and bring back the common plan table (unchanged)'
                disabled={busy}
                startIcon={icon(Clear)}
                onClick={() => dispatch(clearAutoPlan())}
              >
                Clear auto plan
              </ActionButton>
            )}
            {autoPlan && (
              <ActionButton
                tip='Add items 4–8 to every UAV of the auto plan: a nested landing circuit of its own, stepping down to a straight final into the wind, VTOL land at its own point; lowest UAV first. Sends nothing to the UAVs.'
                disabled={busy}
                startIcon={icon(FlightLand)}
                onClick={() => setLandDialog(true)}
              >
                {autoPlan.landing ? 'Landing again' : 'Landing'}
              </ActionButton>
            )}
            {autoPlan?.landing && (
              <ActionButton
                tip='Drop the landing items 4–8 (the auto plan items 1–3 stay)'
                disabled={busy}
                startIcon={icon(Clear)}
                onClick={() => dispatch(clearAutoLanding())}
              >
                Clear landing
              </ActionButton>
            )}
          </>
        )}
      </Toolbar>

      <AutoPlanDialog open={autoDialog} uavIds={autoCandidates} onClose={() => setAutoDialog(false)} />
      {autoPlan && <LandingDialog open={landDialog} autoPlan={autoPlan} onClose={() => setLandDialog(false)} />}

      {scope === 'individual' && <UavPlanList staleIds={staleTargets} />}

      <SectionTitle>New items</SectionTitle>
      <Toolbar style={{ alignItems: 'flex-end', gap: 12 }}>
        <Setting label='WP radius (m)' value={settings.wpRadius} onChange={setSetting('wpRadius')} />
        <Setting label='Loiter radius (m)' value={settings.loiterRadius} onChange={setSetting('loiterRadius')} width={124} />
        <Setting label='Altitude (m)' value={settings.defaultAlt} onChange={setSetting('defaultAlt')} />
        <Tooltip
          arrow
          title='Like Mission Planner’s “Alt Warn”: waypoints and loiters below this altitude are flagged (takeoff, land and RTL are not checked). A warning only — the plan can still be written. 0 = off.'
        >
          <span>
            <Setting label='Low alt warn (m)' value={altWarn} width={124} onChange={setSetting('altWarn')} />
          </span>
        </Tooltip>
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

      <SectionTitle>
        {scope === 'individual' && editUavId !== null ? (
          <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
            <span
              style={{
                width: 10,
                height: 10,
                borderRadius: '50%',
                background: editColor,
                border: '1px solid rgba(0, 0, 0, 0.6)',
              }}
            />
            {`Plan of UAV ${editUavId}`}
          </span>
        ) : autoPlan ? (
          `Auto plan · UAV ${planUavIds(autoPlan.uavIds).join(', ')}${autoEditId ? ` · editing UAV ${autoEditId}` : ''}`
        ) : (
          'Plan'
        )}
      </SectionTitle>
      {autoPlan && <AutoPlanTable autoPlan={autoPlan} connectedIds={allUavIds} />}
      {autoPlan && (
        <Toolbar style={{ marginTop: 6, alignItems: 'center', gap: 8 }}>
          <span style={muted}>Edit plan of</span>
          <ToggleButtonGroup
            exclusive
            size='small'
            value={autoEditId ?? 'all'}
            aria-label='Auto plan to edit'
            onChange={(_event, value) => value && dispatch(setAutoEditUav(value === 'all' ? undefined : value))}
          >
            <ToggleButton value='all' style={scopeButton} title='Show every auto plan on the map, read-only'>
              View all
            </ToggleButton>
            {planUavIds(autoPlan.uavIds)
              .filter((id) => autoPlan.byUav[id])
              .map((id) => (
                <ToggleButton
                  key={id}
                  value={id}
                  style={scopeButton}
                  title={`Edit UAV ${id}'s auto plan: in the table below (command, params, lat / long, alt) and by dragging its points on the map`}
                >
                  <span
                    style={{
                      width: 10,
                      height: 10,
                      marginRight: 6,
                      borderRadius: '50%',
                      background: planColor(id, planUavIds(autoPlan.uavIds)),
                      border: '1px solid rgba(0, 0, 0, 0.6)',
                    }}
                  />
                  {`UAV ${id}`}
                </ToggleButton>
              ))}
          </ToggleButtonGroup>
        </Toolbar>
      )}
      {autoPlan && autoEdited.length > 0 && (
        <Box
          style={{
            display: 'flex',
            alignItems: 'flex-start',
            gap: 6,
            marginTop: 6,
            padding: '4px 8px',
            borderRadius: 4,
            background: TERRAIN_TINT.yellow,
          }}
        >
          <Warning fontSize='small' style={{ color: TERRAIN_ICON.yellow }} />
          <Typography variant='body2' style={{ fontSize: 12 }}>
            {`UAV ${autoEdited.join(', ')}: auto plan edited by hand. The planner's separation check, launch delays and landing gaps were made for the plan as generated and do not cover the changes — check the map. "Auto plan again" / "Landing again" re-plans from scratch.`}
          </Typography>
        </Box>
      )}
      {autoPlan?.landing && (
        <>
          <SectionTitle>Landing · lowest first</SectionTitle>
          <LandingTable
            autoPlan={autoPlan}
            busy={busy}
            // Confirmed in the landing table (with the live checks)
            onLand={(id) => {
              const { land } = autoLandingSeqs(autoPlan.byUav[id]);
              if (land !== null) {
                sendGoTo({ seq: land, command: LAND_START_COMMAND, uavIds: [id], landing: true });
              }
            }}
            onAbort={(id) => {
              const { loiter } = autoLandingSeqs(autoPlan.byUav[id]);
              if (loiter === null) {
                dispatch(showError(`UAV ${id}: no LOITER_UNLIM before its landing to go back to`));
              } else {
                setGotoConfirm({ seq: loiter, command: 'LOITER_UNLIM', uavIds: [id] });
              }
            }}
          />
        </>
      )}
      {(!autoPlan || autoEditId) && (
        <Toolbar
          right={
            <span style={muted}>
              {items.length} items · {(total / 1000).toFixed(2)} km
            </span>
          }
        >
          <ClickMapSwitch disabled={!editable} />
          <ActionButton
            tip='Insert a waypoint below the selected row (or at the end)'
            disabled={!editable}
            startIcon={icon(Add)}
            onClick={() => dispatch(addPlanItemBelow(selectedIndex))}
          >
            Add row
          </ActionButton>
          <RowActions
            index={editable ? selectedIndex : null}
            count={items.length}
            onMove={(by) => dispatch(movePlanItem({ index: selectedIndex, by }))}
            onDelete={() => dispatch(removePlanItem(selectedIndex))}
          />
        </Toolbar>
      )}

      {editable && (redItems.length > 0 || yellowItems.length > 0) && (
        <Box
          style={{
            display: 'flex',
            alignItems: 'flex-start',
            gap: 6,
            marginTop: 6,
            padding: '4px 8px',
            borderRadius: 4,
            background: redItems.length > 0 ? TERRAIN_TINT.red : TERRAIN_TINT.yellow,
          }}
        >
          <Warning fontSize='small' style={{ color: TERRAIN_ICON[redItems.length > 0 ? 'red' : 'yellow'] }} />
          <Typography variant='body2' style={{ fontSize: 12 }}>
            {redItems.length > 0 && `${itemList(redItems)} inside a red terrain area (terrain above the safety altitude). `}
            {yellowItems.length > 0 && `${itemList(yellowItems)} inside a yellow terrain area (within the safety margin). `}
            Warning only — the plan can still be written.
          </Typography>
        </Box>
      )}

      {editable && lowAlt.length > 0 && (
        <Box
          style={{
            display: 'flex',
            alignItems: 'flex-start',
            gap: 6,
            marginTop: 6,
            padding: '4px 8px',
            borderRadius: 4,
            background: LOW_ALT_TINT,
          }}
        >
          <Warning fontSize='small' style={{ color: LOW_ALT_COLOR }} />
          <Typography variant='body2' style={{ fontSize: 12 }}>
            {`Low alt on ${lowAlt.map((n) => `WP#${n}`).join(', ')}: below the ${altWarn} m warning. `}
            Warning only — the plan can still be written.
          </Typography>
        </Box>
      )}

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
                    style={{
                      background:
                        rowBackground({ selected: index === selectedIndex }) ??
                        (flags[index] ? TERRAIN_TINT[flags[index]] : undefined),
                    }}
                    onClick={() => dispatch(selectPlanItem(index))}
                  >
                    <td style={cell}>
                      <span style={{ display: 'inline-flex', alignItems: 'center', gap: 2 }}>
                        {index + 1}
                        {flags[index] && (
                          <Tooltip arrow title={TERRAIN_FLAG_TEXT[flags[index]]}>
                            <Warning style={{ fontSize: 15, color: TERRAIN_ICON[flags[index]] }} />
                          </Tooltip>
                        )}
                      </span>
                    </td>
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
                    <td
                      style={lowAlt.includes(index + 1) ? { ...cell, background: LOW_ALT_TINT, boxShadow: `inset 0 -2px ${LOW_ALT_COLOR}` } : cell}
                      title={lowAlt.includes(index + 1) ? `Below the ${altWarn} m low-altitude warning` : undefined}
                    >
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
      ) : autoPlan ? null : (
        <Typography variant='body2' style={{ margin: 8, opacity: 0.8 }}>
          Pick a UAV in the list above (Plan / Edit) to work on its mission.
        </Typography>
      )}

      <SectionTitle>File</SectionTitle>
      <Toolbar>
        <ActionButton
          tip='Save this plan as a Mission Planner .waypoints file'
          disabled={!editable || items.length === 0}
          startIcon={icon(SaveAlt)}
          onClick={saveFile}
        >
          Save file
        </ActionButton>
        <ActionButton
          tip='Load a Mission Planner .waypoints file into this plan (replaces it)'
          disabled={!editable}
          startIcon={icon(FolderOpen)}
          onClick={() => fileInput.current?.click()}
        >
          Load file
        </ActionButton>
        <input ref={fileInput} hidden type='file' accept='.waypoints,.txt' onChange={loadFile} />
        <ToolbarDivider />
        <ActionButton
          tip='Remove every row of this plan'
          disabled={!editable || items.length === 0}
          startIcon={icon(DeleteSweep)}
          onClick={clearPlan}
        >
          Clear plan
        </ActionButton>
      </Toolbar>

      <SectionTitle>Flight controller</SectionTitle>
      <Toolbar>
        <ActionButton
          tip={
            readUavId
              ? `Replace this plan with the mission stored on UAV ${readUavId}`
              : 'Choose a UAV first'
          }
          disabled={!editable || busy || !readUavId}
          startIcon={icon(CloudDownload)}
          onClick={readFromUav}
        >
          {readUavId ? `Read from UAV ${readUavId}` : 'Read from UAV'}
        </ActionButton>
        {scope === 'individual' && readAllIds.length > 1 && (
          <ActionButton
            tip='Read the mission off every connected UAV into its own plan. The UAVs are read one at a time, so this can take a while.'
            disabled={busy}
            startIcon={icon(CloudDownload)}
            onClick={readAllFromUavs}
          >
            {`Read all (${readAllIds.length})`}
          </ActionButton>
        )}
        <ToolbarDivider />
        {scope === 'individual' && editUavId !== null && (
          <ActionButton
            tip={`Write only the plan shown above, to UAV ${editUavId}`}
            color='primary'
            disabled={busy || items.length === 0}
            startIcon={icon(CloudUpload)}
            onClick={() => prepareWrite([editUavId])}
          >
            {`Write UAV ${editUavId}`}
          </ActionButton>
        )}
        <ActionButton
          tip={
            targets.length === 0
              ? scope === 'individual'
                ? 'No UAV has a plan yet'
                : 'No UAV connected'
              : autoPlan
                ? `Write each UAV its own auto plan (UAV ${targets.join(', ')}). You confirm before anything is sent.`
                : scope === 'individual'
                ? `Write every per-UAV plan at once (UAV ${targets.join(', ')}). Each UAV gets its own plan. You confirm before anything is sent.`
                : `Write this plan to UAV ${targets.join(', ')}. You confirm before anything is sent.`
          }
          variant='contained'
          color='primary'
          disabled={busy || targets.length === 0}
          startIcon={icon(CloudUpload)}
          onClick={() => prepareWrite()}
        >
          {busy
            ? 'Working…'
            : autoPlan
              ? `Write auto plan (${targets.length})`
              : scope === 'individual'
              ? `Write all plans (${targets.length})`
              : `Write to ${targets.length} UAV${targets.length === 1 ? '' : 's'}`}
        </ActionButton>
        <ToolbarDivider />
        <ActionButton
          tip={
            gotoItem
              ? 'Make the selected row the current mission item on the UAV (Mission Planner "Set WP"). In AUTO the UAV flies to it now.'
              : 'Select a row first'
          }
          disabled={busy || !gotoItem || gotoTargets.length === 0}
          startIcon={icon(SkipNext)}
          onClick={() =>
            setGotoConfirm({ seq: selectedIndex + 1, command: gotoItem.command, uavIds: [...gotoTargets] })
          }
        >
          {gotoItem ? `Go to item ${selectedIndex + 1}` : 'Go to item'}
        </ActionButton>
      </Toolbar>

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
            {scope === 'individual' || autoPlan
              ? 'Each UAV below is written its own plan. This replaces the mission stored on it. Nothing is started; each UAV is written and read back. Terrain is not a gate: what the terrain check finds is shown as a warning after writing.'
              : 'This replaces the mission stored on these UAVs. Nothing is started; each UAV is written and read back. Terrain is not a gate: what the terrain check finds is shown as a warning after writing.'}
          </Typography>

          {autoPlan && (
            <Typography gutterBottom variant='body2'>
              {`Auto plan: launch in this order — UAV ${(autoPlan.summary?.launch_order ?? []).join(' → ')} — after the delays shown in the panel. The separation is planned for that order.`}
            </Typography>
          )}
          {autoEdited.length > 0 && (
            <Typography gutterBottom variant='body2' style={{ color: LOW_ALT_COLOR }}>
              {`UAV ${autoEdited.join(', ')}: auto plan edited by hand. These changes are written as they are; the planner's separation check does not cover them.`}
            </Typography>
          )}
          {autoChanges?.selectionChanged && (
            <Typography gutterBottom variant='body2' style={{ color: LOW_ALT_COLOR }}>
              {`The map selection changed since this auto plan was made (it was made for UAV ${planUavIds(autoPlan.uavIds).join(', ')}). Only those UAVs are written; generate again to plan the current selection.`}
            </Typography>
          )}
          {autoChanges?.gone.length > 0 && (
            <Typography gutterBottom variant='body2' color='error'>
              {`UAV ${autoChanges.gone.join(', ')} is no longer connected and is not written. The other UAVs' separation was planned with it in the air — generate again if it will not fly.`}
            </Typography>
          )}

          {confirm &&
            Object.entries(confirm.plans).map(([id, p]) => {
              const alts = p.filter((i) => !NO_ALTITUDE.has(i.command)).map((i) => i.alt);
              const inTerrain = terrainFlags(p, unsafeTerrain).filter(Boolean).length;
              // Written plan, height step included
              const low = lowAltItems(p, altWarn);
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
                    {inTerrain > 0 && (
                      <Typography component='span' variant='body2' style={{ color: TERRAIN_ICON.red }}>
                        {` — ${inTerrain} item${inTerrain === 1 ? '' : 's'} in a terrain area`}
                      </Typography>
                    )}
                    {low.length > 0 && (
                      <Typography component='span' variant='body2' style={{ color: LOW_ALT_COLOR }}>
                        {` — low alt on ${low.map((n) => `WP#${n}`).join(', ')} (below ${altWarn} m)`}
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
