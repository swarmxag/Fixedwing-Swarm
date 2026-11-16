/**
 * @file Slice of the state object that holds the detection images saved on the
 * Ground PC and the state of their download from the Jetsons of the UAVs.
 *
 * Nothing here is persisted (see `store/index.js`): the server is asked for all
 * of it again after every connection.
 */

import { createSlice, type PayloadAction } from '@reduxjs/toolkit';

import {
  type DownloadProgress,
  type DownloadRequestResult,
  type SavedImage,
} from './parsing';

type TypeImagery = {
  images: SavedImage[];
  /** Keys (`uavId/filename`) of the selected images */
  selectedImages: string[];
  gallery: {
    loading: boolean;
    error?: string;
  };
  /** Latest known progress of each UAV, by UAV ID */
  downloads: Record<string, DownloadProgress>;
  downloadRequest: {
    pending: boolean;
    result?: DownloadRequestResult;
    error?: string;
  };
};

const initialState: TypeImagery = {
  images: [],
  selectedImages: [],
  gallery: {
    loading: false,
    error: undefined,
  },
  downloads: {},
  downloadRequest: {
    pending: false,
    result: undefined,
    error: undefined,
  },
};

/**
 * Whether an update should replace the progress we have. Notifications can
 * arrive out of order, and an old one must not bring back a running state after
 * the end of the batch. The first update of a batch is always accepted.
 */
const isNewerProgress = (
  incoming: DownloadProgress,
  current: DownloadProgress | undefined
): boolean =>
  !current ||
  incoming.status === 'listing' ||
  incoming.updatedAt >= current.updatedAt;

const { actions, reducer } = createSlice({
  name: 'imagery',
  initialState,
  reducers: {
    savedImagesRequested(state) {
      state.gallery.loading = true;
    },
    savedImagesFailed(state, action: PayloadAction<string>) {
      state.gallery.loading = false;
      state.gallery.error = action.payload;
    },
    setSavedImages(state, action: PayloadAction<SavedImage[]>) {
      state.images = action.payload;
      state.gallery.loading = false;
      state.gallery.error = undefined;

      const keys = new Set(action.payload.map((image) => image.key));
      state.selectedImages = state.selectedImages.filter((key) =>
        keys.has(key)
      );
    },
    toggleImageSelection(state, action: PayloadAction<string>) {
      const key = action.payload;
      const index = state.selectedImages.indexOf(key);

      if (index === -1) {
        state.selectedImages.push(key);
      } else {
        state.selectedImages.splice(index, 1);
      }
    },
    selectAllImages(state) {
      state.selectedImages = state.images.map((image) => image.key);
    },
    clearImageSelection(state) {
      state.selectedImages = [];
    },
    setSelectedImages(state, action: PayloadAction<string[]>) {
      state.selectedImages = action.payload;
    },
    updateDownloadProgress(state, action: PayloadAction<DownloadProgress>) {
      const progress = action.payload;
      if (isNewerProgress(progress, state.downloads[progress.uavId])) {
        state.downloads[progress.uavId] = progress;
      }
    },
    /**
     * Applies a complete status response from the server. A UAV that is not in
     * the response has no download any more (the server may have restarted).
     */
    setDownloadStatus(
      state,
      action: PayloadAction<Record<string, DownloadProgress>>
    ) {
      const downloads: Record<string, DownloadProgress> = {};
      for (const [uavId, progress] of Object.entries(action.payload)) {
        const current = state.downloads[uavId];
        downloads[uavId] =
          current && current.updatedAt > progress.updatedAt
            ? current
            : progress;
      }

      state.downloads = downloads;
    },
    downloadRequestStarted(state) {
      state.downloadRequest = {
        pending: true,
        result: undefined,
        error: undefined,
      };
    },
    downloadRequestSucceeded(
      state,
      action: PayloadAction<DownloadRequestResult>
    ) {
      state.downloadRequest = {
        pending: false,
        result: action.payload,
        error: undefined,
      };
    },
    downloadRequestFailed(state, action: PayloadAction<string>) {
      state.downloadRequest = {
        pending: false,
        result: undefined,
        error: action.payload,
      };
    },
  },
});

export const {
  clearImageSelection,
  downloadRequestFailed,
  downloadRequestStarted,
  downloadRequestSucceeded,
  savedImagesFailed,
  savedImagesRequested,
  selectAllImages,
  setDownloadStatus,
  setSavedImages,
  setSelectedImages,
  toggleImageSelection,
  updateDownloadProgress,
} = actions;

export default reducer;
