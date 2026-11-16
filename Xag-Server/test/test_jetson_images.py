"""Tests of the Jetson image download against a mocked Jetson HTTP API.

Nothing here contacts a real Jetson or UAV. Most tests use `httpx.MockTransport`;
the few under "Real sockets" use a fake server on the loopback interface, because
a mocked transport skips the code that connects httpx to Trio.
"""

from functools import partial

import httpx
import pytest
import trio

from flockwave.server.jetson_images import (
    JetsonImageClient,
    JetsonImageError,
    download_uav_images,
    resolve_jetson_url,
    validate_filename,
    validate_uav_id,
)

JPEG = b"\xff\xd8\xff\xe0" + b"image-data" * 20 + b"\xff\xd9"
BASE_URL = "http://jetson.test:8000"
JETSONS = {"07": BASE_URL}

# The six filenames returned by the real Jetson
REAL_NAMES = [
    "UAV5_0_10_12.9263778_80.05338619999999_53.936_277.54303984883046_4.950380664660433_7.383642813553469_1_843.0_439.5_12.925295477_80.052371118.jpg",
    "UAV5_0_230_12.9295063_80.0511756_53.998000000000005_281.5718542515192_3.1346529941011756_-9.792191203595284_5_784.5_184.0_12.928400802_80.049797322.jpg",
    "UAV5_0_245_12.929644_80.0506888_54.142_286.2700954947608_0.3593899866132318_-9.262165108907709_1_858.0_78.5_12.92854383_80.048909457.jpg",
    "UAV5_0_246_12.9296543_80.0506527_54.103_286.31372674317885_0.11629046730330653_-9.344006143090095_1_835.5_78.0_12.92852488_80.048842079.jpg",
    "UAV5_0_597_12.9294119_80.0455236_23.587_265.787259758863_-1.1764176953778331_-1.688168445002275_3_681.0_502.5_12.928572181_80.045093933.jpg",
    "UAV5_0_614_12.9294122_80.0455238_19.135_265.802163231632_-0.5514122707525306_-0.3312637478587953_4_811.5_656.0_12.928799886_80.045236009.jpg",
]


class Stream(httpx.AsyncByteStream):
    """Response body that yields byte chunks and raises any exception it reaches."""

    def __init__(self, *items):
        self.items = items

    async def __aiter__(self):
        for item in self.items:
            if isinstance(item, Exception):
                raise item
            yield item


class FakeJetson:
    """Mock of the Jetson API. Each image maps to bytes, an `httpx.Response`, or an
    exception to raise instead of responding."""

    def __init__(self, images=None, image_list=None):
        self.images = dict(images or {})
        self.image_list = image_list
        self.image_requests = []

    def transport(self):
        return httpx.MockTransport(self._handle)

    async def _handle(self, request):
        path = request.url.raw_path.decode()
        if path == "/get_image_list":
            if isinstance(self.image_list, Exception):
                raise self.image_list
            if isinstance(self.image_list, httpx.Response):
                return self.image_list
            names = list(self.images) if self.image_list is None else self.image_list
            return httpx.Response(
                200, json={"count": len(names), "result": names, "success": True}
            )

        assert path.startswith("/get_image/"), path
        name = path[len("/get_image/") :]
        self.image_requests.append(name)
        reply = self.images.get(name, httpx.Response(404, json={"success": False}))
        if isinstance(reply, Exception):
            raise reply
        return reply if isinstance(reply, httpx.Response) else httpx.Response(200, content=reply)


async def run_batch(jetson, root, uav_id="07", **kwargs):
    return await download_uav_images(
        uav_id, JETSONS, image_root=root, transport=jetson.transport(), **kwargs
    )


def files_in(directory):
    """Names of everything in a folder, so that a stray .part file fails a test."""
    return sorted(path.name for path in directory.iterdir()) if directory.exists() else []


def status_by_name(batch):
    return {result.filename: result.status for result in batch.results}


def error_by_name(batch):
    return {result.filename: result.error_code for result in batch.failed}


# Validation and UAV mapping --------------------------------------------------


@pytest.mark.parametrize("name", [*REAL_NAMES, "a.jpg", "A.JPG", "b.jpeg", "x y-1.jpg"])
def test_valid_filenames(name):
    assert validate_filename(name) == name


@pytest.mark.parametrize(
    "name",
    [
        None,
        42,
        "",
        ".",
        "..",
        ".jpg",
        ".hidden.jpg",
        "../secret.jpg",
        "..\\secret.jpg",
        "dir/a.jpg",
        "dir\\a.jpg",
        "C:a.jpg",
        "a.jpg:stream",
        "a.jpg\n",
        "a%2f.jpg",
        "a.png",
        "a.exe",
        "a.jpg.exe",
        "a.part",
        "CON.jpg",
        "nul.jpeg",
        "x" * 200 + ".jpg",
    ],
)
def test_invalid_filenames(name):
    with pytest.raises(JetsonImageError) as info:
        validate_filename(name)
    assert info.value.code == "invalid_filename"


@pytest.mark.parametrize("uav_id", ["01", "05", "1", "001", "uav-1_a"])
def test_valid_uav_ids(uav_id):
    assert validate_uav_id(uav_id) == uav_id


@pytest.mark.parametrize("uav_id", [None, 1, "", "..", "a/b", "a\\b", "a:b", "CON", "x" * 33])
def test_invalid_uav_ids(uav_id):
    with pytest.raises(JetsonImageError) as info:
        validate_uav_id(uav_id)
    assert info.value.code == "invalid_uav_id"


def test_mapping_comes_only_from_the_configuration():
    jetsons = {"01": "http://10.0.0.1:8000/", "05": "http://10.0.0.5:8000"}
    assert resolve_jetson_url("01", jetsons) == "http://10.0.0.1:8000"
    assert resolve_jetson_url("05", jetsons) == "http://10.0.0.5:8000"


@pytest.mark.parametrize("uav_id", ["1", "001", "02"])
def test_mapping_has_no_id_normalisation_or_fallback(uav_id):
    with pytest.raises(JetsonImageError) as info:
        resolve_jetson_url(uav_id, {"01": "http://10.0.0.1:8000"})
    assert info.value.code == "not_configured"


@pytest.mark.parametrize("url", ["10.0.0.1:8000", "ftp://10.0.0.1", "http://", 8000])
def test_mapping_rejects_unusable_urls(url):
    with pytest.raises(JetsonImageError) as info:
        resolve_jetson_url("01", {"01": url})
    assert info.value.code == "invalid_url"


async def test_unconfigured_uav_makes_no_request(tmp_path):
    jetson = FakeJetson({"a.jpg": JPEG})
    with pytest.raises(JetsonImageError) as info:
        await download_uav_images(
            "01", {}, image_root=tmp_path, transport=jetson.transport()
        )
    assert info.value.code == "not_configured"
    assert jetson.image_requests == []
    assert files_in(tmp_path) == []


# Image list ------------------------------------------------------------------


async def test_image_list_of_the_verified_format():
    # The exact body of a real /get_image_list response, as a raw byte string
    body = (
        b'{"count":2,"result":["' + REAL_NAMES[0].encode() + b'","'
        + REAL_NAMES[1].encode() + b'"],"success":true}\n'
    )
    jetson = FakeJetson(image_list=httpx.Response(200, content=body))
    async with JetsonImageClient(BASE_URL, transport=jetson.transport()) as client:
        assert await client.list_images() == REAL_NAMES[:2]


async def test_empty_image_list(tmp_path):
    batch = await run_batch(FakeJetson({}), tmp_path)
    assert batch.total == 0
    assert batch.results == []


@pytest.mark.parametrize(
    "response,code",
    [
        (httpx.Response(200, content=b"<html>not json</html>"), "invalid_response"),
        (httpx.Response(200, json=["a.jpg"]), "invalid_response"),
        (httpx.Response(200, json={"count": 0, "success": True}), "invalid_response"),
        (httpx.Response(200, json={"count": 1, "result": "a.jpg", "success": True}), "invalid_response"),
        (httpx.Response(200, json={"count": 1, "result": [1], "success": True}), "invalid_response"),
        (httpx.Response(200, json={"result": ["a.jpg"], "success": True}), "invalid_response"),
        (httpx.Response(200, json={"count": 2, "result": ["a.jpg"], "success": True}), "invalid_response"),
        (httpx.Response(200, json={"count": True, "result": ["a.jpg"], "success": True}), "invalid_response"),
        (httpx.Response(200, json={"count": 0, "result": [], "success": False}), "jetson_error"),
        (httpx.Response(200, json={"count": 0, "result": []}), "jetson_error"),
        (httpx.Response(500, content=b"boom"), "http_error"),
        (httpx.Response(404, content=b"missing"), "http_error"),
        (httpx.Response(302, headers={"Location": "http://elsewhere.test/"}), "http_error"),
    ],
)
async def test_bad_image_list_responses(response, code, tmp_path):
    with pytest.raises(JetsonImageError) as info:
        await run_batch(FakeJetson(image_list=response), tmp_path)
    assert info.value.code == code


@pytest.mark.parametrize(
    "error,code",
    [
        (httpx.ConnectError("refused"), "jetson_offline"),
        (httpx.ConnectTimeout("no route"), "jetson_offline"),
        (httpx.ReadTimeout("silence"), "timeout"),
        (httpx.RemoteProtocolError("garbage"), "connection_error"),
    ],
)
async def test_jetson_unreachable_for_the_image_list(error, code, tmp_path):
    with pytest.raises(JetsonImageError) as info:
        await run_batch(FakeJetson(image_list=error), tmp_path)
    assert info.value.code == code
    assert files_in(tmp_path / "07") == []


# Successful downloads ----------------------------------------------------------


async def test_successful_download_saves_identical_bytes(tmp_path):
    jetson = FakeJetson({REAL_NAMES[0]: JPEG})
    batch = await run_batch(jetson, tmp_path)

    saved = tmp_path / "07" / REAL_NAMES[0]
    assert saved.read_bytes() == JPEG
    assert files_in(tmp_path) == ["07"]
    assert files_in(tmp_path / "07") == [REAL_NAMES[0]]

    assert batch.uav_id == "07"
    assert batch.total == 1
    [result] = batch.downloaded
    assert (result.path, result.size) == (saved, len(JPEG))
    assert jetson.image_requests == [REAL_NAMES[0]]


async def test_multiple_downloads_of_the_real_filenames(tmp_path):
    images = {name: JPEG + str(i).encode() + b"\xff\xd9" for i, name in enumerate(REAL_NAMES)}
    batch = await run_batch(FakeJetson(images), tmp_path)

    assert len(batch.downloaded) == 6
    assert batch.failed == []
    assert files_in(tmp_path / "07") == sorted(REAL_NAMES)
    for name, content in images.items():
        assert (tmp_path / "07" / name).read_bytes() == content


async def test_each_uav_has_its_own_folder(tmp_path):
    jetson = FakeJetson({"a.jpg": JPEG})
    for uav_id in ("01", "05"):
        await download_uav_images(
            uav_id,
            {uav_id: BASE_URL},
            image_root=tmp_path,
            transport=jetson.transport(),
        )
    assert (tmp_path / "01" / "a.jpg").exists()
    assert (tmp_path / "05" / "a.jpg").exists()
    # The same name on another UAV is another image, so it is not skipped
    assert jetson.image_requests == ["a.jpg", "a.jpg"]


async def test_jpeg_markers_split_across_chunks(tmp_path):
    body = Stream(JPEG[:1], JPEG[1:2], JPEG[2:-1], JPEG[-1:])
    batch = await run_batch(
        FakeJetson({"a.jpg": httpx.Response(200, stream=body)}), tmp_path
    )
    assert len(batch.downloaded) == 1
    assert (tmp_path / "07" / "a.jpg").read_bytes() == JPEG


async def test_image_is_streamed_to_disk_while_it_arrives(tmp_path):
    chunk = b"x" * (1024 * 1024)
    sizes_seen = []

    class WatchingStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield JPEG[:3] + chunk
            for _ in range(3):
                [part] = (tmp_path / "07").glob("*.part")
                sizes_seen.append(part.stat().st_size)
                yield chunk
            yield b"\xff\xd9"

    batch = await run_batch(
        FakeJetson({"a.jpg": httpx.Response(200, stream=WatchingStream())}), tmp_path
    )
    assert len(batch.downloaded) == 1
    # Each chunk is on the disk before the next one is requested
    assert sizes_seen[0] >= len(chunk)
    assert sizes_seen[1] >= 2 * len(chunk)
    assert sizes_seen[2] >= 3 * len(chunk)


async def test_progress_is_reported_for_each_image(tmp_path):
    calls = []

    async def on_progress(batch, result):
        calls.append((batch.total, len(batch.results), result and result.status))

    jetson = FakeJetson({"a.jpg": JPEG, "b.jpg": b"bad"})
    await run_batch(jetson, tmp_path, on_progress=on_progress)
    assert calls == [(2, 0, None), (2, 1, "downloaded"), (2, 2, "failed")]


# Duplicate prevention -----------------------------------------------------------


async def test_already_downloaded_image_is_skipped_without_a_request(tmp_path):
    folder = tmp_path / "07"
    folder.mkdir()
    (folder / "old.jpg").write_bytes(b"existing content")

    jetson = FakeJetson({"old.jpg": JPEG, "new.jpg": JPEG})
    batch = await run_batch(jetson, tmp_path)

    assert status_by_name(batch) == {"old.jpg": "skipped", "new.jpg": "downloaded"}
    assert jetson.image_requests == ["new.jpg"]
    assert (folder / "old.jpg").read_bytes() == b"existing content"


async def test_second_run_downloads_nothing(tmp_path):
    jetson = FakeJetson({name: JPEG for name in REAL_NAMES})
    await run_batch(jetson, tmp_path)
    jetson.image_requests.clear()

    batch = await run_batch(jetson, tmp_path)
    assert len(batch.skipped) == 6
    assert jetson.image_requests == []


async def test_failed_image_is_retried_on_the_next_run(tmp_path):
    jetson = FakeJetson({"a.jpg": httpx.ReadError("dropped")})
    first = await run_batch(jetson, tmp_path)
    assert error_by_name(first) == {"a.jpg": "connection_error"}

    jetson.images["a.jpg"] = JPEG
    second = await run_batch(jetson, tmp_path)
    assert status_by_name(second) == {"a.jpg": "downloaded"}


async def test_empty_file_does_not_count_as_downloaded(tmp_path):
    folder = tmp_path / "07"
    folder.mkdir()
    (folder / "a.jpg").write_bytes(b"")

    batch = await run_batch(FakeJetson({"a.jpg": JPEG}), tmp_path)
    assert status_by_name(batch) == {"a.jpg": "downloaded"}
    assert (folder / "a.jpg").read_bytes() == JPEG


async def test_repeated_name_in_the_list_is_fetched_once(tmp_path):
    jetson = FakeJetson({"a.jpg": JPEG}, image_list=["a.jpg", "a.jpg"])
    batch = await run_batch(jetson, tmp_path)
    assert batch.total == 1
    assert jetson.image_requests == ["a.jpg"]


async def test_second_download_for_the_same_uav_is_refused(tmp_path):
    release = trio.Event()
    entered = trio.Event()

    class Waiting(httpx.AsyncByteStream):
        async def __aiter__(self):
            entered.set()
            await release.wait()
            yield JPEG

    jetson = FakeJetson({"a.jpg": httpx.Response(200, stream=Waiting())})
    other_uav = {**JETSONS, "08": BASE_URL}

    async with trio.open_nursery() as nursery:
        nursery.start_soon(run_batch, jetson, tmp_path)
        await entered.wait()

        with pytest.raises(JetsonImageError) as info:
            await run_batch(jetson, tmp_path)
        assert info.value.code == "download_in_progress"

        # Other UAVs are not held up
        await download_uav_images(
            "08",
            other_uav,
            image_root=tmp_path,
            transport=FakeJetson({"b.jpg": JPEG}).transport(),
        )
        release.set()

    assert files_in(tmp_path / "07") == ["a.jpg"]
    assert files_in(tmp_path / "08") == ["b.jpg"]


async def test_concurrent_direct_downloads_never_overwrite_a_saved_image(tmp_path):
    release = trio.Event()
    first_started = trio.Event()

    class Slow(httpx.AsyncByteStream):
        async def __aiter__(self):
            first_started.set()
            await release.wait()
            yield b"\xff\xd8\xff" + b"slow" + b"\xff\xd9"

    results = []
    fast = b"\xff\xd8\xff" + b"fast" + b"\xff\xd9"

    async def download(jetson):
        async with JetsonImageClient(BASE_URL, transport=jetson.transport()) as client:
            results.append(await client.download_image("a.jpg", tmp_path))

    async with trio.open_nursery() as nursery:
        nursery.start_soon(download, FakeJetson({"a.jpg": httpx.Response(200, stream=Slow())}))
        await first_started.wait()
        await download(FakeJetson({"a.jpg": fast}))
        release.set()

    assert [result.status for result in results] == ["downloaded", "skipped"]
    assert (tmp_path / "a.jpg").read_bytes() == fast
    assert files_in(tmp_path) == ["a.jpg"]


# Failures of a single image -------------------------------------------------------


@pytest.mark.parametrize(
    "reply,code",
    [
        (httpx.ConnectError("refused"), "jetson_offline"),
        (httpx.ConnectTimeout("no route"), "jetson_offline"),
        (httpx.ReadTimeout("silence"), "timeout"),
        (httpx.ReadError("reset"), "connection_error"),
        (httpx.Response(404, json={"success": False}), "not_found"),
        (httpx.Response(500, content=JPEG), "http_error"),
        (httpx.Response(503, content=b"busy"), "http_error"),
        (httpx.Response(302, headers={"Location": "/elsewhere"}), "http_error"),
        (b"<html>an error page</html>", "invalid_image"),
        (b"", "invalid_image"),
        (b"\xff", "invalid_image"),
        (b"\xff\xd8", "invalid_image"),
        (b"\xff\xd8\xff\xe0 no end marker", "invalid_image"),
        (b"PNG\xff\xd9", "invalid_image"),
    ],
)
async def test_failed_image_leaves_nothing_behind(reply, code, tmp_path):
    batch = await run_batch(FakeJetson({"a.jpg": reply}), tmp_path)
    assert error_by_name(batch) == {"a.jpg": code}
    assert batch.failed[0].error_message
    assert files_in(tmp_path / "07") == []


@pytest.mark.parametrize(
    "error,code",
    [
        (httpx.ReadError("cable pulled"), "connection_error"),
        (httpx.ReadTimeout("link lost"), "timeout"),
        (httpx.RemoteProtocolError("peer closed early"), "connection_error"),
    ],
)
async def test_interrupted_download_removes_the_part_file(error, code, tmp_path):
    seen_part = []

    class Interrupted(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield JPEG[:50] + b"x" * (1024 * 1024)
            seen_part.extend((tmp_path / "07").glob("*.part"))
            raise error

    batch = await run_batch(
        FakeJetson({"a.jpg": httpx.Response(200, stream=Interrupted())}), tmp_path
    )
    assert seen_part, "the test must fail while a .part file exists"
    assert error_by_name(batch) == {"a.jpg": code}
    assert files_in(tmp_path / "07") == []


async def test_body_shorter_than_content_length_is_rejected(tmp_path):
    # A valid JPEG on its own, so only the length check can catch this
    response = httpx.Response(
        200,
        headers={"Content-Length": str(len(JPEG) + 10)},
        stream=Stream(JPEG),
    )
    batch = await run_batch(FakeJetson({"a.jpg": response}), tmp_path)
    assert error_by_name(batch) == {"a.jpg": "incomplete_download"}
    assert files_in(tmp_path / "07") == []


async def test_oversized_image_is_stopped_while_streaming(tmp_path):
    chunks_sent = []

    class Endless(httpx.AsyncByteStream):
        async def __aiter__(self):
            for i in range(1000):
                chunks_sent.append(i)
                yield JPEG[:3] + b"x" * 1000

    batch = await run_batch(
        FakeJetson({"a.jpg": httpx.Response(200, stream=Endless())}),
        tmp_path,
        max_image_bytes=5000,
    )
    assert error_by_name(batch) == {"a.jpg": "too_large"}
    assert len(chunks_sent) < 10
    assert files_in(tmp_path / "07") == []


async def test_cancellation_removes_the_part_file(tmp_path):
    started = trio.Event()

    class Hanging(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield JPEG[:50]
            started.set()
            await trio.sleep_forever()

    jetson = FakeJetson({"a.jpg": httpx.Response(200, stream=Hanging())})
    async with trio.open_nursery() as nursery:
        nursery.start_soon(run_batch, jetson, tmp_path)
        await started.wait()
        assert len(list((tmp_path / "07").glob("*.part"))) == 1
        nursery.cancel_scope.cancel()

    assert files_in(tmp_path / "07") == []

    # The UAV can download again after the cancellation
    batch = await run_batch(FakeJetson({"a.jpg": JPEG}), tmp_path)
    assert status_by_name(batch) == {"a.jpg": "downloaded"}


async def test_part_file_left_by_a_stopped_server_is_removed(tmp_path):
    folder = tmp_path / "07"
    folder.mkdir()
    (folder / "0123456789abcdef.part").write_bytes(b"half an image")
    (folder / "kept.jpg").write_bytes(JPEG)

    await run_batch(FakeJetson({}), tmp_path)
    assert files_in(folder) == ["kept.jpg"]


async def test_unwritable_target_is_reported_and_cleaned_up(tmp_path):
    folder = tmp_path / "07"
    (folder / "a.jpg").mkdir(parents=True)  # a folder where the image must go

    batch = await run_batch(FakeJetson({"a.jpg": JPEG, "b.jpg": JPEG}), tmp_path)
    assert status_by_name(batch) == {"a.jpg": "failed", "b.jpg": "downloaded"}
    assert error_by_name(batch) == {"a.jpg": "write_failed"}
    assert files_in(folder) == ["a.jpg", "b.jpg"]
    assert (folder / "a.jpg").is_dir()


async def test_uncreatable_image_folder_is_reported(tmp_path):
    root = tmp_path / "not-a-folder"
    root.write_bytes(b"")

    batch = await run_batch(FakeJetson({"a.jpg": JPEG}), root)
    assert error_by_name(batch) == {"a.jpg": "write_failed"}


async def test_one_failure_does_not_interrupt_the_other_images(tmp_path):
    images = {
        "1-good.jpg": JPEG,
        "2-server-error.jpg": httpx.Response(500),
        "3-good.jpg": JPEG,
        "4-dropped.jpg": httpx.Response(
            200, stream=Stream(JPEG[:20], httpx.ReadError("dropped"))
        ),
        "5-good.jpg": JPEG,
        "6-not-a-jpeg.jpg": b"<html>",
        "7-timeout.jpg": httpx.ReadTimeout("silence"),
        "8-good.jpg": JPEG,
    }
    jetson = FakeJetson(images, image_list=[*images, "9-missing.jpg"])
    batch = await run_batch(jetson, tmp_path)

    assert batch.total == 9
    assert len(batch.results) == 9
    assert error_by_name(batch) == {
        "2-server-error.jpg": "http_error",
        "4-dropped.jpg": "connection_error",
        "6-not-a-jpeg.jpg": "invalid_image",
        "7-timeout.jpg": "timeout",
        "9-missing.jpg": "not_found",
    }
    assert files_in(tmp_path / "07") == [
        "1-good.jpg",
        "3-good.jpg",
        "5-good.jpg",
        "8-good.jpg",
    ]


@pytest.mark.parametrize(
    "name",
    ["../evil.jpg", "..\\evil.jpg", "/etc/evil.jpg", "C:\\evil.jpg", "..", "evil.exe"],
)
async def test_unsafe_name_from_the_jetson_is_never_requested_or_written(name, tmp_path):
    root = tmp_path / "images"
    jetson = FakeJetson({"good.jpg": JPEG}, image_list=[name, "good.jpg"])
    batch = await run_batch(jetson, root)

    assert error_by_name(batch) == {name: "invalid_filename"}
    assert jetson.image_requests == ["good.jpg"]
    assert files_in(root / "07") == ["good.jpg"]
    assert files_in(root) == ["07"]
    assert files_in(tmp_path) == ["images"]


# Real sockets on the loopback interface --------------------------------------------


def http_response(status_line, body, *, content_length=None, content_type="application/json"):
    length = len(body) if content_length is None else content_length
    headers = (
        f"HTTP/1.1 {status_line}\r\nContent-Type: {content_type}\r\n"
        f"Content-Length: {length}\r\nConnection: close\r\n\r\n"
    )
    return headers.encode() + body


async def serve_fake_jetson(nursery, routes):
    """Starts a minimal HTTP server on a free loopback port and returns its URL."""

    async def handler(stream):
        request = b""
        while b"\r\n\r\n" not in request:
            data = await stream.receive_some(4096)
            if not data:
                return
            request += data
        path = request.split(b" ")[1].decode()
        await stream.send_all(routes[path])
        await stream.aclose()

    listeners = await nursery.start(partial(trio.serve_tcp, host="127.0.0.1"), handler, 0)
    return f"http://127.0.0.1:{listeners[0].socket.getsockname()[1]}"


def image_list_response(*names):
    body = httpx.Response(
        200, json={"count": len(names), "result": list(names), "success": True}
    ).content
    return http_response("200 OK", body)


async def test_real_sockets_download(tmp_path):
    routes = {
        "/get_image_list": image_list_response("a.jpg"),
        "/get_image/a.jpg": http_response("200 OK", JPEG, content_type="image/jpeg"),
    }
    async with trio.open_nursery() as nursery:
        url = await serve_fake_jetson(nursery, routes)
        batch = await download_uav_images("07", {"07": url}, image_root=tmp_path)
        nursery.cancel_scope.cancel()

    assert status_by_name(batch) == {"a.jpg": "downloaded"}
    assert (tmp_path / "07" / "a.jpg").read_bytes() == JPEG


async def test_real_sockets_connection_closed_mid_image(tmp_path):
    routes = {
        "/get_image_list": image_list_response("cut.jpg", "ok.jpg"),
        # Announces more bytes than it sends, then closes the connection
        "/get_image/cut.jpg": http_response(
            "200 OK", JPEG[:50], content_length=len(JPEG), content_type="image/jpeg"
        ),
        "/get_image/ok.jpg": http_response("200 OK", JPEG, content_type="image/jpeg"),
    }
    async with trio.open_nursery() as nursery:
        url = await serve_fake_jetson(nursery, routes)
        batch = await download_uav_images("07", {"07": url}, image_root=tmp_path)
        nursery.cancel_scope.cancel()

    assert error_by_name(batch) == {"cut.jpg": "connection_error"}
    assert files_in(tmp_path / "07") == ["ok.jpg"]


async def test_real_sockets_read_timeout(tmp_path):
    async def silent(stream):
        await trio.sleep_forever()

    async with trio.open_nursery() as nursery:
        listeners = await nursery.start(partial(trio.serve_tcp, host="127.0.0.1"), silent, 0)
        port = listeners[0].socket.getsockname()[1]
        with pytest.raises(JetsonImageError) as info:
            await download_uav_images(
                "07",
                {"07": f"http://127.0.0.1:{port}"},
                image_root=tmp_path,
                read_timeout=0.2,
            )
        nursery.cancel_scope.cancel()
    assert info.value.code == "timeout"


async def test_real_sockets_jetson_offline(tmp_path):
    # Takes a free port, then releases it so that nothing is listening there
    listener = trio.socket.socket()
    await listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    listener.close()

    with pytest.raises(JetsonImageError) as info:
        await download_uav_images(
            "07", {"07": f"http://127.0.0.1:{port}"}, image_root=tmp_path
        )
    assert info.value.code == "jetson_offline"


async def test_system_proxy_settings_are_not_applied_to_the_jetson(tmp_path, monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:9")
    routes = {"/get_image_list": image_list_response()}
    async with trio.open_nursery() as nursery:
        url = await serve_fake_jetson(nursery, routes)
        batch = await download_uav_images("07", {"07": url}, image_root=tmp_path)
        nursery.cancel_scope.cancel()
    assert batch.total == 0
