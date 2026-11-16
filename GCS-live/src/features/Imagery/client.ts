/**
 * @file Exchanges the Jetson image messages with Xag-Server. The browser only
 * ever talks to Xag-Server; the server is the one that reaches the Jetsons.
 *
 * The message hub is passed in because `message-hub.js` itself creates the
 * single instance of this client, to register its notification handler.
 */

import { type Dispatch } from '@reduxjs/toolkit';

import {
  getRejectionReason,
  isActiveDownload,
  parseDownloadProgress,
  parseDownloadResponse,
  parseDownloadStatus,
  parseSavedImageList,
} from './parsing';
import {
  downloadRequestFailed,
  downloadRequestStarted,
  downloadRequestSucceeded,
  savedImagesFailed,
  savedImagesRequested,
  setDownloadStatus,
  setSavedImages,
  updateDownloadProgress,
} from './slice';

type Hub = {
  sendMessage(
    body: Record<string, unknown>,
    options?: { timeout?: number }
  ): Promise<{ body?: unknown }>;
};

export type ImageryClient = ReturnType<typeof createImageryClient>;

const errorMessage = (error: unknown): string =>
  error instanceof Error && error.message ? error.message : String(error);

export function createImageryClient(hub: Hub, dispatch: Dispatch) {
  let latestListRequest = 0;

  /** Sends a request and returns the reply; throws if the server refuses it. */
  async function send(
    type: string,
    fields: Record<string, unknown>,
    timeout: number
  ): Promise<unknown> {
    const response = await hub.sendMessage({ type, ...fields }, { timeout });
    const reason = getRejectionReason(response?.body);
    if (reason !== undefined) {
      throw new Error(reason);
    }

    return response?.body;
  }

  /** Reloads the gallery from the images saved on the Ground PC. */
  async function refreshSavedImages(): Promise<void> {
    // Several refreshes may overlap, for instance when more UAVs finish at the
    // same time. Only the newest one reflects what is on the disk by now.
    latestListRequest += 1;
    const requestId = latestListRequest;

    dispatch(savedImagesRequested());
    try {
      const body = await send('X-JETSON-SAVED-LIST-REQ', {}, 15);
      const images = parseSavedImageList(body);
      if (!images) {
        throw new Error('Unexpected response from the server');
      }

      if (requestId === latestListRequest) {
        dispatch(setSavedImages(images));
      }
    } catch (error) {
      if (requestId === latestListRequest) {
        dispatch(savedImagesFailed(errorMessage(error)));
      }
    }
  }

  /** Retrieves the state of the downloads, which the GCS may have missed. */
  async function requestDownloadStatus(): Promise<void> {
    try {
      const body = await send('X-JETSON-DOWNLOAD-STATUS-REQ', {}, 10);
      const downloads = parseDownloadStatus(body);
      if (downloads) {
        dispatch(setDownloadStatus(downloads));
      } else {
        console.warn('Ignoring malformed download status', body);
      }
    } catch (error) {
      console.warn('Could not fetch the status of image downloads:', error);
    }
  }

  /** Asks the server to download the images of the given UAVs. */
  async function requestDownload(uavIds: string[]): Promise<void> {
    if (uavIds.length === 0) {
      return;
    }

    dispatch(downloadRequestStarted());
    try {
      const body = await send('X-JETSON-DOWNLOAD-REQ', { ids: uavIds }, 10);
      const result = parseDownloadResponse(body);
      if (!result) {
        throw new Error('Unexpected response from the server');
      }

      dispatch(downloadRequestSucceeded(result));
    } catch (error) {
      dispatch(downloadRequestFailed(errorMessage(error)));
    }
  }

  /** Called after connecting or reconnecting to the server. */
  async function synchronize(): Promise<void> {
    await Promise.all([requestDownloadStatus(), refreshSavedImages()]);
  }

  /** Handles the body of an `X-JETSON-DOWNLOAD-PROGRESS` notification. */
  function handleDownloadProgress(body: unknown): void {
    const progress = parseDownloadProgress(body);
    if (!progress) {
      console.warn('Ignoring malformed download progress', body);
      return;
    }

    dispatch(updateDownloadProgress(progress));

    if (!isActiveDownload(progress.status)) {
      void refreshSavedImages();
    }
  }

  return {
    handleDownloadProgress,
    refreshSavedImages,
    requestDownload,
    requestDownloadStatus,
    synchronize,
  };
}
