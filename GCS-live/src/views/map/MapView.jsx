import config from 'config';
import filter from 'lodash-es/filter';
import partial from 'lodash-es/partial';
import unary from 'lodash-es/unary';
import PropTypes from 'prop-types';
import React, { useEffect, useRef, useState } from 'react';
import { connect } from 'react-redux';
import { Point } from 'ol/geom';
import { Fill, Style, Text } from 'ol/style';
import { MessageSemantics } from '~/features/snackbar/types';
import { Map, View, control, interaction, withMap } from '@collmot/ol-react';
import { showNotification } from '~/features/snackbar/slice';

import * as Condition from './conditions';
import {
  SelectNearestFeature,
  ShowContextMenu,
  TrackNearestFeature,
  TransformFeatures,
} from './interactions';
import { Layers, stateObjectToLayer } from './layers';
import DrawingToolbar from './DrawingToolbar';
import MapContextMenu from './MapContextMenu';
import MapReferenceRequestHandler from './MapReferenceRequestHandler';
import MapToolbar from './MapToolbar';
import { isDrawingTool, Tool, toolToDrawInteractionProps } from './tools';

import Widget from '~/components/Widget';
import { handleError } from '~/error-handling';
import {
  addFeature,
  showDetailsForFeatureInTooltipOrGivenFeature,
} from '~/features/map-features/actions';
import NearestItemTooltip from '~/features/session/NearestItemTooltip';
import { setFeatureIdForTooltip } from '~/features/session/slice';
import mapViewManager from '~/mapViewManager';
import {
  canLayerTriggerTooltip,
  getVisibleSelectableLayers,
  isLayerVisibleAndSelectable,
} from '~/model/layers';
import { FeatureType } from '~/model/features';
import {
  createFeatureFromOpenLayers,
  handleFeatureUpdatesInOpenLayers,
  isFeatureTransformable,
} from '~/model/openlayers';
import { updateMapViewSettings } from '~/features/map/view';
import {
  addToSelection,
  setSelection,
  removeFromSelection,
} from '~/features/map/selection';
import { getSelectedTool } from '~/features/map/tools';
import { getSelectedFeatureIds } from '~/features/map-features/selectors';
import { getVisibleLayersInOrder } from '~/selectors/ordered';
import { getExtendedCoordinateFormatter } from '~/selectors/formatting';
import { subscribeTerrainUpdates } from '~/utils/terrain';
import {
  TerrainSafetySync,
  TerrainSafetyWidget,
  TerrainUnsafeAreasLayer,
} from './TerrainUnsafeAreas';
import {
  MissionPlanAddInteraction,
  MissionPlanLayer,
} from './MissionPlanLayer';
import {
  getMapViewCenterPosition,
  getMapViewRotationAngle,
} from '~/selectors/map';
import { getSelection } from '~/selectors/selection';
import { hasFeature } from '~/utils/configuration';
import {
  mapViewCoordinateFromLonLat,
  findFeaturesById,
  bearing,
  lonLatFromMapViewCoordinate,
  measureFeature,
} from '~/utils/geography';
import {
  primaryColor,
  thinOutline,
  whiteThickOutline,
  whiteThinOutline,
} from '~/utils/styles';
import { toDegrees } from '~/utils/math';
import 'ol/ol.css';
import { ImageLayer } from './layers/image';
import { closeOnLoadImage } from '~/features/show/slice';
import store from '~/store';
import { useSelector, useDispatch } from 'react-redux';
import { setUserMarker } from '~/features/map/tools';
import { scrollToMapLocation } from '~/signals';
import UAV from '~/model/uav';
import { showError } from '~/features/snackbar/actions';
import { getUAVById } from '~/features/uavs/selectors';

/* ********************************************************************** */

/**
 * React component that renders the layers of the map in the main window.
 *
 * @returns {JSX.Node[]}  the layers of the map
 */
const MapViewLayersPresentation = ({
  layers,
  onFeaturesModified,
  selectedTool,
}) => {
  const Load = useSelector((state) => state.show.onLoadImage.Load);
  const dispatch = useDispatch();
  let zIndex = 0;
  const renderedLayers = [];

  const semantics = {
    SUCCESS: MessageSemantics.SUCCESS,
    INFO: MessageSemantics.INFO,
    ERROR: MessageSemantics.ERROR,
    WARNING: MessageSemantics.WARNING,
  };

  const [imageName, setImageName] = useState([]);

  const ground_ip = '192.168.6.215';

  useEffect(() => {
    if (!Load) return;
    (async () => {
      try {
        const res = await fetch(`http://${ground_ip}:8000/get_image_list`);
        store.dispatch(
          showNotification({
            message: `request sent`,
            semantics: semantics.SUCCESS,
          })
        );
        if (!res.ok) {
          store.dispatch(
            showNotification({
              message: 'Downloading Image failed',
              semantics: semantics.ERROR,
            })
          );
          return;
        }
        const data = await res.json();
        setImageName(data?.result);
        dispatch(closeOnLoadImage());
        store.dispatch(
          showNotification({
            message: 'Image Loaded Succesfully',
            semantics: semantics.SUCCESS,
          })
        );
      } catch (e) {
        store.dispatch(
          showNotification({
            message: 'Something went wrong',
            semantics: semantics.ERROR,
          })
        );
      }
    })();
  }, [Load]);

  for (const layer of layers) {
    if (layer.type in Layers) {
      renderedLayers.push(
        stateObjectToLayer(layer, {
          onFeaturesModified,
          selectedTool,
          zIndex,
        })
      );
      zIndex++;
    }
  }

  if (imageName.length != 0) {
    for (const name in imageName) {
      const location = imageName[name].split('.jpg')[0].split('_');
      const Cutomlayer = {
        parameters: {
          image: {
            data: `http://${ground_ip}:8000/get_image/${imageName[name]}`,
          },
          transform: {
            position: { lon: location[10], lat: location[9] },
            angle: 0,
            scale: 5,
          },
        },
      };
      renderedLayers.push(<ImageLayer layer={Cutomlayer} zIndex={6} />);
    }
  }

  return renderedLayers;
};

MapViewLayersPresentation.propTypes = {
  layers: PropTypes.arrayOf(PropTypes.object),
  onFeaturesModified: PropTypes.func,
  selectedTool: PropTypes.string.isRequired,
};

/**
 * Connects the map view layers to the Redux store.
 */
const MapViewLayers = connect(
  // mapStateToProps
  (state) => ({
    layers: getVisibleLayersInOrder(state),
    selectedTool: getSelectedTool(state),
  })
)(MapViewLayersPresentation);

/* ********************************************************************** */

const MapViewControlsPresentation = ({
  formatCoordinate,
  showMouseCoordinates,
  showScaleLine,
}) => {
  // An SRTM elevation lookup resolves asynchronously, after the readout was
  // drawn with "Elev: ---". When it arrives, redraw the readout for the point
  // the mouse is still over. It must be redrawn in place: a freshly mounted
  // OpenLayers MousePosition control starts blank and stays hidden until the
  // next mouse move, so remounting it made the whole box vanish every time an
  // elevation came in.
  const mousePositionRef = useRef(null);
  const lastPointer = useRef(null);

  useEffect(() => {
    const remember = (event) => {
      lastPointer.current = { clientX: event.clientX, clientY: event.clientY };
    };
    window.addEventListener('pointermove', remember, { passive: true });

    const unsubscribe = subscribeTerrainUpdates(() => {
      const control = mousePositionRef.current?.control;
      const pointer = lastPointer.current;

      // "hidden" means the mouse is off the map; leave the box hidden then.
      if (control && pointer && control.element.style.visibility !== 'hidden') {
        control.handleMouseMove(pointer);
      }
    });

    return () => {
      window.removeEventListener('pointermove', remember);
      unsubscribe();
    };
  }, []);

  return (
    <>
      <control.Zoom />
      <control.Attribution collapsed collapsible collapseLabel='&laquo;' />
      {showMouseCoordinates && (
        <control.MousePosition
          ref={mousePositionRef}
          hideWhenOut
          projection='EPSG:4326'
          coordinateFormat={formatCoordinate}
        />
      )}
      {showScaleLine && (
        <control.ScaleLine key='control.ScaleLine' minWidth={128} />
      )}
    </>
  );
};

MapViewControlsPresentation.propTypes = {
  formatCoordinate: PropTypes.func,
  showMouseCoordinates: PropTypes.bool,
  showScaleLine: PropTypes.bool,
};

/**
 * React component that renders the standard OpenLayers controls that we
 * use on the map in the main window
 */
const MapViewControls = connect(
  // mapStateToProps
  (state) => ({
    formatCoordinate: getExtendedCoordinateFormatter(state),
    ...state.settings.display,
  })
)(MapViewControlsPresentation);

const AutopanPresentaion = ({ isAutoPan, lat, lon, zoom, angle }) => {
  const [count, setCount] = useState(0);
  useEffect(() => {
    let interval;
    if (isAutoPan) {
      interval = setInterval(() => {
        setCount((prev) => prev + 1);
      }, 2000);
    }
    return () => clearInterval(interval);
  }, [isAutoPan]);

  useEffect(() => {
    if (count) {
      scrollToMapLocation({ lat, lon }, { zoom, rotation: angle });
    }
  }, [count]);

  return <div />;
};

const AutoPanComponent = connect(
  (state) => {
    const uav = getUAVById(state, state.map.autopan.uavid);
    return {
      ...state.map.autopan,
      zoom: state.map.view.zoom,
      angle: getMapViewRotationAngle(state),
      lat: uav ? uav?.position.lat : 0,
      lon: uav ? uav?.position.lon : 0,
    };
  },
  (dispatch) => ({})
)(AutopanPresentaion);

/* ********************************************************************** */

/**
 * React component that renders the toolbar of the map in the main window.
 *
 * @returns {JSX.Node[]}  the toolbars on the map
 */
const MapViewToolbars = () => {
  const toolbars = [];

  toolbars.push(
    <Widget
      key='Widget.MapToolbar'
      style={{ top: 8, left: 8 + 24 + 8 }}
      showControls={false}
    >
      <MapToolbar />
    </Widget>
  );

  toolbars.push(<TerrainSafetyWidget key='Widget.TerrainSafety' />);

  if (hasFeature('mapFeatures')) {
    toolbars.push(
      <Widget
        key='Widget.DrawingToolbar'
        style={{ top: 8 + 48 + 8, left: 8 }}
        showControls={false}
      >
        <DrawingToolbar />
      </Widget>
    );
  }

  return toolbars;
};

/* ********************************************************************** */

/**
 * Outline of the path that is currently being drawn. Mirrors the way the
 * features layer styles a finished line string so that the sketch does not
 * change its appearance when the drawing is completed.
 */
const sketchOutlineStyles = [
  new Style({ stroke: whiteThickOutline }),
  new Style({ stroke: thinOutline(primaryColor) }),
];

/**
 * Returns the bearing of the last non-degenerate segment of a path, i.e. the
 * direction in which the path is currently being extended.
 *
 * Right after a vertex is placed, the pointer coincides with it and the last
 * segment has zero length; the segment before it is used then so that the
 * readout does not jump to 0°.
 *
 * @param  {number[][]}  points  the points of the path, in lon-lat order
 * @return {number|undefined}  the bearing in degrees, in the [0; 360) range,
 *         or undefined if the path has no segment of non-zero length
 */
const bearingOfLastSegment = (points) => {
  for (let i = points.length - 1; i > 0; i--) {
    const [start, end] = [points[i - 1], points[i]];
    if (start[0] !== end[0] || start[1] !== end[1]) {
      return bearing(start, end);
    }
  }

  return undefined;
};

/**
 * Style function of the path that is currently being drawn; adds a length and
 * bearing readout next to the pointer that is recalculated from the sketch
 * geometry on every render, so it follows the pointer while the path is being
 * drawn.
 *
 * @param  {ol.Feature}  olFeature  the sketch feature of the draw interaction
 * @return {ol.style.Style[]}  the styles of the sketch feature
 */
const sketchStyle = (olFeature) => {
  const coordinates = olFeature.getGeometry().getCoordinates();
  const points = coordinates.map(unary(lonLatFromMapViewCoordinate));

  // `measureFeature()` works on our own feature representation, which stores
  // its points in lon-lat, while the sketch geometry is in map view
  // coordinates. Going through it keeps the units and the rounding of the
  // live readout identical to the label of the finished feature.
  const length = measureFeature({ type: FeatureType.LINE_STRING, points });
  const heading = bearingOfLastSegment(points);

  return [
    ...sketchOutlineStyles,
    new Style({
      // The last sketch coordinate is the one that follows the pointer
      geometry: new Point(coordinates.at(-1)),
      text: new Text({
        font: '20px sans-serif',
        fill: new Fill({ color: 'black' }),
        offsetY: -15,
        stroke: whiteThinOutline,
        text:
          heading === undefined
            ? length
            : `${length}\n${heading.toFixed(1)}°`,
        textAlign: 'center',
        textBaseline: 'bottom',
      }),
    }),
  ];
};

/**
 * Event handler that is called when the user starts drawing a new feature on
 * the map; attaches the live length readout to the sketch geometry of a path.
 *
 * The style has to be set on the sketch feature itself because the draw
 * interaction of `@collmot/ol-react` does not forward a `style` prop to
 * OpenLayers. Other drawing tools are left with the default sketch style.
 *
 * @param  {ol.interaction.Draw.Event}  event  the event dispatched by the
 *         draw interaction
 */
const showLengthWhileDrawing = (event) => {
  const { feature } = event;

  if (feature?.getGeometry()?.getType() === 'LineString') {
    feature.setStyle(sketchStyle);
  }
};

/**
 * React component that renders the active interactions of the map.
 *
 * @param  {Object}  props    the props of the component
 * @returns {JSX.Node[]}  the interactions on the map
 */
const MapViewInteractions = withMap((props) => {
  const {
    onDrawEnded,
    onAddFeaturesToSelection,
    onFeaturesTransformed,
    onNearestFeatureChanged,
    onRemoveFeaturesFromSelection,
    onSetSelectedFeatures,
    onSingleFeatureSelected,
    selectedFeaturesProvider,
    selectedTool,
  } = props;
  const interactions = [];

  // Common interactions that can be used regardless of the selected tool
  /* Alt + Shift + drag --> Rotate view */
  /* Alt + Shift + middle button drag --> Rotate and zoom view */
  interactions.push(
    <interaction.DragRotate
      key='DragRotate'
      condition={Condition.altShiftKeysOnly}
    />,
    <interaction.DragRotateAndZoom
      key='DragRotateAndZoom'
      condition={Condition.altShiftKeyAndMiddleMouseButton}
    />,
    /* Custom "interaction" that is responsible for managing the tooltip that
     * shows the properties of the nearest UAV. */
    <TrackNearestFeature
      key='TrackNearestFeature'
      layers={canLayerTriggerTooltip}
      hitTolerance={4}
      onNearestFeatureChanged={onNearestFeatureChanged}
    />
  );

  if (selectedTool === Tool.PAN) {
    interactions.push(
      /* PAN mode | Ctrl/Cmd + Drag --> Box select features */
      <interaction.DragBox
        key='DragBox.setSelection'
        condition={Condition.platformModifierKeyOnly}
        onBoxEnd={onSetSelectedFeatures}
      />
    );
  }

  if (selectedTool === Tool.SELECT) {
    interactions.push(
      /* SELECT mode |
          click --> Select nearest feature
          Shift + Click --> Add nearest feature to selection
          PlatMod + Click --> Toggle nearest feature in selection
          Alt + Click --> Remove nearest feature from selection */
      <SelectNearestFeature
        key='SelectNearestFeature'
        activateCondition={Condition.doubleClick}
        addCondition={Condition.shiftKeyOnly}
        layers={isLayerVisibleAndSelectable}
        removeCondition={Condition.altKeyOnly}
        toggleCondition={Condition.platformModifierKeyOnly}
        threshold={16}
        onSelect={onSingleFeatureSelected}
      />,

      /* We cannot add "Drag --> Set selected features" here because it
       * interferes with the SelectNearestFeature interaction */

      /* SELECT mode | Shift + Drag --> Box add features to selection */
      <interaction.DragBox
        key='DragBox.addToSelection'
        condition={Condition.shiftKeyOnly}
        onBoxEnd={onAddFeaturesToSelection}
      />,

      /* SELECT mode | Alt + Drag --> Box remove features from selection */
      <interaction.DragBox
        key='DragBox.removeFromSelection'
        condition={Condition.altKeyOnly}
        onBoxEnd={onRemoveFeaturesFromSelection}
      />,

      /* SELECT mode |
           Drag a feature --> Move a feature to a new location
           Alt + Drag --> Rotate a feature.
         This must come last in order to ensure that it will get the
         chance to process events before DragBox so Alt+something will not
         start a drag-box when clicking on a selected feature */
      <TransformFeatures
        key='TransformFeatures'
        featureProvider={selectedFeaturesProvider}
        moveCondition={Condition.noModifierKeys}
        rotateCondition={Condition.altKeyOnly}
        onTransformEnd={onFeaturesTransformed}
      />
    );
  }

  if (selectedTool === Tool.ZOOM) {
    interactions.push(
      /* ZOOM mode | Drag --> Box zoom in */
      <interaction.DragZoom key='DragZoom.in' condition={Condition.always} />,

      /* ZOOM mode | Shift + Drag --> Box zoom out */
      <interaction.DragZoom
        key='DragZoom.out'
        out
        condition={Condition.shiftKeyOnly}
      />
    );
  }

  if (isDrawingTool(selectedTool)) {
    interactions.push(
      /* DRAW mode | Click --> Draw a new feature | Esc -> Abort drawing */
      <interaction.AbortableDraw
        key='Draw'
        {...toolToDrawInteractionProps(selectedTool, props.map)}
        onDrawStart={showLengthWhileDrawing}
        onDrawEnd={onDrawEnded}
        abortCondition={Condition.escapeKeyDown}
      />
    );
  }

  /* Tool.EDIT_FEATURE will be handled in the FeaturesLayer component */

  return interactions;
});

MapViewInteractions.propTypes = {
  selectedFeaturesProvider: PropTypes.func,
  selectedTool: PropTypes.string.isRequired,

  onAddFeaturesToSelection: PropTypes.func,
  onDrawEnded: PropTypes.func,
  onFeaturesTransformed: PropTypes.func,
  onNearestFeatureChanged: PropTypes.func,
  onRemoveFeaturesFromSelection: PropTypes.func,
  onSetSelectedFeatures: PropTypes.func,
  onSingleFeatureSelected: PropTypes.func,
};

/* ********************************************************************** */

const MAP_STYLE = {
  // Vector tile based maps assume that there is a light background
  background: '#f8f4f0',
  height: '100%',
};

const toolClasses = {
  [Tool.SELECT]: 'tool-select',
  [Tool.ZOOM]: 'tool-zoom',
  [Tool.PAN]: 'tool-pan',
  [Tool.DRAW_POINT]: 'tool-draw tool-draw-point',
  [Tool.DRAW_CIRCLE]: 'tool-draw tool-draw-circle',
  [Tool.DRAW_RECTANGLE]: 'tool-draw tool-draw-rectangle',
  [Tool.DRAW_PATH]: 'tool-draw tool-draw-path',
  [Tool.DRAW_POLYGON]: 'tool-draw tool-draw-polygon',
  [Tool.CUT_HOLE]: 'tool-edit tool-cut-hole',
  [Tool.EDIT_FEATURE]: 'tool-edit tool-edit-feature',
};

/**
 * React component for the map of the main window.
 */
class MapViewPresentation extends React.Component {
  static propTypes = {
    dispatch: PropTypes.func.isRequired,

    center: PropTypes.arrayOf(PropTypes.number),
    rotation: PropTypes.number,
    selection: PropTypes.arrayOf(PropTypes.string).isRequired,
    selectedTool: PropTypes.string,
    zoom: PropTypes.number,

    glContainer: PropTypes.object,
  };

  static defaultProps = {
    center: [19.061951, 47.47334],
    zoom: 17,
  };

  constructor(props) {
    super(props);

    this._onAddFeaturesToSelection = partial(this._onBoxDragEnded, 'add');
    this._onRemoveFeaturesFromSelection = partial(
      this._onBoxDragEnded,
      'remove'
    );
    this._onSetSelectedFeatures = partial(this._onBoxDragEnded, 'set');

    this._map = React.createRef();
    this._mapInnerDiv = React.createRef();
  }

  componentDidMount() {
    const { glContainer } = this.props;
    this.layoutManager = glContainer ? glContainer.layoutManager : undefined;

    mapViewManager.initialize();
    this._disableDefaultContextMenu();
  }

  componentDidUpdate() {
    const { glContainer } = this.props;
    this.layoutManager = glContainer ? glContainer.layoutManager : undefined;
  }

  /**
   * Returns the layout manager that the map view currently participates in.
   * @return {GoldenLayout} the layout manager
   */
  get layoutManager() {
    return this._layoutManager;
  }

  /**
   * Sets the layout manager that the map view currently participates in.
   *
   * @param {GoldenLayout} value  the new layout manager
   */
  set layoutManager(value) {
    if (this._layoutManager === value) {
      return;
    }

    if (this._layoutManager) {
      this._layoutManager.off('stateChanged', this.updateSize, this);
    }

    this._layoutManager = value;

    if (this._layoutManager) {
      this._layoutManager.on('stateChanged', this.updateSize, this);
    }
  }

  render() {
    const { center, rotation, selectedTool, zoom } = this.props;
    const view = (
      <View
        center={mapViewCoordinateFromLonLat(center)}
        rotation={(-rotation * Math.PI) / 180}
        zoom={zoom}
        maxZoom={24}
        constrainRotation={false}
      />
    );

    // Note that we use a <div> to wrap the map; this is because Tippy.js
    // tooltips need a ref to a DOM node, but attaching a ref to the Map will
    // give access to the underlying OpenLayers Map object instead.
    return (
      <NearestItemTooltip>
        <div style={{ height: '100%' }}>
          <AutoPanComponent />
          <Map
            ref={this._map}
            loadTilesWhileInteracting
            id='main-map-view'
            view={view}
            useDefaultControls={false}
            className={toolClasses[selectedTool]}
            style={MAP_STYLE}
            onMoveEnd={this._onMapMoved}
          >
            <MapReferenceRequestHandler />

            <MapViewToolbars />
            <MapViewLayers onFeaturesModified={this._onFeaturesModified} />
            <TerrainUnsafeAreasLayer />
            <TerrainSafetySync />
            <MissionPlanLayer />
            <MissionPlanAddInteraction />

            <MapViewControls />
            <MapViewInteractions
              selectedTool={selectedTool}
              selectedFeaturesProvider={this._getSelectedTransformableFeatures}
              onAddFeaturesToSelection={this._onAddFeaturesToSelection}
              onDrawEnded={this._onDrawEnded}
              onFeaturesTransformed={this._onFeaturesTransformed}
              onNearestFeatureChanged={this._onNearestFeatureChanged}
              onRemoveFeaturesFromSelection={
                this._onRemoveFeaturesFromSelection
              }
              onSetSelectedFeatures={this._onSetSelectedFeatures}
              onSingleFeatureSelected={this._onFeatureSelected}
            />
            {/* OpenLayers interaction that triggers a context menu */}
            <ShowContextMenu
              layers={isLayerVisibleAndSelectable}
              projection='EPSG:4326'
              threshold={40}
              onOpening={this._hideNearestFeatureTooltip}
              selectAction={this._onFeatureSelected}
            >
              {/* The context menu that appears on the map when the user right-clicks */}
              <MapContextMenu />
            </ShowContextMenu>
          </Map>
        </div>
      </NearestItemTooltip>
    );
  }

  /**
   * Returns the selected features that can be transformed with a standard
   * transformation interaction in an array. The selection includes not
   * only user-defined features but anything that can be transformed (e.g.,
   * home position objects).
   *
   * @param  {Map} map  the map
   * @return {ol.Feature[]} the selected OpenLayers features
   */
  _getSelectedTransformableFeatures = (map) => {
    return filter(
      findFeaturesById(map, this.props.selection),
      isFeatureTransformable
    );
  };

  /**
   * Event handler that is called when the user finishes a drag-box
   * interaction on the map.
   *
   * @param  {string}  mode  the selection mode; one of 'add', 'remove',
   *         or 'set'
   * @param  {ol.interaction.DragBox.Event} event  the event dispatched by
   *         the drag-box interaction
   */
  _onBoxDragEnded = (mode, event) => {
    const geometry = event.target.getGeometry();
    const extent = geometry.getExtent();
    const features = [];
    const { map } = this._map.current;

    for (const layer of getVisibleSelectableLayers(map)) {
      const source = layer.getSource();
      source.forEachFeatureIntersectingExtent(extent, (feature) => {
        const featureGeometry = feature.getGeometry();
        if (
          featureGeometry.getType() === 'Point' &&
          geometry.intersectsCoordinate(featureGeometry.getCoordinates())
        ) {
          features.push(feature);
        }
      });
    }

    this._onFeaturesSelected(mode, features);
  };

  /**
   * Event handler that is called when the user finishes drawing a new
   * feature on the map in "draw" mode.
   *
   * At this stage, we only have an OpenLayers feature that is not attached
   * to a specific layer yet. This function will dispatch the appropriate
   * action to create a new feature in the Redux store, which will in turn
   * create *another* equivalent feature on the OpenLayers map. The
   * temporary feature in the event will be discarded.
   *
   * @param  {ol.interaction.Draw.Event} event  the event dispatched by the
   *         draw interaction
   */
  _onDrawEnded = (event) => {
    try {
      const [feature] = createFeatureFromOpenLayers(event.feature);
      feature.owner = 'user';
      config.map.features.onCreate(feature);
      this.props.dispatch(addFeature(feature));
      this.props.dispatch(setUserMarker());
    } catch (error) {
      handleError(error);
    }
  };

  /**
   * Event handler that is called when the user activates a feature by
   * double-clicking on it.
   */
  _onFeatureActivated = (feature) => {
    // Okay, so this was a double-click. If we have a tooltip being shown on
    // the map, show the details dialog of the feature whose tooltip we are
    // showing; otherwise show the details dialog of the given feature.
    this.props.dispatch(showDetailsForFeatureInTooltipOrGivenFeature(feature));
  };

  /**
   * Event handler that is called when some features were modified on the
   * map after adding / moving / removing its constituent vertices.
   *
   * @param  {ol.interaction.Modify.Event}  event  the event that was
   *         triggered at the end of the interaction
   * @param  {ol.Feature[]}  event.features  the features that were modified
   */
  _onFeaturesModified = (event) => {
    this._updateFeatures(event.features, { type: 'modify', event });
  };

  /**
   * Event handler that is called when some features were moved on the
   * map by dragging.
   *
   * @param  {TransformFeaturesInteractionEvent}  event  the event that was
   *         triggered at the end of the interaction
   * @param  {ol.Feature[]}  event.features  the features that were moved
   */
  _onFeaturesTransformed = (event) => {
    if (event.hasMoved) {
      this._updateFeatures(event.features, { type: 'transform', event });
    }
  };

  /**
   * Event handler that is called when the user selects a single UAV or
   * feature on the map by clicking.
   *
   * @param  {string}  mode  the selection mode; one of 'add', 'remove',
   *         'clear', 'toggle' or 'set'
   * @param  {ol.Feature}  feature  the selected feature
   */
  _onFeatureSelected = (mode, feature) => {
    const id = feature ? feature.getId() : undefined;
    if (id === undefined && mode !== 'set' && mode !== 'clear') {
      return;
    }

    switch (mode) {
      case 'activate':
        this._onFeatureActivated(feature);
        break;

      case 'toggle':
        mode = this.props.selection.includes(id) ? 'remove' : 'add';
        break;

      case 'clear':
        mode = 'set';
        feature = undefined;
        break;

      default:
        break;
    }

    this._onFeaturesSelected(mode, feature ? [feature] : []);
  };

  /**
   * Event handler that is called when the user selects multiple UAVs or
   * features on the map by clicking or dragging.
   *
   * @param  {string}  mode  the selection mode; one of 'add', 'remove',
   *         or 'set'
   * @param  {ol.Feature[]}  features  the selected features
   */
  _onFeaturesSelected = (mode, features) => {
    const actionMapping = {
      add: addToSelection,
      remove: removeFromSelection,
      set: setSelection,
    };
    const action = actionMapping[mode] || setSelection;
    const ids = features ? features.map((feature) => feature.getId()) : [];
    if (action === setSelection || (ids && ids.length > 0)) {
      this.props.dispatch(action(ids));
    }
  };

  /**
   * Event handler that is called when the user moves the map view. Synchronizes
   * the state of the map view back to the state store.
   */
  _onMapMoved = () => {
    const { map } = this._map.current;
    const view = map ? map.getView() : undefined;

    if (view) {
      const position = lonLatFromMapViewCoordinate(view.getCenter());
      const zoom = view.getZoom();
      const angle = toDegrees(-view.getRotation());

      this.props.dispatch(
        updateMapViewSettings({
          position,
          angle,
          zoom,
        })
      );
    }
  };

  _onNearestFeatureChanged = (feature) => {
    this.props.dispatch(
      setFeatureIdForTooltip(feature ? feature.getId() : null)
    );
  };

  _hideNearestFeatureTooltip = () => {
    this.props.dispatch(setFeatureIdForTooltip(null));
  };

  /**
   * Common implementation for `_onFeaturesTransformed` and `_onFeaturesModified`.
   *
   * @param  {ol.Feature[]}  features  the features that are to be updated
   */
  _updateFeatures(features, options) {
    handleFeatureUpdatesInOpenLayers(features, this.props.dispatch, options);
  }

  /**
   * Method to disable the browsers default context menu.
   */
  _disableDefaultContextMenu = () => {
    const { map } = this._map.current;
    map.getViewport().addEventListener('contextmenu', (event) => {
      event.preventDefault();
      return false;
    });
  };

  /**
   * Method that must be called whenever the size of the container holding
   * the map view has changed.
   */
  updateSize() {
    const map = this._map.current;
    if (map) {
      map.updateSize();
    }
  }
}

/**
 * Connects the map view to the Redux store.
 */
const MapView = connect(
  // mapStateToProps
  (state) => ({
    center: getMapViewCenterPosition(state),
    rotation: getMapViewRotationAngle(state),
    zoom: state.map.view.zoom,

    selectedFeatures: getSelectedFeatureIds(state),
    selectedTool: getSelectedTool(state),
    selection: getSelection(state),
  })
)(MapViewPresentation);

export default MapView;
