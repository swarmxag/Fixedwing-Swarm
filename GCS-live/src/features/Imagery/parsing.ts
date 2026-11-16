/**
 * @file Validates the Jetson image messages of Xag-Server and converts them to
 * the form kept in the Redux store. Free of any import of the message hub or
 * React. Filenames are treated as opaque: nothing is ever parsed out of them.
 */

export type SavedImage = {
  /** Unique key of the image: `uavId/filename` */
  key: string;
  uavId: string;
  filename: string;
  size: number;
  modified: number;
  /** Path of the image on Xag-Server, already URL-encoded by the server */
  url: string;
};

export type DownloadError = {
  code?: string;
  message?: string;
  filename?: string;
};

export type DownloadProgress = {
  uavId: string;
  status: string;
  filename?: string;
  imageStatus?: string;
  completed: number;
  total: number;
  downloaded: number;
  skipped: number;
  failed: number;
  error?: DownloadError;
  updatedAt: number;
};

export type RejectedDownload = {
  uavId: string;
  code?: string;
  message?: string;
};

export type DownloadRequestResult = {
  started: string[];
  alreadyRunning: string[];
  rejected: RejectedDownload[];
};

const STATUS_LABELS = new Map([
  ['listing', 'Reading image list'],
  ['downloading', 'Downloading'],
  ['completed', 'Completed'],
  ['completed_with_errors', 'Completed with errors'],
  ['failed', 'Failed'],
]);

const ACTIVE_STATUSES = new Set(['listing', 'downloading']);

export const imageKey = (uavId: string, filename: string): string =>
  `${uavId}/${filename}`;

export const isActiveDownload = (status: string): boolean =>
  ACTIVE_STATUSES.has(status);

export const describeDownloadStatus = (status: string): string =>
  STATUS_LABELS.get(status) ?? status;

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value);

const count = (value: unknown): number =>
  typeof value === 'number' && Number.isFinite(value) ? value : 0;

const stringOrUndefined = (value: unknown): string | undefined =>
  typeof value === 'string' ? value : undefined;

const stringList = (value: unknown): string[] =>
  Array.isArray(value)
    ? value.filter((item): item is string => typeof item === 'string')
    : [];

/**
 * Returns the reason of a negative acknowledgement, or undefined if the body is
 * not one. The message hub resolves its promise for these as well.
 */
export function getRejectionReason(body: unknown): string | undefined {
  if (isRecord(body) && body['type'] === 'ACK-NAK') {
    return (
      stringOrUndefined(body['reason']) ?? 'The server rejected the request'
    );
  }

  return undefined;
}

function parseSavedImage(
  uavId: string,
  value: unknown
): SavedImage | undefined {
  if (!isRecord(value)) {
    return undefined;
  }

  const { filename, url } = value;
  if (
    typeof filename !== 'string' ||
    typeof url !== 'string' ||
    // Must stay a path on the server the GCS is connected to
    !url.startsWith('/') ||
    url.startsWith('//')
  ) {
    return undefined;
  }

  return {
    key: imageKey(uavId, filename),
    uavId,
    filename,
    size: count(value['size']),
    modified: count(value['modified']),
    url,
  };
}

/**
 * Flattens the body of `X-JETSON-SAVED-LIST-RESP`, or returns undefined if it
 * does not look like one. Malformed entries are left out.
 */
export function parseSavedImageList(body: unknown): SavedImage[] | undefined {
  if (!isRecord(body) || !isRecord(body['images'])) {
    return undefined;
  }

  const result: SavedImage[] = [];
  for (const [uavId, images] of Object.entries(body['images'])) {
    if (Array.isArray(images)) {
      for (const image of images) {
        const parsed = parseSavedImage(uavId, image);
        if (parsed) {
          result.push(parsed);
        }
      }
    }
  }

  return result;
}

function parseDownloadError(value: unknown): DownloadError | undefined {
  return isRecord(value)
    ? {
        code: stringOrUndefined(value['code']),
        message: stringOrUndefined(value['message']),
        filename: stringOrUndefined(value['filename']),
      }
    : undefined;
}

/**
 * Validates one progress entry: the body of `X-JETSON-DOWNLOAD-PROGRESS` or an
 * item of a status response.
 */
export function parseDownloadProgress(
  value: unknown
): DownloadProgress | undefined {
  if (
    !isRecord(value) ||
    typeof value['uavId'] !== 'string' ||
    typeof value['status'] !== 'string'
  ) {
    return undefined;
  }

  return {
    uavId: value['uavId'],
    status: value['status'],
    filename: stringOrUndefined(value['filename']),
    imageStatus: stringOrUndefined(value['imageStatus']),
    completed: count(value['completed']),
    total: count(value['total']),
    downloaded: count(value['downloaded']),
    skipped: count(value['skipped']),
    failed: count(value['failed']),
    error: parseDownloadError(value['error']),
    updatedAt: count(value['updatedAt']),
  };
}

/** Parses the body of `X-JETSON-DOWNLOAD-STATUS-RESP`. */
export function parseDownloadStatus(
  body: unknown
): Record<string, DownloadProgress> | undefined {
  if (!isRecord(body) || !isRecord(body['downloads'])) {
    return undefined;
  }

  const result: Record<string, DownloadProgress> = {};
  for (const item of Object.values(body['downloads'])) {
    const progress = parseDownloadProgress(item);
    if (progress) {
      result[progress.uavId] = progress;
    }
  }

  return result;
}

/** Parses the body of `X-JETSON-DOWNLOAD-RESP`. */
export function parseDownloadResponse(
  body: unknown
): DownloadRequestResult | undefined {
  if (!isRecord(body) || !Array.isArray(body['started'])) {
    return undefined;
  }

  const rejected = isRecord(body['rejected']) ? body['rejected'] : {};
  return {
    started: stringList(body['started']),
    alreadyRunning: stringList(body['alreadyRunning']),
    rejected: Object.entries(rejected).map(([uavId, details]) => ({
      uavId,
      code: isRecord(details) ? stringOrUndefined(details['code']) : undefined,
      message: isRecord(details)
        ? stringOrUndefined(details['message'])
        : undefined,
    })),
  };
}
