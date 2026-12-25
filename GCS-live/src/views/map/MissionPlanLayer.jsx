/**
 * @file Map side of the Plan Mission panel: the plan being edited (numbered
 * markers, the path between them, loiter circles, search / split areas), a
 * drag-to-move of those markers (the row's lat/lon follow, like Mission
 * Planner) and, only while the panel's "Click map to add" switch is on, a
 * click-to-add interaction. Shows the Auto plan or the Guided plan, whichever
 * the panel is set to. Only the plan's own markers react; the rest of the map
 * (UAVs, drawn features, map tools) is unaffected.
 *
 * Auto plan, one plan per UAV: the other UAVs' plans are drawn too, dashed and
 * in each UAV's colour, so the plan being edited can be kept clear of them.
 * Those are for reference only: they cannot be dragged or selected here.
 *
 * A marker of the plan being edited that lies inside an unsafe terrain area
 * (the red / yellow areas from the server) is drawn in that area's colour with
 * a halo: a warning only, the plan can still be written.
 */

import React, { useEffect, useMemo } from 'react';
import { useDispatch, useSelector } from 'react-redux';
import OLEvent from 'ol/events/Event';
import PointerInteraction from 'ol/interaction/Pointer';
import { Circle, Style, Text } from 'ol/style';

import { Feature, geom, interaction, layer, source } from '@collmot/ol-react';
import { createOLInteractionComponent } from '@collmot/ol-react/lib/interaction';

import {
  addGuidedStepAt,
  selectGuidedStep,
  updateGuidedStep,
} from '~/features/guided-plan/slice';
import { getSelectedTool } from '~/features/map/tools';
import { hasStepPosition, parseCenters } from '~/features/guided-plan/steps';
import { hasPosition, planColor, planUavIds, terrainFlags } from '~/features/mission-plan/plan';
import {
  LOITER_RADIUS_COMMANDS,
  addPlanItemAt,
  selectPlanItem,
  setAddOnMap,
  updatePlanItem,
} from '~/features/mission-plan/slice';
import { getUnsafeTerrain } from '~/features/terrain-safety/selectors';
import { getUAVIdList } from '~/features/uavs/selectors';
import { Tool } from '~/views/map/tools';
import { loiterCircleRing } from '~/features/swarm/loiter-preview';
import {
  lonLatFromMapViewCoordinate,
  mapViewCoordinateFromLonLat,
} from '~/utils/geography';
import { fill, stroke } from '~/utils/styles';

const COLORS = {
  VTOL_TAKEOFF: '#32cd32',
  TAKEOFF: '#32cd32',
  LOITER_UNLIM: '#ffa500',
  LOITER_TIME: '#ffa500',
  LOITER_TURNS: '#ffa500',
  LOITER_TO_ALT: '#ffa500',
  LAND: '#ff1744',
  VTOL_LAND: '#ff1744',
  SEARCH: '#e040fb',
  SPLIT: '#e040fb',
};
const colorOf = (command) => COLORS[command] ?? '#4fc3f7';

const markerStyleCache = new Map();
const markerStyle = (color, label, selected) => {
  const key = `${color}|${label}|${selected}`;
  if (!markerStyleCache.has(key)) {
    markerStyleCache.set(
      key,
      new Style({
        image: new Circle({
          radius: selected ? 11 : 9,
          fill: fill(color),
          stroke: stroke(selected ? 'white' : 'rgba(0,0,0,0.8)', selected ? 3 : 1.5),
        }),
        text: new Text({
          text: label,
          font: '700 11px sans-serif',
          fill: fill('black'),
        }),
        zIndex: selected ? 2 : 1,
      })
    );
  }

  return markerStyleCache.get(key);
};

/** Marker of an item inside an unsafe terrain area: area colour plus a halo. */
const TERRAIN_COLORS = {
  red: { fill: '#ff1744', halo: 'rgba(255, 23, 68, 0.3)' },
  yellow: { fill: '#ffd600', halo: 'rgba(255, 214, 0, 0.3)' },
};
const terrainMarkerStyleCache = new Map();
const terrainMarkerStyle = (flag, label, selected) => {
  const key = `${flag}|${label}|${selected}`;
  if (!terrainMarkerStyleCache.has(key)) {
    const colors = TERRAIN_COLORS[flag];
    terrainMarkerStyleCache.set(key, [
      new Style({
        image: new Circle({ radius: 16, fill: fill(colors.halo), stroke: stroke(colors.fill, 2, [4, 3]) }),
        zIndex: selected ? 2 : 1,
      }),
      new Style({
        image: new Circle({
          radius: selected ? 11 : 9,
          fill: fill(colors.fill),
          stroke: stroke(selected ? 'white' : 'black', selected ? 3 : 2),
        }),
        text: new Text({ text: label, font: '700 11px sans-serif', fill: fill('black') }),
        zIndex: selected ? 2 : 1,
      }),
    ]);
  }

  return terrainMarkerStyleCache.get(key);
};

const pathStyle = new Style({ stroke: stroke('rgba(255, 255, 0, 0.9)', 2) });

/** Path of the plan being edited, per-UAV view: solid, in the UAV's colour. */
const activePathStyleCache = new Map();
const activePathStyle = (color) => {
  if (!activePathStyleCache.has(color)) {
    activePathStyleCache.set(color, [
      new Style({ stroke: stroke('rgba(0, 0, 0, 0.6)', 5) }),
      new Style({ stroke: stroke(color, 3) }),
    ]);
  }

  return activePathStyleCache.get(color);
};

/** Another UAV's plan (reference only): dashed path, small dots, name tag. */
const otherStyleCache = new Map();
const otherStyles = (color) => {
  if (!otherStyleCache.has(color)) {
    otherStyleCache.set(color, {
      path: [
        new Style({ stroke: stroke('rgba(0, 0, 0, 0.45)', 4) }),
        new Style({ stroke: stroke(color, 2, [10, 6]) }),
      ],
      ring: new Style({ stroke: stroke(color, 1.5, [4, 6]) }),
      point: new Style({
        image: new Circle({ radius: 4, fill: fill(color), stroke: stroke('rgba(0,0,0,0.8)', 1) }),
      }),
    });
  }

  return otherStyleCache.get(color);
};

const nameTagCache = new Map();
const nameTagStyle = (color, text) => {
  const key = `${color}|${text}`;
  if (!nameTagCache.has(key)) {
    nameTagCache.set(
      key,
      new Style({
        image: new Circle({ radius: 5, fill: fill(color), stroke: stroke('rgba(0,0,0,0.8)', 1.5) }),
        text: new Text({
          text,
          font: '700 11px sans-serif',
          offsetY: -15,
          padding: [1, 4, 1, 4],
          fill: fill('black'),
          backgroundFill: fill(color),
          backgroundStroke: stroke('rgba(0,0,0,0.7)', 1),
        }),
      })
    );
  }

  return nameTagCache.get(key);
};

const ringStyleCache = new Map();
const ringStyle = (color) => {
  if (!ringStyleCache.has(color)) {
    ringStyleCache.set(color, new Style({ stroke: stroke(color, 1.5, [6, 6]) }));
  }

  return ringStyleCache.get(color);
};

const EMPTY = [];
/**
 * Feature id of a plan marker: `plan-marker:<row id>|<centre number>`. Built
 * from the row's own id, never its position: ol-react sets a feature's id only
 * once, so an id holding the row number went stale when rows were inserted,
 * and OpenLayers drops a feature whose id is already in the layer (markers
 * vanished, a drag moved the wrong row).
 */
const MARKER_ID = 'plan-marker:';
const round7 = (value) => Math.round(value * 1e7) / 1e7;
const M_PER_DEG_LAT = 111_320;

/** Square of side `side` m around a centre, as [lon, lat] points (closed). */
const squareRing = (lat, lon, side) => {
  const dLat = side / 2 / M_PER_DEG_LAT;
  const dLon = side / 2 / (M_PER_DEG_LAT * Math.cos((lat * Math.PI) / 180));
  return [
    [lon - dLon, lat - dLat],
    [lon + dLon, lat - dLat],
    [lon + dLon, lat + dLat],
    [lon - dLon, lat + dLat],
    [lon - dLon, lat - dLat],
  ];
};

/**
 * What to draw, independent of the plan kind:
 * [{ key, lat, lon, color, label, selected, onPath, ring, square }]
 */
const autoMarks = (items, selectedIndex, flags = []) =>
  items.flatMap((item, index) =>
    hasPosition(item)
      ? [{
          key: item.id,
          rowId: item.id,
          centre: 0,
          lat: item.lat,
          lon: item.lon,
          color: colorOf(item.command),
          label: String(index + 1),
          selected: index === selectedIndex,
          onPath: true,
          ring: LOITER_RADIUS_COMMANDS.has(item.command) && Math.abs(item.p3) > 0 ? Math.abs(item.p3) : 0,
          square: 0,
          terrain: flags[index] ?? null,
        }]
      : []
  );

const guidedMarks = (steps, selectedIndex) =>
  steps.flatMap((step, index) => {
    if (!hasStepPosition(step)) {
      return [];
    }

    let centers = [[step.lat, step.lon]];
    if (step.type === 'SPLIT') {
      try {
        centers = [...centers, ...parseCenters(step.extraCenters)];
      } catch {
        // the editor reports a bad entry on Start; draw what is valid
      }
    }

    const area = step.type === 'SEARCH' || step.type === 'SPLIT';
    return centers.map(([lat, lon], k) => ({
      key: `${step.id}.${k}`,
      rowId: step.id,
      centre: k,
      lat,
      lon,
      color: colorOf(step.type),
      // 5, 5b, 5c ... for the further split centres
      label: k === 0 ? String(index + 1) : `${index + 1}${String.fromCharCode(97 + k)}`,
      selected: index === selectedIndex,
      onPath: k === 0,
      ring: step.type === 'LOITER_UNLIM' && Math.abs(step.radius) > 0 ? Math.abs(step.radius) : 0,
      square: area && step.coverage > 0 ? step.coverage : 0,
    }));
  });

/**
 * Items of the Auto plan being edited. Per-UAV scope: only while that UAV is
 * in the UAV slice; a removed UAV's plan is not drawn.
 */
const selectEditedItems = (state) => {
  const { scope, common, byUav, editUavId, autoPlan } = state.missionPlan;
  if (scope === 'common') {
    // An active auto plan replaces the common plan on the map: the auto plan
    // of the UAV picked for editing is drawn here (draggable), the others
    // read-only (useOtherPlans). None picked = nothing can be dragged.
    if (autoPlan) {
      const id = autoPlan.editUavId;
      return (id !== undefined && autoPlan.byUav[id]) || EMPTY;
    }

    return common;
  }

  return getUAVIdList(state).includes(editUavId) ? byUav[editUavId] ?? EMPTY : EMPTY;
};

const usePlanMarks = () => {
  const guided = useSelector((state) => state.missionPlan.missionType === 'guided');
  const items = useSelector(selectEditedItems);
  const autoSelected = useSelector((state) => state.missionPlan.selectedIndex);
  const steps = useSelector((state) => state.guidedPlan?.steps ?? EMPTY);
  const guidedSelected = useSelector((state) => state.guidedPlan?.selectedIndex ?? null);
  const unsafeTerrain = useSelector(getUnsafeTerrain);

  return useMemo(
    () =>
      guided
        ? guidedMarks(steps, guidedSelected)
        : autoMarks(items, autoSelected, terrainFlags(items, unsafeTerrain)),
    [guided, items, autoSelected, steps, guidedSelected, unsafeTerrain]
  );
};

/**
 * Per-UAV Auto plans to draw besides the one being edited: [{ uavId, color,
 * items }], plus the colour of the edited plan (null outside that view).
 */
const useOtherPlans = () => {
  const missionPlan = useSelector((state) => state.missionPlan);
  const uavIds = useSelector(getUAVIdList);
  const { missionType, scope, byUav, editUavId, autoPlan } = missionPlan;
  const hidden = missionPlan.hiddenPlans ?? EMPTY;

  return useMemo(() => {
    // 'common' scope with an auto plan: every generated plan, read-only, in
    // its UAV's colour
    if (missionType !== 'guided' && scope === 'common' && autoPlan) {
      const ids = planUavIds(autoPlan.uavIds);
      const editId = autoPlan.editUavId !== undefined && autoPlan.byUav[autoPlan.editUavId] ? autoPlan.editUavId : null;
      const others = ids
        .filter((id) => id !== editId && autoPlan.byUav[id]?.length)
        .map((id) => ({ uavId: id, color: planColor(id, ids), items: autoPlan.byUav[id] }));
      return { others, activeColor: editId === null ? null : planColor(editId, ids), landTags: true };
    }

    if (missionType === 'guided' || scope !== 'individual') {
      return { others: EMPTY, activeColor: null };
    }

    const ids = planUavIds(uavIds);
    const others = ids
      .filter((id) => id !== editUavId && !hidden.includes(id) && byUav[id]?.length)
      .map((id) => ({ uavId: id, color: planColor(id, ids), items: byUav[id] }));
    return { others, activeColor: ids.includes(editUavId) ? planColor(editUavId, ids) : null };
  }, [missionType, scope, byUav, editUavId, hidden, uavIds, autoPlan]);
};

/**
 * Read-only features of the other UAVs' plans (none of them draggable).
 *
 * `landTags` (auto plan only): DO_LAND_START, a marker the aircraft does not
 * fly to, is left out of the path and the VTOL_LAND point is tagged
 * "Land <UAV>", so each UAV's landing circuit reads loiter → A → B → C → land.
 */
const otherPlanFeatures = (others, { landTags = false } = {}) => {
  const out = [];
  for (const { uavId, color, items } of others) {
    const styles = otherStyles(color);
    const positioned = items.filter(
      (item) => hasPosition(item) && !(landTags && item.command === 'DO_LAND_START')
    );
    const path = positioned.map((item) => mapViewCoordinateFromLonLat([item.lon, item.lat]));
    if (path.length > 1) {
      out.push(
        <Feature key={`plan.other.${uavId}.path`} id={`plan-other:${uavId}:path`} style={styles.path}>
          <geom.LineString coordinates={path} />
        </Feature>
      );
    }

    for (const [k, item] of positioned.entries()) {
      const radius = LOITER_RADIUS_COMMANDS.has(item.command) ? Math.abs(item.p3) : 0;
      if (radius > 0) {
        out.push(
          <Feature key={`plan.other.${uavId}.ring.${item.id}`} id={`plan-other:${uavId}:ring:${item.id}`} style={styles.ring}>
            <geom.LineString
              coordinates={loiterCircleRing(item.lat, item.lon, radius).map((p) => mapViewCoordinateFromLonLat(p))}
            />
          </Feature>
        );
      }

      out.push(
        <Feature
          key={`plan.other.${uavId}.pt.${item.id}`}
          id={`plan-other:${uavId}:pt:${item.id}`}
          style={
            k === 0
              ? nameTagStyle(color, `UAV ${uavId}`)
              : landTags && item.command === 'VTOL_LAND'
                ? nameTagStyle(color, `Land ${uavId}`)
                : styles.point
          }
        >
          <geom.Point coordinates={path[k]} />
        </Feature>
      );
    }
  }

  return out;
};

export const MissionPlanLayer = () => {
  const marks = usePlanMarks();
  const { others, activeColor, landTags } = useOtherPlans();

  const features = useMemo(() => {
    // The other UAVs' plans first, so the plan being edited is drawn on top.
    const background = otherPlanFeatures(others, { landTags });
    const out = [];
    const path = [];
    for (const mark of marks) {
      const at = mapViewCoordinateFromLonLat([mark.lon, mark.lat]);
      if (mark.onPath) {
        path.push(at);
      }

      if (mark.ring) {
        out.push(
          <Feature key={`plan.ring.${mark.key}`} id={`plan-ring:${mark.key}`} style={ringStyle(mark.color)}>
            <geom.LineString
              coordinates={loiterCircleRing(mark.lat, mark.lon, mark.ring).map((p) =>
                mapViewCoordinateFromLonLat(p)
              )}
            />
          </Feature>
        );
      }

      if (mark.square) {
        out.push(
          <Feature key={`plan.area.${mark.key}`} id={`plan-area:${mark.key}`} style={ringStyle(mark.color)}>
            <geom.LineString
              coordinates={squareRing(mark.lat, mark.lon, mark.square).map((p) =>
                mapViewCoordinateFromLonLat(p)
              )}
            />
          </Feature>
        );
      }

      out.push(
        <Feature
          key={`plan.marker.${mark.key}`}
          id={`${MARKER_ID}${mark.rowId}|${mark.centre}`}
          style={
            mark.terrain
              ? terrainMarkerStyle(mark.terrain, mark.label, mark.selected)
              : markerStyle(mark.color, mark.label, mark.selected)
          }
        >
          <geom.Point coordinates={at} />
        </Feature>
      );
    }

    if (path.length > 1) {
      out.unshift(
        <Feature key='plan.path' id='plan-path' style={activeColor ? activePathStyle(activeColor) : pathStyle}>
          <geom.LineString coordinates={path} />
        </Feature>
      );
    }

    return [...background, ...out];
  }, [marks, others, activeColor, landTags]);

  if (features.length === 0) {
    return null;
  }

  return (
    <layer.Vector zIndex={1000}>
      <source.Vector>{features}</source.Vector>
    </layer.Vector>
  );
};

/** Marker being dragged: which row (by id) / centre and where it is now. */
class PlanMarkerEvent extends OLEvent {
  constructor(type, id, coordinate) {
    super(type);
    const [rowId, centre] = id.slice(MARKER_ID.length).split('|');
    const [lon, lat] = lonLatFromMapViewCoordinate(coordinate);
    this.rowId = rowId;
    this.centre = Number(centre);
    this.lat = round7(lat);
    this.lon = round7(lon);
  }
}

/**
 * Press on a plan marker and drag it. Takes the press only when it lands on a
 * plan marker, so map panning and every other tool work as before.
 */
class DragPlanMarkerInteraction extends PointerInteraction {
  constructor({ hitTolerance = 6 } = {}) {
    super({
      handleDownEvent: (event) => {
        const feature = event.map.forEachFeatureAtPixel(
          event.pixel,
          (f) => (String(f.getId() ?? '').startsWith(MARKER_ID) ? f : undefined),
          { hitTolerance }
        );
        if (!feature) {
          return false;
        }

        this.id_ = String(feature.getId());
        this.dispatchEvent(new PlanMarkerEvent('planmarkerpick', this.id_, event.coordinate));
        return true; // the press is ours: no map pan, no click-to-add
      },
      handleDragEvent: (event) => {
        if (this.id_ && this.targetPointers.length === 1) {
          this.dispatchEvent(new PlanMarkerEvent('planmarkermove', this.id_, event.coordinate));
        }
      },
      handleUpEvent: () => {
        this.id_ = null;
        return false;
      },
    });
    this.id_ = null;
  }
}

const DragPlanMarkers = createOLInteractionComponent(
  'DragPlanMarkers',
  () => new DragPlanMarkerInteraction(),
  {
    events: ['planmarkerpick', 'planmarkermove'],
    eventMap: { onPick: 'planmarkerpick', onMove: 'planmarkermove' },
  }
);

/** Rewrites centre `centre` (1 = first extra) of a SPLIT step's extra centres. */
const movedExtraCentres = (text, centre, lat, lon) => {
  let centres;
  try {
    centres = parseCenters(text);
  } catch {
    return null; // a bad entry is not drawn, so it cannot be dragged
  }

  if (!centres[centre - 1]) {
    return null;
  }

  centres[centre - 1] = [lat, lon];
  return centres.map(([a, b]) => `${a},${b}`).join('; ');
};

/**
 * Plan markers on the map: drag to move (lat/lon of the row follow), click to
 * select the row; and, while "Click map to add" is on, click to add.
 */
export const MissionPlanAddInteraction = () => {
  const dispatch = useDispatch();
  const active = useSelector((state) => state.missionPlan.addOnMap);
  const guided = useSelector((state) => state.missionPlan.missionType === 'guided');
  const tool = useSelector(getSelectedTool);

  // Picking a map tool (Draw point for swarm goals, polygons, …) ends plan
  // clicking, so a click never lands in both the plan and the map features.
  useEffect(() => {
    if (active && tool !== Tool.SELECT) {
      dispatch(setAddOnMap(false));
    }
  }, [active, tool, dispatch]);

  const steps = useSelector((state) => state.guidedPlan?.steps ?? EMPTY);
  const items = useSelector(selectEditedItems);

  // Only with the normal select tool: drawing tools keep every click.
  if (tool !== Tool.SELECT) {
    return null;
  }

  // Row number now, from the marker's row id (rows may have been renumbered)
  const indexOf = (rowId) => (guided ? steps : items).findIndex((row) => row.id === rowId);
  const select = ({ rowId }) => {
    const index = indexOf(rowId);
    if (index >= 0) {
      dispatch(guided ? selectGuidedStep(index) : selectPlanItem(index));
    }
  };

  const move = ({ rowId, centre, lat, lon }) => {
    const index = indexOf(rowId);
    if (index < 0) {
      return;
    }

    if (!guided) {
      dispatch(updatePlanItem({ index, changes: { lat, lon } }));
    } else if (centre === 0) {
      dispatch(updateGuidedStep({ index, changes: { lat, lon } }));
    } else {
      const extraCenters = movedExtraCentres(steps[index]?.extraCenters, centre, lat, lon);
      if (extraCenters !== null) {
        dispatch(updateGuidedStep({ index, changes: { extraCenters } }));
      }
    }
  };

  // Mounted after Draw (key changes with the switch), so a press on a marker
  // is taken by the drag first and never also adds a new point.
  return (
    <>
      {active ? (
        <interaction.Draw
          type='Point'
          onDrawEnd={(event) => {
            const [lon, lat] = lonLatFromMapViewCoordinate(
              event.feature.getGeometry().getCoordinates()
            );
            dispatch(guided ? addGuidedStepAt({ lat, lon }) : addPlanItemAt({ lat, lon }));
          }}
        />
      ) : null}
      <DragPlanMarkers
        key={active ? 'drag-after-draw' : 'drag'}
        onPick={select}
        onMove={move}
      />
    </>
  );
};
