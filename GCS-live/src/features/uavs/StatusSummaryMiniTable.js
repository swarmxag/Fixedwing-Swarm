import PropTypes from 'prop-types';
import React from 'react';
import { connect } from 'react-redux';
import TimeAgo from 'react-timeago';

import StatusText from '@skybrush/mui-components/lib/StatusText';

import MiniTable from '~/components/MiniTable';
import {
  FlightTimeLabel,
  PreviousFlightTimeLabel,
} from '~/features/flight-time/FlightTimeLabel';
import {
  abbreviateGPSFixType,
  getFlightModeLabel,
  getSemanticsForFlightMode,
  getSemanticsForGPSFixType,
} from '~/model/enums';
import { formatNumberSafely, shortTimeAgoFormatter } from '~/utils/formatting';

import { getUAVById } from './selectors';

// TODO: Use the internal `naText` of `MiniTable` instead
const naText = <span className='muted'>—</span>;

// Maps a bearing in degrees to the compass range [0, 360)
const normalizeBearing = (value) => ((value % 360) + 360) % 360;

const StatusSummaryMiniTable = ({
  gpsFix,
  heading,
  lastUpdated,
  localPosition,
  mode,
  position,
  distance_from_GCS,
  bearing_from_GCS,
  distance_from_home,
  bearing_from_home,
  dispatch,
  uavId,
}) => {
  const { lat, lon, amsl, ahl, agl } = position || {};
  const hasLocalPosition = localPosition && Array.isArray(localPosition);

  const flightModeLabel = mode ? (
    <StatusText status={getSemanticsForFlightMode(mode)}>
      {getFlightModeLabel(mode)}
    </StatusText>
  ) : (
    naText
  );
  const gpsFixType = gpsFix?.type;
  const shouldShowGlobalPositionInfo = !hasLocalPosition || gpsFixType;

  const rows = [['Mode', flightModeLabel], 'sep0'];

  if (shouldShowGlobalPositionInfo) {
    const gpsFixLabel = gpsFixType ? (
      <>
        <StatusText status={getSemanticsForGPSFixType(gpsFixType)}>
          {abbreviateGPSFixType(gpsFixType)}
        </StatusText>
        {gpsFix?.numSatellites && ` (${gpsFix?.numSatellites} sats)`}
      </>
    ) : (
      naText
    );

    let { horizontalAccuracy, verticalAccuracy } = gpsFix || {};

    if (typeof horizontalAccuracy === 'number' && horizontalAccuracy > 50) {
      horizontalAccuracy = '50+';
    } else {
      horizontalAccuracy = formatNumberSafely(
        horizontalAccuracy,
        2,
        '',
        naText
      );
    }

    if (typeof verticalAccuracy === 'number' && verticalAccuracy > 50) {
      verticalAccuracy = '50+';
    } else {
      verticalAccuracy = formatNumberSafely(verticalAccuracy, 2, '', naText);
    }

    const gpsAcc = (
      <>
        {horizontalAccuracy}
        {' / '}
        {verticalAccuracy}
        {' m'}
      </>
    );

    rows.push(
      ['GPS fix', gpsFixLabel],
      ['GPS acc', gpsAcc],
      'sep1',
      ['Lat', formatNumberSafely(lat, 7, '°', naText)],
      ['Lon', formatNumberSafely(lon, 7, '°', naText)],
      ['AMSL', formatNumberSafely(amsl, 2, ' m', naText)],
      ['AHL', formatNumberSafely(ahl, 2, ' m', naText)],
      ['AGL', formatNumberSafely(agl, 2, ' m', naText)],
      'sep2'
    );
  }

  if (hasLocalPosition) {
    rows.push(
      ['X', formatNumberSafely(localPosition[0], 2, ' m', naText)],
      ['Y', formatNumberSafely(localPosition[1], 2, ' m', naText)],
      ['Z', formatNumberSafely(localPosition[2], 2, ' m', naText)]
    );
  }

  if (distance_from_GCS) {
    rows.push([
      'Distance From GCS',
      formatNumberSafely(distance_from_GCS, 2, 'm', naText),
    ]);
  }

  if (bearing_from_GCS) {
    rows.push([
      'Bearing From GCS',
      formatNumberSafely(normalizeBearing(bearing_from_GCS), 2, '°', naText),
    ]);
  }

  // Zero is a legitimate value for home (UAV is at home), so check for a
  // number instead of truthiness; undefined means home is not known yet
  if (typeof distance_from_home === 'number') {
    rows.push([
      'Distance From Home',
      formatNumberSafely(distance_from_home, 2, ' m', naText),
    ]);
  }

  if (typeof bearing_from_home === 'number') {
    rows.push([
      'Bearing From Home',
      formatNumberSafely(normalizeBearing(bearing_from_home), 2, '°', naText),
    ]);
  }

  rows.push(
    ['Heading', formatNumberSafely(heading, 1, '°', naText)],
    'sep3',
    [
      'Time in air',
      <FlightTimeLabel key='timeInAir' showStatus uavId={uavId} />,
    ],
    ['Last flight', <PreviousFlightTimeLabel key='lastFlight' uavId={uavId} />],
    'sep4',
    [
      'Last seen',
      lastUpdated ? (
        <TimeAgo formatter={shortTimeAgoFormatter} date={lastUpdated} />
      ) : (
        naText
      ),
    ]
  );

  return <MiniTable items={rows} />;
};

StatusSummaryMiniTable.propTypes = {
  gpsFix: PropTypes.shape({
    type: PropTypes.number,
    numSatellites: PropTypes.number,
    horizontalAccuracy: PropTypes.number,
    verticalAccuracy: PropTypes.number,
  }),
  distance_from_GCS: PropTypes.number,
  bearing_from_GCS: PropTypes.number,
  distance_from_home: PropTypes.number,
  bearing_from_home: PropTypes.number,
  heading: PropTypes.number,
  lastUpdated: PropTypes.number,
  localPosition: PropTypes.arrayOf(PropTypes.number),
  mode: PropTypes.string,
  position: PropTypes.shape({
    lat: PropTypes.number,
    lon: PropTypes.number,
    amsl: PropTypes.number,
    ahl: PropTypes.number,
    agl: PropTypes.number,
  }),
  uavId: PropTypes.string,
};

export default connect(
  // mapStateToProps
  (state, ownProps) => getUAVById(state, ownProps.uavId),

  // mapDispatchToProps
  (dispatch) => ({ dispatch })
)(StatusSummaryMiniTable);
