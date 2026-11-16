/**
 * @file Selector Function for Imagery Components
 */
import { createSelector } from '@reduxjs/toolkit';

import {
  getMapCacheUrl,
  getServerProtocolWithDefaultWS,
  getServerUrl,
} from '~/features/servers/selectors';
import { Protocol } from '~/features/servers/types';

export const getSavedImages = (state) => state.imagery.images;

export const getSelectedImages = (state) => state.imagery.selectedImages;

export const getGalleryState = (state) => state.imagery.gallery;

export const getDownloadRequestState = (state) => state.imagery.downloadRequest;

/**
 * The latest progress of each UAV, ordered by UAV ID.
 */
export const getDownloadProgressList = createSelector(
  (state) => state.imagery.downloads,
  (downloads) =>
    Object.values(downloads).sort((a, b) =>
      a.uavId.localeCompare(b.uavId, undefined, { numeric: true })
    )
);

/**
 * Base URL of the HTTP server of Xag-Server, which serves the saved images.
 *
 * A WebSocket connection already uses the HTTP port. A TCP connection (the
 * desktop app) has a separate port, so it needs the same HTTP address as the
 * map tile cache.
 */
export const getSavedImageBaseUrl = (state) =>
  getServerProtocolWithDefaultWS(state) === Protocol.TCP
    ? getMapCacheUrl(state)
    : getServerUrl(state);
