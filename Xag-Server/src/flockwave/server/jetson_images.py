"""Downloads detection images from a UAV's Jetson and saves them on the Ground PC.

The Jetson runs an image server with this verified API::

    GET /get_image_list     -> {"count": N, "result": ["<name>.jpg", ...], "success": true}
    GET /get_image/<name>   -> the JPEG bytes

Images are saved as ``<image_root>/<uavId>/<filename>``. Bytes are streamed to a
temporary ``.part`` file and only renamed to the final name once complete and
valid, so a file with an image name is always a whole image.

Which Jetson belongs to which UAV is never assumed here: callers pass a
``{uav id: base URL}`` mapping, normally from the configuration. The filename
prefix (``UAV5_...``) does not identify the GCS UAV and is not interpreted.

This module has no Flockwave imports, so it can be tested on its own. The
extension that exposes it to the GCS is a thin layer on top of
`download_uav_images`.
"""

from __future__ import annotations

import logging
import os
import re
import secrets

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, List, Mapping, Optional, Set, Union
from urllib.parse import quote, urlsplit

import httpx
import trio

__all__ = (
    "BatchResult",
    "DEFAULT_IMAGE_ROOT",
    "DEFAULT_JETSON_BASE_URL",
    "ImageResult",
    "JetsonImageClient",
    "JetsonImageError",
    "download_uav_images",
    "resolve_jetson_url",
    "validate_filename",
    "validate_uav_id",
)

log = logging.getLogger(__name__)

#: Address of the Jetson verified so far. Only the default of a directly created
#: client: `download_uav_images` always takes the address from its mapping.
DEFAULT_JETSON_BASE_URL = "http://192.168.2.146:8000"

#: Relative to the working directory of the server, which is ``Xag-Server``.
DEFAULT_IMAGE_ROOT = Path("jetson_images")

DEFAULT_CONNECT_TIMEOUT = 5.0
DEFAULT_READ_TIMEOUT = 30.0

#: Stops a misbehaving server from filling the disk. Real images are ~10 KB.
DEFAULT_MAX_IMAGE_BYTES = 64 * 1024 * 1024

#: Leaves room for the path in front of the name within the Windows path limit.
MAX_FILENAME_LENGTH = 200

STATUS_DOWNLOADED = "downloaded"
STATUS_SKIPPED = "skipped"
STATUS_FAILED = "failed"

_JPEG_START = b"\xff\xd8\xff"
_JPEG_END = b"\xff\xd9"

_FILENAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._ -]*\.jpe?g", re.IGNORECASE)
_UAV_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,32}")
_WINDOWS_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)


class JetsonImageError(Exception):
    """A failed Jetson operation.

    Attributes:
        code: stable identifier of the failure, one of ``not_configured``,
            ``invalid_uav_id``, ``invalid_url``, ``invalid_filename``,
            ``jetson_offline``, ``timeout``, ``connection_error``, ``http_error``,
            ``not_found``, ``invalid_response``, ``jetson_error``,
            ``invalid_image``, ``incomplete_download``, ``too_large``,
            ``write_failed`` or ``download_in_progress``
        message: description that can be shown to the operator
    """

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class ImageResult:
    """What happened to one image."""

    filename: str
    status: str
    path: Optional[Path] = None
    size: int = 0
    error_code: Optional[str] = None
    error_message: Optional[str] = None


@dataclass
class BatchResult:
    """What has happened so far in a download of all the images of one UAV."""

    uav_id: str
    total: int = 0
    results: List[ImageResult] = field(default_factory=list)

    def _with_status(self, status: str) -> List[ImageResult]:
        return [result for result in self.results if result.status == status]

    @property
    def downloaded(self) -> List[ImageResult]:
        return self._with_status(STATUS_DOWNLOADED)

    @property
    def skipped(self) -> List[ImageResult]:
        return self._with_status(STATUS_SKIPPED)

    @property
    def failed(self) -> List[ImageResult]:
        return self._with_status(STATUS_FAILED)


ProgressCallback = Callable[[BatchResult, Optional[ImageResult]], Awaitable[None]]


def _is_reserved_on_windows(name: str) -> bool:
    return name.split(".")[0].rstrip(" ").upper() in _WINDOWS_RESERVED_NAMES


def validate_filename(filename: Any) -> str:
    """Returns ``filename`` if it is a plain JPEG name that is safe to use as both
    a local file name and a URL segment.

    The allowed characters leave no way to write a path separator, a drive letter
    or an alternate data stream, and the name cannot start with a dot.

    Raises:
        JetsonImageError: with code ``invalid_filename`` if it is not
    """
    if (
        not isinstance(filename, str)
        or len(filename) > MAX_FILENAME_LENGTH
        or not _FILENAME_RE.fullmatch(filename)
        or _is_reserved_on_windows(filename)
    ):
        raise JetsonImageError("invalid_filename", f"Invalid filename: {filename!r}")
    return filename


def validate_uav_id(uav_id: Any) -> str:
    """Returns ``uav_id`` if it is safe to use as a directory name.

    Raises:
        JetsonImageError: with code ``invalid_uav_id`` if it is not
    """
    if (
        not isinstance(uav_id, str)
        or not _UAV_ID_RE.fullmatch(uav_id)
        or _is_reserved_on_windows(uav_id)
    ):
        raise JetsonImageError("invalid_uav_id", f"Invalid UAV ID: {uav_id!r}")
    return uav_id


def resolve_jetson_url(uav_id: str, jetsons: Mapping[str, str]) -> str:
    """Returns the base URL of the Jetson of a UAV from a configured mapping.

    The ID must match a key exactly: ``"01"``, ``"1"`` and ``"001"`` are different
    UAVs, and there is no fallback to a default address.

    Raises:
        JetsonImageError: if the ID is invalid, is not in the mapping or its URL is
            not a usable http(s) URL
    """
    validate_uav_id(uav_id)
    url = jetsons.get(uav_id)
    if not url:
        raise JetsonImageError(
            "not_configured", f"No Jetson is configured for UAV {uav_id}"
        )

    try:
        parts = urlsplit(url)
        is_usable = parts.scheme in ("http", "https") and bool(parts.hostname)
    except (AttributeError, TypeError, ValueError):
        is_usable = False
    if not is_usable:
        raise JetsonImageError(
            "invalid_url", f"Invalid Jetson URL for UAV {uav_id}: {url!r}"
        )
    return url.rstrip("/")


def _is_saved(path: Path) -> bool:
    """Whether ``path`` holds a downloaded image. Images only get their final name
    once complete, so a non-empty file is a whole image."""
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def _remove_quietly(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as ex:
        log.warning("Could not remove temporary file %s: %s", path, ex)


class JetsonImageClient:
    """Async HTTP client of one Jetson image server. Use with ``async with``."""

    def __init__(
        self,
        base_url: str = DEFAULT_JETSON_BASE_URL,
        *,
        connect_timeout: float = DEFAULT_CONNECT_TIMEOUT,
        read_timeout: float = DEFAULT_READ_TIMEOUT,
        max_image_bytes: int = DEFAULT_MAX_IMAGE_BYTES,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ):
        self._base_url = base_url.rstrip("/")
        self._max_image_bytes = max_image_bytes
        # trust_env=False: the Jetson is on the local network, so a system-wide
        # proxy setting must not be applied to it.
        self._http = httpx.AsyncClient(
            timeout=httpx.Timeout(read_timeout, connect=connect_timeout),
            transport=transport,
            trust_env=False,
        )

    async def __aenter__(self) -> "JetsonImageClient":
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        await self._http.aclose()

    def _translate(self, ex: httpx.RequestError) -> JetsonImageError:
        """Converts a network error from httpx into an operator-readable error."""
        if isinstance(ex, (httpx.ConnectError, httpx.ConnectTimeout)):
            return JetsonImageError(
                "jetson_offline", f"Cannot reach the Jetson at {self._base_url}"
            )
        if isinstance(ex, httpx.TimeoutException):
            return JetsonImageError(
                "timeout", f"The Jetson at {self._base_url} stopped responding"
            )
        return JetsonImageError(
            "connection_error",
            f"Connection to the Jetson at {self._base_url} failed: {ex!r}",
        )

    async def list_images(self) -> List[str]:
        """Returns the image names reported by the Jetson. The entries are strings
        but not necessarily safe names; `download_image` validates each one.

        Raises:
            JetsonImageError: if the Jetson cannot be reached or its response does
                not have the expected format
        """
        try:
            response = await self._http.get(f"{self._base_url}/get_image_list")
        except httpx.RequestError as ex:
            raise self._translate(ex) from ex

        if response.status_code != 200:
            raise JetsonImageError(
                "http_error", f"Image list failed: HTTP {response.status_code}"
            )

        try:
            data = response.json()
        except ValueError as ex:
            raise JetsonImageError(
                "invalid_response", "The image list is not valid JSON"
            ) from ex

        if not isinstance(data, dict):
            raise JetsonImageError(
                "invalid_response", "The image list is not a JSON object"
            )
        if data.get("success") is not True:
            raise JetsonImageError(
                "jetson_error",
                f"The Jetson reported a failure: {data.get('message', 'no details')}",
            )

        names = data.get("result")
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            raise JetsonImageError(
                "invalid_response", "'result' is not a list of file names"
            )

        count = data.get("count")
        if type(count) is not int or count != len(names):
            raise JetsonImageError(
                "invalid_response",
                f"'count' is {count!r} but the list has {len(names)} name(s)",
            )
        return names

    async def download_image(
        self, filename: str, directory: Union[str, Path]
    ) -> ImageResult:
        """Saves one image in ``directory`` unless it is already there.

        Returns:
            a result with status ``downloaded`` or ``skipped``

        Raises:
            JetsonImageError: if the image could not be saved; nothing is left
                behind in the directory in that case
        """
        name = validate_filename(filename)
        directory = Path(directory)
        target = directory / name

        if _is_saved(target):
            return ImageResult(name, STATUS_SKIPPED, target, target.stat().st_size)

        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as ex:
            raise JetsonImageError(
                "write_failed", f"Cannot create {directory}: {ex}"
            ) from ex

        # A short random name: the image name may be close to the path limit, and
        # two downloads of the same image must not write to the same file.
        part = directory / f"{secrets.token_hex(8)}.part"
        try:
            size = await self._fetch_to_file(name, part)

            # Another download may have finished this image while this one was
            # running. There is no checkpoint between the check and the rename,
            # so a saved image is never overwritten.
            if _is_saved(target):
                return ImageResult(name, STATUS_SKIPPED, target, target.stat().st_size)

            try:
                os.replace(part, target)
            except OSError as ex:
                raise JetsonImageError(
                    "write_failed", f"Cannot save {name}: {ex}"
                ) from ex
            return ImageResult(name, STATUS_DOWNLOADED, target, size)
        finally:
            # Also runs on cancellation. The file is already closed by now, which
            # Windows requires before it can be deleted.
            _remove_quietly(part)

    async def _fetch_to_file(self, name: str, part: Path) -> int:
        url = f"{self._base_url}/get_image/{quote(name, safe='')}"
        try:
            async with self._http.stream("GET", url) as response:
                if response.status_code == 404:
                    raise JetsonImageError(
                        "not_found", f"{name} is not on the Jetson"
                    )
                if response.status_code != 200:
                    raise JetsonImageError(
                        "http_error",
                        f"Download of {name} failed: HTTP {response.status_code}",
                    )
                return await self._write_body(response, name, part)
        except httpx.RequestError as ex:
            raise self._translate(ex) from ex

    async def _write_body(
        self, response: httpx.Response, name: str, part: Path
    ) -> int:
        """Streams the response to ``part``, keeping only the first and last few
        bytes of the image in memory for validation."""
        size = 0
        head = b""
        tail = b""
        chunks = response.aiter_bytes()
        try:
            async with await trio.open_file(part, "wb") as f:
                try:
                    async for chunk in chunks:
                        if len(head) < len(_JPEG_START):
                            head = (head + chunk)[: len(_JPEG_START)]
                            if not _JPEG_START.startswith(head):
                                raise JetsonImageError(
                                    "invalid_image", f"{name} is not a JPEG image"
                                )

                        size += len(chunk)
                        if size > self._max_image_bytes:
                            raise JetsonImageError(
                                "too_large",
                                f"{name} is larger than {self._max_image_bytes} bytes",
                            )

                        tail = (tail + chunk)[-len(_JPEG_END) :]
                        await f.write(chunk)
                finally:
                    # Stopping early must not leave the generator to the garbage
                    # collector, which Trio warns about.
                    await chunks.aclose()

                self._check_complete(response, name, size, head, tail)

                # The image is about to get its final name, after which it is
                # never downloaded again: it must really be on the disk.
                await f.flush()
                await trio.to_thread.run_sync(os.fsync, f.fileno())
        except OSError as ex:
            raise JetsonImageError(
                "write_failed", f"Cannot write {name}: {ex}"
            ) from ex
        return size

    @staticmethod
    def _check_complete(
        response: httpx.Response, name: str, size: int, head: bytes, tail: bytes
    ) -> None:
        declared = response.headers.get("Content-Length")
        if (
            declared is not None
            and declared.isdigit()
            and "Content-Encoding" not in response.headers
            and int(declared) != size
        ):
            raise JetsonImageError(
                "incomplete_download",
                f"{name}: received {size} of {declared} bytes",
            )
        if head != _JPEG_START:
            raise JetsonImageError("invalid_image", f"{name} is not a JPEG image")
        if tail != _JPEG_END:
            raise JetsonImageError(
                "invalid_image", f"{name} does not end like a complete JPEG image"
            )


#: Image folders with a running `download_uav_images`. Tasks of a Trio program
#: only switch at checkpoints, so a plain set is enough.
_active_directories: Set[Path] = set()


async def download_uav_images(
    uav_id: str,
    jetsons: Mapping[str, str],
    *,
    image_root: Union[str, Path] = DEFAULT_IMAGE_ROOT,
    on_progress: Optional[ProgressCallback] = None,
    **client_options: Any,
) -> BatchResult:
    """Downloads every image on the Jetson of a UAV that is not saved yet.

    Images are transferred one after the other, and a failed image is recorded in
    the result without stopping the rest.

    Parameters:
        uav_id: the GCS ID of the UAV; also the name of its image folder
        jetsons: mapping from UAV ID to the base URL of its Jetson
        image_root: the folder that contains the per-UAV image folders
        on_progress: awaited as ``(batch, None)`` once the image list is known,
            then as ``(batch, image_result)`` after each image
        client_options: additional arguments of `JetsonImageClient`

    Returns:
        the outcome of each image

    Raises:
        JetsonImageError: if nothing could be attempted: the UAV has no usable
            Jetson, its image list cannot be fetched, or this UAV already has a
            running download (``download_in_progress``)
    """
    base_url = resolve_jetson_url(uav_id, jetsons)
    directory = Path(image_root) / uav_id
    key = directory.resolve()

    if key in _active_directories:
        raise JetsonImageError(
            "download_in_progress", f"UAV {uav_id} already has a running download"
        )

    _active_directories.add(key)
    try:
        # Nothing else writes to this folder now, so any .part file in it was left
        # behind by a server that was stopped in the middle of a download.
        for leftover in directory.glob("*.part"):
            _remove_quietly(leftover)

        async with JetsonImageClient(base_url, **client_options) as client:
            names = list(dict.fromkeys(await client.list_images()))
            batch = BatchResult(uav_id=uav_id, total=len(names))
            if on_progress is not None:
                await on_progress(batch, None)

            for name in names:
                try:
                    result = await client.download_image(name, directory)
                except JetsonImageError as ex:
                    log.warning("UAV %s: %s: %s", uav_id, name, ex.message)
                    result = ImageResult(
                        name,
                        STATUS_FAILED,
                        error_code=ex.code,
                        error_message=ex.message,
                    )
                batch.results.append(result)
                if on_progress is not None:
                    await on_progress(batch, result)
        return batch
    finally:
        _active_directories.discard(key)
