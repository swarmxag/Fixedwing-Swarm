/**
 * @file The contents of the camera panel, driven only by its props. See
 * `CameraPanel.jsx` for the connection to the store and the server.
 */

import prettyBytes from 'pretty-bytes';
import PropTypes from 'prop-types';
import React from 'react';
import {
  Box,
  Button,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Typography,
} from '@material-ui/core';

import { describeDownloadStatus } from '~/features/Imagery/parsing';

const DOWNLOAD_COLUMNS = [
  'UAV',
  'Status',
  'Current file',
  'Images',
  'Downloaded',
  'Skipped',
  'Failed',
  'Error',
];

const downloadRequestType = PropTypes.shape({
  pending: PropTypes.bool.isRequired,
  error: PropTypes.string,
  result: PropTypes.shape({
    started: PropTypes.arrayOf(PropTypes.string).isRequired,
    alreadyRunning: PropTypes.arrayOf(PropTypes.string).isRequired,
    rejected: PropTypes.arrayOf(
      PropTypes.shape({
        uavId: PropTypes.string.isRequired,
        message: PropTypes.string,
      })
    ).isRequired,
  }),
});

const downloadType = PropTypes.shape({
  uavId: PropTypes.string.isRequired,
  status: PropTypes.string.isRequired,
  filename: PropTypes.string,
  completed: PropTypes.number.isRequired,
  total: PropTypes.number.isRequired,
  downloaded: PropTypes.number.isRequired,
  skipped: PropTypes.number.isRequired,
  failed: PropTypes.number.isRequired,
  error: PropTypes.shape({ message: PropTypes.string }),
});

const imageType = PropTypes.shape({
  key: PropTypes.string.isRequired,
  uavId: PropTypes.string.isRequired,
  filename: PropTypes.string.isRequired,
  size: PropTypes.number.isRequired,
  url: PropTypes.string.isRequired,
});

const getDownloadHint = (connected, selectedUavIds) => {
  if (!connected) {
    return 'Not connected to the server';
  }

  return selectedUavIds.length === 0
    ? 'Select one or more UAVs to download their images'
    : `Selected UAVs: ${selectedUavIds.join(', ')}`;
};

const getEmptyGalleryMessage = (connected, loading) => {
  if (loading) {
    return 'Loading saved images...';
  }

  return connected
    ? 'No saved images yet. Select UAVs and click "Download Images".'
    : 'Connect to the server to see the saved images.';
};

const DownloadRequestSummary = ({ request }) => {
  if (request.pending) {
    return <Typography variant='body2'>Requesting download...</Typography>;
  }

  if (request.error) {
    return (
      <Typography variant='body2' color='error'>
        Download request failed: {request.error}
      </Typography>
    );
  }

  if (!request.result) {
    return null;
  }

  const { started, alreadyRunning, rejected } = request.result;
  return (
    <Box>
      {started.length > 0 && (
        <Typography variant='body2'>Started: {started.join(', ')}</Typography>
      )}
      {alreadyRunning.length > 0 && (
        <Typography variant='body2'>
          Already downloading: {alreadyRunning.join(', ')}
        </Typography>
      )}
      {rejected.map(({ uavId, message }) => (
        <Typography key={uavId} variant='body2' color='error'>
          Rejected: {uavId}
          {message ? ` - ${message}` : ''}
        </Typography>
      ))}
    </Box>
  );
};

DownloadRequestSummary.propTypes = { request: downloadRequestType.isRequired };

const DownloadProgressTable = ({ downloads }) => (
  <Box style={{ overflowX: 'auto' }}>
    <Table size='small'>
      <TableHead>
        <TableRow>
          {DOWNLOAD_COLUMNS.map((column) => (
            <TableCell key={column}>{column}</TableCell>
          ))}
        </TableRow>
      </TableHead>
      <TableBody>
        {downloads.map((download) => (
          <TableRow key={download.uavId}>
            <TableCell>{download.uavId}</TableCell>
            <TableCell>{describeDownloadStatus(download.status)}</TableCell>
            <TableCell className='download-file' title={download.filename}>
              {download.filename ?? '-'}
            </TableCell>
            <TableCell>
              {download.completed} / {download.total}
            </TableCell>
            <TableCell>{download.downloaded}</TableCell>
            <TableCell>{download.skipped}</TableCell>
            <TableCell>{download.failed}</TableCell>
            <TableCell>
              {download.error?.message && (
                <Typography variant='body2' color='error'>
                  {download.error.message}
                </Typography>
              )}
            </TableCell>
          </TableRow>
        ))}
      </TableBody>
    </Table>
  </Box>
);

DownloadProgressTable.propTypes = {
  downloads: PropTypes.arrayOf(downloadType).isRequired,
};

const SavedImageCard = ({ image, baseUrl, selected, onToggle }) => (
  <div
    className={`img-card ${selected ? 'selected' : ''}`}
    onClick={() => onToggle(image.key)}
  >
    <img
      className='img-style'
      loading='lazy'
      src={baseUrl ? `${baseUrl}${image.url}` : undefined}
      alt={image.filename}
    />
    <div className='img-info img-details'>
      <Typography noWrap variant='body2' title={image.filename}>
        {image.filename}
      </Typography>
      <Typography noWrap variant='caption'>
        UAV {image.uavId} - {prettyBytes(image.size)}
      </Typography>
    </div>
  </div>
);

SavedImageCard.propTypes = {
  image: imageType.isRequired,
  baseUrl: PropTypes.string,
  selected: PropTypes.bool.isRequired,
  onToggle: PropTypes.func.isRequired,
};

const CameraPanelView = ({
  connected,
  selectedUavIds,
  downloadRequest,
  downloads,
  images,
  selectedImages,
  imageBaseUrl,
  gallery,
  onDownload,
  onRefresh,
  onToggleImage,
  onToggleSelectAll,
  onUseSelectedImages,
}) => {
  const allSelected =
    images.length > 0 && selectedImages.length === images.length;

  return (
    <Box
      style={{
        margin: 10,
        gap: 20,
        display: 'flex',
        flexDirection: 'column',
        height: '100%',
        overflow: 'auto',
      }}
    >
      <Box
        display='flex'
        justifyContent='space-between'
        alignItems='center'
        mb={2}
        p={1}
        borderRadius={4}
      >
        <div>
          <Button
            variant='contained'
            color='primary'
            disabled={
              !connected ||
              selectedUavIds.length === 0 ||
              downloadRequest.pending
            }
            style={{ marginRight: 8 }}
            onClick={onDownload}
          >
            Download Images
          </Button>
          <Button
            variant='outlined'
            disabled={!connected || gallery.loading}
            style={{ marginRight: 8 }}
            onClick={onRefresh}
          >
            Refresh
          </Button>
          {images.length > 0 && (
            <Button variant='outlined' onClick={onToggleSelectAll}>
              {allSelected ? 'Deselect All' : 'Select All'}
            </Button>
          )}
        </div>

        {selectedImages.length > 0 && (
          <div>
            <Typography
              variant='body2'
              style={{ marginRight: 8, display: 'inline-block' }}
            >
              {selectedImages.length} selected
            </Typography>
            <Button
              variant='contained'
              color='secondary'
              onClick={onUseSelectedImages}
            >
              Use Selected Images
            </Button>
          </div>
        )}
      </Box>

      <Typography variant='caption' color='textSecondary'>
        {getDownloadHint(connected, selectedUavIds)}
      </Typography>

      <DownloadRequestSummary request={downloadRequest} />

      {downloads.length > 0 && (
        <>
          {!connected && (
            <Typography variant='body2' color='textSecondary'>
              Disconnected: the progress below may be out of date.
            </Typography>
          )}
          <DownloadProgressTable downloads={downloads} />
        </>
      )}

      {selectedImages.length === 1 && (
        <div className='img-info'>
          <Typography noWrap variant='body2'>
            Image
          </Typography>
        </div>
      )}

      {gallery.error && (
        <Typography variant='body2' color='error'>
          Could not load the saved images: {gallery.error}
        </Typography>
      )}

      <Box className='container'>
        {images.map((image) => (
          <SavedImageCard
            key={image.key}
            image={image}
            baseUrl={imageBaseUrl}
            selected={selectedImages.includes(image.key)}
            onToggle={onToggleImage}
          />
        ))}
      </Box>

      {images.length === 0 && !gallery.error && (
        <Box textAlign='center' p={3}>
          <Typography variant='body1' color='textSecondary'>
            {getEmptyGalleryMessage(connected, gallery.loading)}
          </Typography>
        </Box>
      )}
    </Box>
  );
};

CameraPanelView.propTypes = {
  connected: PropTypes.bool.isRequired,
  selectedUavIds: PropTypes.arrayOf(PropTypes.string).isRequired,
  downloadRequest: downloadRequestType.isRequired,
  downloads: PropTypes.arrayOf(downloadType).isRequired,
  images: PropTypes.arrayOf(imageType).isRequired,
  selectedImages: PropTypes.arrayOf(PropTypes.string).isRequired,
  imageBaseUrl: PropTypes.string,
  gallery: PropTypes.shape({
    loading: PropTypes.bool.isRequired,
    error: PropTypes.string,
  }).isRequired,
  onDownload: PropTypes.func.isRequired,
  onRefresh: PropTypes.func.isRequired,
  onToggleImage: PropTypes.func.isRequired,
  onToggleSelectAll: PropTypes.func.isRequired,
  onUseSelectedImages: PropTypes.func.isRequired,
};

export default CameraPanelView;
