"""Extension that downloads detection images from the Jetsons of the UAVs to the
Ground PC and serves the saved images to the GCS.

The transfer itself lives in `flockwave.server.jetson_images`. This extension
starts it in the background, tells the GCS how it is going and exposes what has
been saved.

Messages::

    X-JETSON-DOWNLOAD-REQ         {ids: [...]}   -> X-JETSON-DOWNLOAD-RESP
    X-JETSON-DOWNLOAD-STATUS-REQ  {}             -> X-JETSON-DOWNLOAD-STATUS-RESP
    X-JETSON-SAVED-LIST-REQ       {}             -> X-JETSON-SAVED-LIST-RESP
    X-JETSON-DOWNLOAD-PROGRESS    broadcast while a download is running

HTTP::

    GET <route>/<uavId>/<filename>   the saved JPEG file

Which Jetson belongs to which UAV comes only from the ``jetsons`` configuration
key, which is empty by default.
"""

from __future__ import annotations

import os
import time

from contextlib import ExitStack
from dataclasses import dataclass, field
from logging import Logger
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional
from urllib.parse import quote

import trio

from quart import abort, send_file

from flockwave.server.jetson_images import (
    DEFAULT_IMAGE_ROOT,
    STATUS_FAILED as IMAGE_FAILED,
    STATUS_SKIPPED as IMAGE_SKIPPED,
    BatchResult,
    ImageResult,
    JetsonImageError,
    download_uav_images,
    resolve_jetson_url,
    validate_filename,
    validate_uav_id,
)
from flockwave.server.utils import overridden
from flockwave.server.utils.quart import make_blueprint

DOWNLOAD_REQUEST_TYPE = "X-JETSON-DOWNLOAD-REQ"
DOWNLOAD_RESPONSE_TYPE = "X-JETSON-DOWNLOAD-RESP"
PROGRESS_TYPE = "X-JETSON-DOWNLOAD-PROGRESS"
STATUS_REQUEST_TYPE = "X-JETSON-DOWNLOAD-STATUS-REQ"
STATUS_RESPONSE_TYPE = "X-JETSON-DOWNLOAD-STATUS-RESP"
SAVED_LIST_REQUEST_TYPE = "X-JETSON-SAVED-LIST-REQ"
SAVED_LIST_RESPONSE_TYPE = "X-JETSON-SAVED-LIST-RESP"

DEFAULT_ROUTE = "/jetson_images"
DEFAULT_MAX_CONSECUTIVE_OFFLINE_ERRORS = 3

#: A saved image never changes, and the ETag makes revalidation after this cheap.
IMAGE_CACHE_SECONDS = 24 * 60 * 60

BATCH_LISTING = "listing"
BATCH_DOWNLOADING = "downloading"
BATCH_COMPLETED = "completed"
BATCH_COMPLETED_WITH_ERRORS = "completed_with_errors"
BATCH_FAILED = "failed"

_ACTIVE_BATCH_STATUSES = (BATCH_LISTING, BATCH_DOWNLOADING)

#: Image errors which mean that the Jetson cannot be reached any more, as opposed
#: to a problem with one particular image.
_OFFLINE_ERROR_CODES = frozenset({"jetson_offline", "timeout", "connection_error"})

blueprint = make_blueprint("jetson_images", __name__)

log: Optional[Logger] = None
_manager: Optional["DownloadManager"] = None
_image_root: Optional[Path] = None
_route: str = DEFAULT_ROUTE


def _now_ms() -> int:
    return int(time.time() * 1000)


def _error_details(
    code: Optional[str], message: Optional[str], filename: Optional[str] = None
) -> Dict[str, Optional[str]]:
    return {"code": code, "message": message, "filename": filename}


@dataclass
class DownloadProgress:
    """The latest state of the batch of one UAV. Stays available after the batch
    has ended, so a GCS that reconnects can still retrieve it."""

    uav_id: str
    status: str = BATCH_LISTING
    filename: Optional[str] = None
    image_status: Optional[str] = None
    total: int = 0
    completed: int = 0
    downloaded: int = 0
    skipped: int = 0
    failed: int = 0
    #: The most recent error of the batch, kept until the batch ends
    error: Optional[Dict[str, Optional[str]]] = None
    updated_at: int = field(default_factory=_now_ms)

    @property
    def active(self) -> bool:
        return self.status in _ACTIVE_BATCH_STATUSES

    def record(self, batch: BatchResult, result: Optional[ImageResult]) -> None:
        """Updates the state from a progress report of the downloader."""
        self.status = BATCH_DOWNLOADING
        self._count(batch)
        if result is not None:
            self.filename = result.filename
            self.image_status = result.status
            if result.status == IMAGE_FAILED:
                self.error = _error_details(
                    result.error_code, result.error_message, result.filename
                )

    def finish(
        self, status: str, error: Optional[Dict[str, Optional[str]]] = None
    ) -> None:
        """Marks the batch as ended; ``error`` replaces the most recent error."""
        self.status = status
        self.filename = None
        self.image_status = None
        if error is not None:
            self.error = error
        self.updated_at = _now_ms()

    def _count(self, batch: BatchResult) -> None:
        self.total = batch.total
        self.completed = len(batch.results)
        self.downloaded = len(batch.downloaded)
        self.skipped = len(batch.skipped)
        self.failed = len(batch.failed)
        self.updated_at = _now_ms()

    def to_json(self) -> Dict[str, Any]:
        return {
            "uavId": self.uav_id,
            "status": self.status,
            "filename": self.filename,
            "imageStatus": self.image_status,
            "completed": self.completed,
            "total": self.total,
            "downloaded": self.downloaded,
            "skipped": self.skipped,
            "failed": self.failed,
            "error": self.error,
            "updatedAt": self.updated_at,
        }


class DownloadManager:
    """Runs the download batches in the background and keeps their progress."""

    def __init__(
        self,
        hub: Any,
        nursery: trio.Nursery,
        jetsons: Mapping[str, str],
        image_root: Path,
        max_consecutive_offline_errors: int,
        logger: Logger,
    ):
        self._hub = hub
        self._nursery = nursery
        self._jetsons = jetsons
        self._image_root = image_root
        self._max_consecutive_offline_errors = max_consecutive_offline_errors
        self._log = logger
        #: Holds only configured UAVs, so it cannot grow without limit
        self._progress: Dict[str, DownloadProgress] = {}

    def request(self, uav_ids: List[str]) -> Dict[str, Any]:
        """Starts a background batch for each given UAV without a running one.

        There is no checkpoint in this method, so requests cannot interleave and
        a UAV cannot end up with two batches.

        Returns:
            the acknowledgement to send to the client
        """
        started: List[str] = []
        already_running: List[str] = []
        rejected: Dict[str, Dict[str, str]] = {}

        for uav_id in dict.fromkeys(uav_ids):
            try:
                resolve_jetson_url(uav_id, self._jetsons)
            except JetsonImageError as ex:
                rejected[uav_id] = {"code": ex.code, "message": ex.message}
                continue

            current = self._progress.get(uav_id)
            if current is not None and current.active:
                already_running.append(uav_id)
                continue

            progress = self._progress[uav_id] = DownloadProgress(uav_id)
            self._nursery.start_soon(self._run_batch, progress)
            started.append(uav_id)

        return {
            "started": started,
            "alreadyRunning": already_running,
            "rejected": rejected,
        }

    def snapshot(self) -> Dict[str, Dict[str, Any]]:
        """Returns the latest progress of every UAV that had a batch."""
        return {uav_id: p.to_json() for uav_id, p in self._progress.items()}

    async def _publish(self, progress: DownloadProgress) -> None:
        """Broadcasts the progress of a batch. A failure here is only logged: not
        being able to report a download must not stop the download."""
        try:
            await self._hub.broadcast_message(
                self._hub.create_notification(
                    {"type": PROGRESS_TYPE, **progress.to_json()}
                )
            )
        except Exception:
            self._log.exception(
                "Could not report the progress of UAV %s", progress.uav_id
            )

    async def _run_batch(self, progress: DownloadProgress) -> None:
        uav_id = progress.uav_id
        limit = self._max_consecutive_offline_errors
        offline_streak = 0
        last_offline_message: Optional[str] = None
        gave_up = False
        cancel_scope = trio.CancelScope()

        async def on_progress(
            batch: BatchResult, result: Optional[ImageResult]
        ) -> None:
            nonlocal offline_streak, last_offline_message, gave_up

            # A skipped image was never requested from the Jetson, so it says
            # nothing about whether the Jetson can still be reached.
            if result is not None and result.status != IMAGE_SKIPPED:
                if result.error_code in _OFFLINE_ERROR_CODES:
                    offline_streak += 1
                    last_offline_message = result.error_message
                else:
                    offline_streak = 0

            try:
                progress.record(batch, result)
            except Exception:
                self._log.exception("Could not record the progress of UAV %s", uav_id)
            await self._publish(progress)

            if offline_streak >= limit:
                # The downloader would otherwise try each remaining image and
                # wait for a timeout every time.
                gave_up = True
                cancel_scope.cancel()
                # Takes effect here, before the next image can be started
                await trio.lowlevel.checkpoint()

        await self._publish(progress)

        try:
            with cancel_scope:
                batch = await download_uav_images(
                    uav_id,
                    self._jetsons,
                    image_root=self._image_root,
                    on_progress=on_progress,
                )
        except JetsonImageError as ex:
            self._log.warning("UAV %s: %s", uav_id, ex.message)
            progress.finish(BATCH_FAILED, _error_details(ex.code, ex.message))
        except Exception as ex:
            self._log.exception("Image download of UAV %s failed", uav_id)
            progress.finish(
                BATCH_FAILED, _error_details("internal_error", f"{type(ex).__name__}: {ex}")
            )
        else:
            if gave_up:
                self._log.warning(
                    "UAV %s: gave up after %d consecutive connection errors",
                    uav_id,
                    limit,
                )
                progress.finish(
                    BATCH_FAILED,
                    _error_details(
                        "jetson_offline",
                        f"Stopped after {limit} consecutive connection errors: "
                        f"{last_offline_message}",
                    ),
                )
            elif batch.failed:
                progress.finish(BATCH_COMPLETED_WITH_ERRORS)
            else:
                progress.finish(BATCH_COMPLETED)

        await self._publish(progress)


def _is_valid(validator: Any, value: str) -> bool:
    try:
        validator(value)
    except JetsonImageError:
        return False
    return True


def _list_images_of_uav(directory: str, uav_id: str, route: str) -> List[Dict[str, Any]]:
    images = []
    with os.scandir(directory) as entries:
        for entry in entries:
            # Skips the temporary .part files as they are not valid image names
            if not _is_valid(validate_filename, entry.name):
                continue
            if not entry.is_file(follow_symlinks=False):
                continue
            stat = entry.stat(follow_symlinks=False)
            if stat.st_size > 0:
                images.append(
                    {
                        "filename": entry.name,
                        "size": stat.st_size,
                        "modified": int(stat.st_mtime * 1000),
                        "url": f"{route}/{quote(uav_id)}/{quote(entry.name)}",
                    }
                )
    images.sort(key=lambda image: image["filename"])
    return images


def list_saved_images(image_root: Path, route: str) -> Dict[str, List[Dict[str, Any]]]:
    """Returns the images on the local disk, grouped by UAV ID. Reads only the
    disk, so it works without a Jetson. Blocking; call it from a worker thread.

    Raises:
        OSError: if the image folder exists but cannot be read
    """
    try:
        with os.scandir(image_root) as entries:
            folders = [
                entry
                for entry in entries
                if _is_valid(validate_uav_id, entry.name)
                and entry.is_dir(follow_symlinks=False)
                # is_dir() does not treat a Windows junction as a link
                and Path(entry.path).resolve() == Path(entry.path)
            ]
    except FileNotFoundError:
        return {}

    result: Dict[str, List[Dict[str, Any]]] = {}
    for folder in sorted(folders, key=lambda entry: entry.name):
        try:
            images = _list_images_of_uav(folder.path, folder.name, route)
        except OSError as ex:
            if log is not None:
                log.warning("Cannot read the images of UAV %s: %s", folder.name, ex)
            continue
        if images:
            result[folder.name] = images
    return result


def _find_saved_image(image_root: Path, uav_id: str, filename: str) -> Optional[Path]:
    """Returns the path of a saved image, or ``None`` if there is no such image.

    The two names are already validated, so they cannot leave the image folder by
    themselves. ``image_root`` is fully resolved, so comparing with the resolved
    path also rejects anything that leaves it through a symlink or junction.
    """
    path = image_root / uav_id / filename
    try:
        if path.resolve() == path and path.is_file() and path.stat().st_size > 0:
            return path
    except OSError:
        pass
    return None


@blueprint.route("/<uav_id>/<filename>", methods=["GET"])
async def get_saved_image(uav_id: str, filename: str):
    """Serves a saved image. Only ever reads the file."""
    if _image_root is None:
        # Quart cannot unmount a blueprint, so this outlives an unloaded extension
        abort(503)

    if not (
        _is_valid(validate_uav_id, uav_id) and _is_valid(validate_filename, filename)
    ):
        abort(400)

    path = _find_saved_image(_image_root, uav_id, filename)
    if path is None:
        abort(404)

    try:
        response = await send_file(
            path,
            mimetype="image/jpeg",
            cache_timeout=IMAGE_CACHE_SECONDS,
            conditional=True,
        )
    except OSError:
        abort(404)

    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


def handle_download_request(message: Any, sender: Any, hub: Any) -> Any:
    """Acknowledges right away; the transfers continue in the background."""
    assert _manager is not None
    ids = message.body.get("ids")
    if (
        not isinstance(ids, list)
        or not ids
        or not all(isinstance(uav_id, str) for uav_id in ids)
    ):
        return hub.reject(message, reason="'ids' must be a non-empty list of UAV IDs")
    return {"type": DOWNLOAD_RESPONSE_TYPE, **_manager.request(ids)}


def handle_status_request(message: Any, sender: Any, hub: Any) -> Dict[str, Any]:
    """Lets a GCS that has just (re)connected catch up with the downloads."""
    assert _manager is not None
    return {"type": STATUS_RESPONSE_TYPE, "downloads": _manager.snapshot()}


async def handle_saved_list_request(message: Any, sender: Any, hub: Any) -> Any:
    assert _image_root is not None
    try:
        # In a thread: the folder may hold many images, and the Trio loop also
        # has to keep serving telemetry.
        images = await trio.to_thread.run_sync(list_saved_images, _image_root, _route)
    except OSError as ex:
        return hub.reject(message, reason=f"Cannot read the image folder: {ex}")
    return {"type": SAVED_LIST_RESPONSE_TYPE, "images": images}


def _get_jetsons(configuration: Mapping[str, Any], logger: Logger) -> Dict[str, str]:
    jetsons = configuration.get("jetsons", {})
    if not isinstance(jetsons, dict):
        logger.warning("Ignoring 'jetsons' setting: it must map UAV IDs to URLs")
        return {}
    return dict(jetsons)


def _get_offline_limit(configuration: Mapping[str, Any], logger: Logger) -> int:
    value = configuration.get(
        "max_consecutive_offline_errors", DEFAULT_MAX_CONSECUTIVE_OFFLINE_ERRORS
    )
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        logger.warning("Ignoring invalid max_consecutive_offline_errors: %r", value)
        return DEFAULT_MAX_CONSECUTIVE_OFFLINE_ERRORS
    return value


async def run(app, configuration, logger):
    """Background task that is active while the extension is loaded."""
    jetsons = _get_jetsons(configuration, logger)
    image_root = Path(configuration.get("image_dir", DEFAULT_IMAGE_ROOT)).resolve()
    route = configuration.get("route", DEFAULT_ROUTE).rstrip("/")
    offline_limit = _get_offline_limit(configuration, logger)

    if not jetsons:
        logger.info("No Jetsons are configured; image downloads are not available")

    http_server = app.import_api("http_server")

    # Download tasks live in this nursery so they end when the extension is
    # unloaded; the downloader removes any partial file when it is cancelled.
    async with trio.open_nursery() as nursery:
        manager = DownloadManager(
            app.message_hub, nursery, jetsons, image_root, offline_limit, logger
        )
        with ExitStack() as stack:
            stack.enter_context(
                overridden(
                    globals(),
                    log=logger,
                    _manager=manager,
                    _image_root=image_root,
                    _route=route,
                )
            )
            stack.enter_context(http_server.mounted(blueprint, path=route))
            stack.enter_context(
                app.message_hub.use_message_handlers(
                    {
                        DOWNLOAD_REQUEST_TYPE: handle_download_request,
                        STATUS_REQUEST_TYPE: handle_status_request,
                        SAVED_LIST_REQUEST_TYPE: handle_saved_list_request,
                    }
                )
            )
            await trio.sleep_forever()


dependencies = ("http_server",)
description = "Downloads detection images from the Jetsons of the UAVs"
schema = {
    "properties": {
        "jetsons": {
            "type": "object",
            "title": "Jetson of each UAV",
            "description": (
                "Maps the GCS ID of a UAV to the base URL of its Jetson, for "
                "example {\"07\": \"http://192.168.2.146:8000\"}. The ID must "
                "match exactly."
            ),
            "additionalProperties": {"type": "string"},
            "default": {},
        },
        "image_dir": {
            "type": "string",
            "title": "Image directory",
            "description": (
                "Directory of the saved images; contains one folder per UAV. "
                "Relative to the working directory of the server."
            ),
            "default": str(DEFAULT_IMAGE_ROOT),
        },
        "route": {
            "type": "string",
            "title": "URL root",
            "description": (
                "URL where the saved images are available within the HTTP "
                "namespace of the server"
            ),
            "default": DEFAULT_ROUTE,
        },
        "max_consecutive_offline_errors": {
            "type": "integer",
            "title": "Consecutive connection errors before giving up",
            "description": (
                "A download stops after this many images in a row failed because "
                "the Jetson could not be reached"
            ),
            "minimum": 1,
            "default": DEFAULT_MAX_CONSECUTIVE_OFFLINE_ERRORS,
        },
    }
}
