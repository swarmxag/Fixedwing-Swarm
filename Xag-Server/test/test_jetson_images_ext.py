"""Tests of the extension that connects the Jetson image download to the GCS.

The message hub, the Quart application of the ``http_server`` extension and the
downloader are the real ones; only the HTTP traffic to the Jetsons is mocked.
Nothing here contacts a real Jetson, UAV or simulator, and every image is written
below ``tmp_path``.
"""

import logging
import os
import re
import socket
import sys

from contextlib import asynccontextmanager
from functools import partial
from itertools import count
from types import SimpleNamespace

import httpx
import pytest
import trio

from flockwave.ext.manager import ExtensionManager
from hypercorn.config import Config as HyperConfig
from hypercorn.trio import serve

from flockwave.server.config import EXTENSIONS
from flockwave.server.ext import jetson_images as ext
from flockwave.server.ext.http_server import extension as http_server
from flockwave.server.jetson_images import download_uav_images
from flockwave.server.message_hub import MessageHub

from test_jetson_images import JPEG, REAL_NAMES, FakeJetson

DOWNLOAD = "X-JETSON-DOWNLOAD-REQ"
STATUS = "X-JETSON-DOWNLOAD-STATUS-REQ"
SAVED_LIST = "X-JETSON-SAVED-LIST-REQ"
PROGRESS = "X-JETSON-DOWNLOAD-PROGRESS"

TERMINAL = ("completed", "completed_with_errors", "failed")
PROGRESS_FIELDS = {
    "type",
    "uavId",
    "status",
    "filename",
    "imageStatus",
    "completed",
    "total",
    "downloaded",
    "skipped",
    "failed",
    "error",
    "updatedAt",
}

log = logging.getLogger("test_jetson_images_ext")


def jetson_url(uav_id):
    return f"http://jetson{uav_id}.test:8000"


class Network:
    """Mocked network of Jetsons, addressed as in `jetson_url`. Requests can be
    held back until the test releases them."""

    def __init__(self, **jetsons):
        self.jetsons = {f"jetson{uav_id[1:]}.test": j for uav_id, j in jetsons.items()}
        self.holds = {}
        self.requests = 0

    def hold(self, suffix):
        """Blocks each request whose path ends with ``suffix``."""
        return self.holds.setdefault(suffix, trio.Event())

    async def handle(self, request):
        self.requests += 1
        path = request.url.raw_path.decode()
        for suffix, event in self.holds.items():
            if path.endswith(suffix):
                await event.wait()
        return await self.jetsons[request.url.host]._handle(request)


class Harness:
    def __init__(self, hub, root, nursery):
        self.hub = hub
        self.root = root
        self.nursery = nursery
        self.sent = []
        self.client = http_server.quart_app.test_client()
        self._ids = count()

    async def _pump(self):
        async for request in self.hub._queue_rx:
            self.sent.append(request)

    async def request(self, body, sender=None):
        """Sends a raw message through the hub and returns the body of the reply."""
        message_id = f"msg-{next(self._ids)}"
        sender = sender or SimpleNamespace(id="gcs")
        handled = await self.hub.handle_incoming_message(
            {"$fw.version": "1.0", "id": message_id, "body": body}, sender
        )
        assert handled

        def reply():
            for item in self.sent:
                if item.in_response_to is not None:
                    if item.in_response_to.id == message_id:
                        return item
            return None

        await wait_until(reply)
        assert reply().to is sender
        return reply().message.body

    def progress(self, uav_id=None):
        """The bodies of the progress broadcasts sent so far."""
        return [
            r.message.body
            for r in self.sent
            if r.to is None
            and r.message.body["type"] == PROGRESS
            and uav_id in (None, r.message.body["uavId"])
        ]

    async def finished(self, uav_id):
        def done():
            updates = self.progress(uav_id)
            return updates and updates[-1]["status"] in TERMINAL

        await wait_until(done)
        return self.progress(uav_id)[-1]

    def saved(self, uav_id):
        directory = self.root / uav_id
        return sorted(p.name for p in directory.iterdir()) if directory.exists() else []


async def wait_until(predicate, timeout=10):
    with trio.fail_after(timeout):
        while not predicate():
            await trio.sleep(0.002)


@asynccontextmanager
async def running(tmp_path, monkeypatch, network=None, uav_ids=(), **config):
    """Runs the extension with the given mocked network, until the block ends."""
    network = network or Network()
    transport = httpx.MockTransport(network.handle)
    monkeypatch.setattr(
        ext, "download_uav_images", partial(download_uav_images, transport=transport)
    )

    root = tmp_path / "images"
    config.setdefault("jetsons", {uav_id: jetson_url(uav_id) for uav_id in uav_ids})
    config.setdefault("image_dir", str(root))

    hub = MessageHub()
    http_server.load(SimpleNamespace(extension_manager=None), {"port": 1})
    app = SimpleNamespace(
        message_hub=hub, import_api=lambda name: SimpleNamespace(**http_server.exports)
    )

    try:
        async with trio.open_nursery() as nursery:
            harness = Harness(hub, root, nursery)
            nursery.start_soon(harness._pump)
            nursery.start_soon(ext.run, app, config, log)
            await wait_until(lambda: hub._handlers_by_type.get(DOWNLOAD))
            yield harness
            nursery.cancel_scope.cancel()
    finally:
        http_server.unload(None)


def save(root, uav_id, name, data=JPEG):
    directory = root / uav_id
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_bytes(data)
    return path


# Extension registration


def test_extension_manager_finds_the_extension():
    manager = ExtensionManager("flockwave.server.ext")
    manager.rescan()

    assert manager.exists("jetson_images")
    assert manager.get_dependencies_of_extension("jetson_images") == {"http_server"}
    assert "jetsons" in manager.get_configuration_schema("jetson_images")["properties"]


def test_jetson_mapping_is_empty_by_default():
    assert EXTENSIONS["jetson_images"] == {"jetsons": {}}
    assert ext.schema["properties"]["jetsons"]["default"] == {}


async def test_handlers_and_route_exist_only_while_running(tmp_path, monkeypatch):
    async with running(tmp_path, monkeypatch) as h:
        for message_type in (DOWNLOAD, STATUS, SAVED_LIST):
            assert h.hub._handlers_by_type[message_type]
        rules = [rule.rule for rule in http_server.quart_app.url_map.iter_rules()]
        assert "/jetson_images/<uav_id>/<filename>" in rules

    for message_type in (DOWNLOAD, STATUS, SAVED_LIST):
        assert not h.hub._handlers_by_type[message_type]


async def test_route_can_be_configured(tmp_path, monkeypatch):
    async with running(tmp_path, monkeypatch, route="/images/") as h:
        save(h.root, "07", "a.jpg")
        response = await h.client.get("/images/07/a.jpg")
        assert response.status_code == 200
        reply = await h.request({"type": SAVED_LIST})
        assert reply["images"]["07"][0]["url"] == "/images/07/a.jpg"


# Download request


async def test_download_is_acknowledged_before_it_runs(tmp_path, monkeypatch):
    network = Network(u07=FakeJetson({"a.jpg": JPEG}))
    release = network.hold("/get_image_list")
    async with running(tmp_path, monkeypatch, network, ["07"]) as h:
        reply = await h.request({"type": DOWNLOAD, "ids": ["07"]})

        assert reply == {
            "type": "X-JETSON-DOWNLOAD-RESP",
            "started": ["07"],
            "alreadyRunning": [],
            "rejected": {},
        }
        assert h.saved("07") == []

        release.set()
        await h.finished("07")


async def test_slow_jetson_does_not_block_other_messages(tmp_path, monkeypatch):
    network = Network(u07=FakeJetson({"a.jpg": JPEG}))
    release = network.hold("/get_image_list")
    async with running(tmp_path, monkeypatch, network, ["07"]) as h:
        await h.request({"type": DOWNLOAD, "ids": ["07"]})

        status = await h.request({"type": STATUS})
        saved = await h.request({"type": SAVED_LIST})

        assert status["downloads"]["07"]["status"] == "listing"
        assert saved["images"] == {}
        release.set()
        await h.finished("07")


async def test_download_runs_in_the_background(tmp_path, monkeypatch):
    names = REAL_NAMES[:3]
    network = Network(u07=FakeJetson({name: JPEG for name in names}))
    async with running(tmp_path, monkeypatch, network, ["07"]) as h:
        await h.request({"type": DOWNLOAD, "ids": ["07"]})
        final = await h.finished("07")

        assert h.saved("07") == sorted(names)
        assert (h.root / "07" / names[0]).read_bytes() == JPEG
        assert final["status"] == "completed"
        assert final["downloaded"] == 3


async def test_second_request_for_a_running_uav_starts_nothing(tmp_path, monkeypatch):
    jetson = FakeJetson({"a.jpg": JPEG})
    network = Network(u07=jetson)
    release = network.hold("/get_image_list")
    async with running(tmp_path, monkeypatch, network, ["07"]) as h:
        first = await h.request({"type": DOWNLOAD, "ids": ["07", "07"]})
        second = await h.request({"type": DOWNLOAD, "ids": ["07"]})

        assert first["started"] == ["07"]
        assert second["started"] == []
        assert second["alreadyRunning"] == ["07"]

        release.set()
        await h.finished("07")
        assert jetson.image_requests == ["a.jpg"]
        assert network.requests == 2  # one image list and one image


async def test_uav_can_download_again_after_finishing(tmp_path, monkeypatch):
    jetson = FakeJetson({"a.jpg": JPEG})
    network = Network(u07=jetson)
    async with running(tmp_path, monkeypatch, network, ["07"]) as h:
        await h.request({"type": DOWNLOAD, "ids": ["07"]})
        await h.finished("07")
        h.sent.clear()

        reply = await h.request({"type": DOWNLOAD, "ids": ["07"]})
        final = await h.finished("07")

        assert reply["started"] == ["07"]
        assert final["skipped"] == 1
        assert jetson.image_requests == ["a.jpg"]


@pytest.mark.parametrize("uav_id", ["..", "a/b", "a\\b", "a:b", "CON", "x" * 33, ""])
async def test_invalid_uav_id_is_rejected(tmp_path, monkeypatch, uav_id):
    network = Network()
    async with running(tmp_path, monkeypatch, network, ["07"]) as h:
        reply = await h.request({"type": DOWNLOAD, "ids": [uav_id]})

        assert reply["started"] == []
        assert reply["rejected"][uav_id]["code"] == "invalid_uav_id"
        assert (await h.request({"type": STATUS}))["downloads"] == {}
        assert network.requests == 0
        assert not h.root.exists()


async def test_empty_mapping_rejects_every_uav(tmp_path, monkeypatch):
    async with running(tmp_path, monkeypatch) as h:
        reply = await h.request({"type": DOWNLOAD, "ids": ["01", "05"]})

        assert reply["started"] == []
        assert {r["code"] for r in reply["rejected"].values()} == {"not_configured"}


async def test_id_must_match_the_configuration_exactly(tmp_path, monkeypatch):
    async with running(tmp_path, monkeypatch, uav_ids=["01"]) as h:
        reply = await h.request({"type": DOWNLOAD, "ids": ["1", "001"]})

        assert sorted(reply["rejected"]) == ["001", "1"]


async def test_valid_ids_still_start_next_to_a_rejected_one(tmp_path, monkeypatch):
    network = Network(u07=FakeJetson({"a.jpg": JPEG}))
    async with running(tmp_path, monkeypatch, network, ["07"]) as h:
        reply = await h.request({"type": DOWNLOAD, "ids": ["07", "99"]})

        assert reply["started"] == ["07"]
        assert list(reply["rejected"]) == ["99"]
        await h.finished("07")


@pytest.mark.parametrize("ids", [None, [], "07", [7], {"07": True}])
async def test_malformed_request_gets_a_negative_ack(tmp_path, monkeypatch, ids):
    async with running(tmp_path, monkeypatch, uav_ids=["07"]) as h:
        body = {"type": DOWNLOAD}
        if ids is not None:
            body["ids"] = ids
        reply = await h.request(body)

        assert reply["type"] == "ACK-NAK"
        assert "ids" in reply["reason"]


# Progress notifications


async def test_progress_sequence_of_a_successful_download(tmp_path, monkeypatch):
    network = Network(u07=FakeJetson({"a.jpg": JPEG, "b.jpg": JPEG}))
    async with running(tmp_path, monkeypatch, network, ["07"]) as h:
        await h.request({"type": DOWNLOAD, "ids": ["07"]})
        await h.finished("07")

        updates = h.progress("07")
        assert all(set(update) == PROGRESS_FIELDS for update in updates)
        assert [
            (u["status"], u["filename"], u["imageStatus"], u["completed"], u["total"])
            for u in updates
        ] == [
            ("listing", None, None, 0, 0),
            ("downloading", None, None, 0, 2),
            ("downloading", "a.jpg", "downloaded", 1, 2),
            ("downloading", "b.jpg", "downloaded", 2, 2),
            ("completed", None, None, 2, 2),
        ]
        assert updates[-1]["uavId"] == "07"
        assert updates[-1]["error"] is None


async def test_progress_counts_skipped_images(tmp_path, monkeypatch):
    network = Network(u07=FakeJetson({"a.jpg": JPEG, "b.jpg": JPEG}))
    async with running(tmp_path, monkeypatch, network, ["07"]) as h:
        save(h.root, "07", "a.jpg")
        await h.request({"type": DOWNLOAD, "ids": ["07"]})
        final = await h.finished("07")

        assert h.progress("07")[2]["imageStatus"] == "skipped"
        assert (final["skipped"], final["downloaded"], final["completed"]) == (1, 1, 2)


async def test_progress_reports_the_error_of_a_failed_image(tmp_path, monkeypatch):
    jetson = FakeJetson({"a.jpg": JPEG}, image_list=["missing.jpg", "a.jpg"])
    network = Network(u07=jetson)
    async with running(tmp_path, monkeypatch, network, ["07"]) as h:
        await h.request({"type": DOWNLOAD, "ids": ["07"]})
        final = await h.finished("07")

        failure = h.progress("07")[2]
        assert failure["filename"] == "missing.jpg"
        assert failure["imageStatus"] == "failed"
        assert failure["error"]["code"] == "not_found"
        assert failure["error"]["filename"] == "missing.jpg"
        assert failure["error"]["message"]

        assert final["status"] == "completed_with_errors"
        assert (final["failed"], final["downloaded"]) == (1, 1)
        assert final["error"]["code"] == "not_found"
        assert h.saved("07") == ["a.jpg"]


async def test_failing_broadcast_does_not_stop_the_download(tmp_path, monkeypatch):
    network = Network(u07=FakeJetson({"a.jpg": JPEG, "b.jpg": JPEG}))
    async with running(tmp_path, monkeypatch, network, ["07"]) as h:

        async def broken_broadcast(message):
            raise RuntimeError("broadcast failed")

        monkeypatch.setattr(h.hub, "broadcast_message", broken_broadcast)
        await h.request({"type": DOWNLOAD, "ids": ["07"]})

        await wait_until(lambda: ext._manager.snapshot()["07"]["status"] in TERMINAL)
        assert h.saved("07") == ["a.jpg", "b.jpg"]
        assert ext._manager.snapshot()["07"]["status"] == "completed"
        assert ext._manager.snapshot()["07"]["completed"] == 2


async def test_failing_progress_update_does_not_stop_the_download(tmp_path, monkeypatch):
    network = Network(u07=FakeJetson({"a.jpg": JPEG, "b.jpg": JPEG}))
    async with running(tmp_path, monkeypatch, network, ["07"]) as h:

        def broken_record(self, batch, result):
            raise RuntimeError("record failed")

        monkeypatch.setattr(ext.DownloadProgress, "record", broken_record)
        await h.request({"type": DOWNLOAD, "ids": ["07"]})
        await h.finished("07")

        assert h.saved("07") == ["a.jpg", "b.jpg"]


async def test_unexpected_error_is_reported_and_extension_survives(tmp_path, monkeypatch):
    async with running(tmp_path, monkeypatch, uav_ids=["07"]) as h:

        async def crash(*args, **kwds):
            raise RuntimeError("boom")

        monkeypatch.setattr(ext, "download_uav_images", crash)
        await h.request({"type": DOWNLOAD, "ids": ["07"]})
        final = await h.finished("07")

        assert final["status"] == "failed"
        assert final["error"]["code"] == "internal_error"
        assert "boom" in final["error"]["message"]
        assert (await h.request({"type": STATUS}))["downloads"]["07"] == {
            key: value for key, value in final.items() if key != "type"
        }


# Jetson offline


async def test_offline_jetson_fails_the_batch(tmp_path, monkeypatch):
    jetson = FakeJetson(image_list=httpx.ConnectError("no route"))
    async with running(tmp_path, monkeypatch, Network(u07=jetson), ["07"]) as h:
        reply = await h.request({"type": DOWNLOAD, "ids": ["07"]})
        final = await h.finished("07")

        assert reply["started"] == ["07"]
        assert final["status"] == "failed"
        assert final["error"]["code"] == "jetson_offline"
        assert final["error"]["message"]
        assert h.saved("07") == []


@pytest.mark.parametrize(
    "error",
    [
        httpx.ConnectError("gone"),
        httpx.ConnectTimeout("gone"),
        httpx.ReadTimeout("gone"),
        httpx.RemoteProtocolError("gone"),
    ],
    ids=lambda error: type(error).__name__,
)
async def test_download_stops_after_consecutive_offline_errors(
    tmp_path, monkeypatch, error
):
    jetson = FakeJetson({f"{i}.jpg": error for i in range(6)})
    async with running(tmp_path, monkeypatch, Network(u07=jetson), ["07"]) as h:
        await h.request({"type": DOWNLOAD, "ids": ["07"]})
        final = await h.finished("07")

        assert len(jetson.image_requests) == 3
        assert final["status"] == "failed"
        assert (final["completed"], final["failed"], final["total"]) == (3, 3, 6)
        assert final["error"]["code"] == "jetson_offline"
        assert "3 consecutive" in final["error"]["message"]
        assert h.saved("07") == []


async def test_offline_limit_can_be_configured(tmp_path, monkeypatch):
    jetson = FakeJetson({f"{i}.jpg": httpx.ConnectError("gone") for i in range(4)})
    async with running(
        tmp_path,
        monkeypatch,
        Network(u07=jetson),
        ["07"],
        max_consecutive_offline_errors=1,
    ) as h:
        await h.request({"type": DOWNLOAD, "ids": ["07"]})
        await h.finished("07")

        assert len(jetson.image_requests) == 1


async def test_saved_image_resets_the_offline_count(tmp_path, monkeypatch):
    gone = httpx.ConnectError("gone")
    images = {"a.jpg": gone, "b.jpg": gone, "c.jpg": JPEG, "d.jpg": gone, "e.jpg": gone}
    jetson = FakeJetson(images)
    async with running(tmp_path, monkeypatch, Network(u07=jetson), ["07"]) as h:
        await h.request({"type": DOWNLOAD, "ids": ["07"]})
        final = await h.finished("07")

        assert len(jetson.image_requests) == 5
        assert final["status"] == "completed_with_errors"
        assert h.saved("07") == ["c.jpg"]


async def test_skipped_image_does_not_reset_the_offline_count(tmp_path, monkeypatch):
    gone = httpx.ConnectError("gone")
    images = {"a.jpg": gone, "b.jpg": JPEG, "c.jpg": gone, "d.jpg": gone, "e.jpg": JPEG}
    jetson = FakeJetson(images)
    async with running(tmp_path, monkeypatch, Network(u07=jetson), ["07"]) as h:
        save(h.root, "07", "b.jpg")
        await h.request({"type": DOWNLOAD, "ids": ["07"]})
        final = await h.finished("07")

        assert jetson.image_requests == ["a.jpg", "c.jpg", "d.jpg"]
        assert final["status"] == "failed"
        assert h.saved("07") == ["b.jpg"]


async def test_image_errors_of_a_reachable_jetson_do_not_stop_it(tmp_path, monkeypatch):
    names = [f"{i}.jpg" for i in range(5)]
    jetson = FakeJetson(image_list=names)  # answers 404 for each image
    async with running(tmp_path, monkeypatch, Network(u07=jetson), ["07"]) as h:
        await h.request({"type": DOWNLOAD, "ids": ["07"]})
        final = await h.finished("07")

        assert len(jetson.image_requests) == 5
        assert final["status"] == "completed_with_errors"


async def test_download_can_be_retried_after_giving_up(tmp_path, monkeypatch):
    gone = httpx.ConnectError("gone")
    jetson = FakeJetson({f"{i}.jpg": gone for i in range(4)})
    async with running(tmp_path, monkeypatch, Network(u07=jetson), ["07"]) as h:
        await h.request({"type": DOWNLOAD, "ids": ["07"]})
        await h.finished("07")
        h.sent.clear()

        jetson.images = {f"{i}.jpg": JPEG for i in range(4)}
        reply = await h.request({"type": DOWNLOAD, "ids": ["07"]})
        final = await h.finished("07")

        assert reply["started"] == ["07"]
        assert final["status"] == "completed"
        assert len(h.saved("07")) == 4


# Multiple UAVs


async def test_uavs_download_at_the_same_time(tmp_path, monkeypatch):
    network = Network(
        u07=FakeJetson({"slow.jpg": JPEG}), u08=FakeJetson({"fast.jpg": JPEG})
    )
    release = network.hold("slow.jpg")
    async with running(tmp_path, monkeypatch, network, ["07", "08"]) as h:
        reply = await h.request({"type": DOWNLOAD, "ids": ["07", "08"]})
        assert reply["started"] == ["07", "08"]

        # 08 finishes while 07 is still stuck in the middle of its transfer
        assert (await h.finished("08"))["status"] == "completed"
        assert h.progress("07")[-1]["status"] == "downloading"

        release.set()
        assert (await h.finished("07"))["status"] == "completed"
        assert h.saved("07") == ["slow.jpg"]
        assert h.saved("08") == ["fast.jpg"]


async def test_offline_uav_does_not_affect_the_others(tmp_path, monkeypatch):
    network = Network(
        u07=FakeJetson(image_list=httpx.ConnectError("gone")),
        u08=FakeJetson({"a.jpg": JPEG}),
    )
    async with running(tmp_path, monkeypatch, network, ["07", "08"]) as h:
        await h.request({"type": DOWNLOAD, "ids": ["07", "08"]})

        assert (await h.finished("07"))["status"] == "failed"
        assert (await h.finished("08"))["status"] == "completed"


async def test_running_uav_does_not_stop_another_from_starting(tmp_path, monkeypatch):
    network = Network(
        u07=FakeJetson({"slow.jpg": JPEG}), u08=FakeJetson({"a.jpg": JPEG})
    )
    release = network.hold("slow.jpg")
    async with running(tmp_path, monkeypatch, network, ["07", "08"]) as h:
        await h.request({"type": DOWNLOAD, "ids": ["07"]})
        reply = await h.request({"type": DOWNLOAD, "ids": ["07", "08"]})

        assert reply["started"] == ["08"]
        assert reply["alreadyRunning"] == ["07"]
        release.set()
        await h.finished("07")
        await h.finished("08")


# Reconnection and progress retrieval


async def test_reconnecting_client_gets_the_running_progress(tmp_path, monkeypatch):
    network = Network(u07=FakeJetson({"a.jpg": JPEG, "b.jpg": JPEG}))
    release = network.hold("b.jpg")
    async with running(tmp_path, monkeypatch, network, ["07"]) as h:
        await h.request({"type": DOWNLOAD, "ids": ["07"]})
        await wait_until(
            lambda: h.progress("07") and h.progress("07")[-1]["completed"] == 1
        )

        reconnected = SimpleNamespace(id="gcs-after-reconnect")
        reply = await h.request({"type": STATUS}, sender=reconnected)

        assert reply["type"] == "X-JETSON-DOWNLOAD-STATUS-RESP"
        latest = dict(h.progress("07")[-1])
        del latest["type"]
        assert reply["downloads"] == {"07": latest}
        assert reply["downloads"]["07"]["status"] == "downloading"
        assert reply["downloads"]["07"]["total"] == 2

        release.set()
        await h.finished("07")


async def test_result_stays_available_after_the_download(tmp_path, monkeypatch):
    jetson = FakeJetson({"a.jpg": JPEG}, image_list=["a.jpg", "missing.jpg"])
    async with running(tmp_path, monkeypatch, Network(u07=jetson), ["07"]) as h:
        await h.request({"type": DOWNLOAD, "ids": ["07"]})
        await h.finished("07")

        reply = await h.request({"type": STATUS}, sender=SimpleNamespace(id="later"))

        state = reply["downloads"]["07"]
        assert state["status"] == "completed_with_errors"
        assert (state["completed"], state["total"]) == (2, 2)
        assert state["error"]["filename"] == "missing.jpg"


async def test_status_is_empty_without_any_download(tmp_path, monkeypatch):
    async with running(tmp_path, monkeypatch, uav_ids=["07"]) as h:
        reply = await h.request({"type": STATUS})
        assert reply["downloads"] == {}


async def test_status_covers_every_uav(tmp_path, monkeypatch):
    network = Network(u07=FakeJetson({"a.jpg": JPEG}), u08=FakeJetson({"b.jpg": JPEG}))
    async with running(tmp_path, monkeypatch, network, ["07", "08"]) as h:
        await h.request({"type": DOWNLOAD, "ids": ["07", "08"]})
        await h.finished("07")
        await h.finished("08")

        reply = await h.request({"type": STATUS})
        assert sorted(reply["downloads"]) == ["07", "08"]


# Saved image list


async def test_saved_list_is_grouped_by_uav(tmp_path, monkeypatch):
    async with running(tmp_path, monkeypatch) as h:
        save(h.root, "07", "b.jpg")
        save(h.root, "07", "a.JPEG", b"\xff\xd8\xffx\xff\xd9")
        path = save(h.root, "08", REAL_NAMES[0])

        reply = await h.request({"type": SAVED_LIST})

        assert reply["type"] == "X-JETSON-SAVED-LIST-RESP"
        assert sorted(reply["images"]) == ["07", "08"]
        assert [i["filename"] for i in reply["images"]["07"]] == ["a.JPEG", "b.jpg"]
        image = reply["images"]["08"][0]
        assert image["filename"] == REAL_NAMES[0]
        assert image["size"] == len(JPEG)
        assert image["modified"] == int(path.stat().st_mtime * 1000)
        assert image["url"] == f"/jetson_images/08/{REAL_NAMES[0]}"


async def test_saved_list_ignores_everything_but_images(tmp_path, monkeypatch):
    async with running(tmp_path, monkeypatch) as h:
        save(h.root, "07", "good.jpg")
        save(h.root, "07", "0123456789abcdef.part")
        save(h.root, "07", "notes.txt")
        save(h.root, "07", ".hidden.jpg")
        save(h.root, "07", "empty.jpg", b"")
        (h.root / "07" / "folder.jpg").mkdir()
        (h.root / "stray.jpg").write_bytes(JPEG)
        save(h.root, ".hidden", "a.jpg")
        (h.root / "no_images").mkdir()

        reply = await h.request({"type": SAVED_LIST})

        assert list(reply["images"]) == ["07"]
        assert [i["filename"] for i in reply["images"]["07"]] == ["good.jpg"]


async def test_saved_list_works_while_the_jetson_is_disconnected(tmp_path, monkeypatch):
    jetson = FakeJetson(image_list=httpx.ConnectError("gone"))
    network = Network(u07=jetson)
    async with running(tmp_path, monkeypatch, network, ["07"]) as h:
        save(h.root, "07", "a.jpg")

        reply = await h.request({"type": SAVED_LIST})

        assert [i["filename"] for i in reply["images"]["07"]] == ["a.jpg"]
        assert network.requests == 0


async def test_saved_list_is_empty_without_an_image_folder(tmp_path, monkeypatch):
    async with running(tmp_path, monkeypatch) as h:
        assert not h.root.exists()
        assert (await h.request({"type": SAVED_LIST}))["images"] == {}


async def test_saved_list_rejects_an_unreadable_image_folder(tmp_path, monkeypatch):
    async with running(tmp_path, monkeypatch) as h:
        h.root.write_bytes(b"this is a file, not a folder")

        reply = await h.request({"type": SAVED_LIST})

        assert reply["type"] == "ACK-NAK"


async def test_saved_list_url_serves_the_image(tmp_path, monkeypatch):
    async with running(tmp_path, monkeypatch) as h:
        save(h.root, "07", "x y-1.jpg")
        reply = await h.request({"type": SAVED_LIST})

        url = reply["images"]["07"][0]["url"]
        assert url == "/jetson_images/07/x%20y-1.jpg"
        response = await h.client.get(url)
        assert response.status_code == 200
        assert await response.get_data() == JPEG


# HTTP image serving


async def test_serves_a_saved_image(tmp_path, monkeypatch):
    async with running(tmp_path, monkeypatch) as h:
        save(h.root, "07", "a.jpg")

        response = await h.client.get("/jetson_images/07/a.jpg")

        assert response.status_code == 200
        assert await response.get_data() == JPEG
        assert response.content_type == "image/jpeg"
        assert int(response.headers["Content-Length"]) == len(JPEG)
        assert "max-age=86400" in response.headers["Cache-Control"]
        assert response.headers["ETag"]
        assert response.headers["Last-Modified"]
        assert response.headers["X-Content-Type-Options"] == "nosniff"


@pytest.mark.parametrize("name", REAL_NAMES)
async def test_serves_long_filenames(tmp_path, monkeypatch, name):
    async with running(tmp_path, monkeypatch) as h:
        save(h.root, "07", name)

        response = await h.client.get(f"/jetson_images/07/{name}")

        assert response.status_code == 200
        assert await response.get_data() == JPEG


async def test_serves_a_filename_of_the_maximum_length(tmp_path, monkeypatch):
    name = "x" * 196 + ".jpg"
    async with running(tmp_path, monkeypatch) as h:
        try:
            save(h.root, "07", name)
        except OSError:
            pytest.skip("the temporary folder is too deep for this name")

        response = await h.client.get(f"/jetson_images/07/{name}")

        assert response.status_code == 200


async def test_unchanged_image_is_not_sent_again(tmp_path, monkeypatch):
    async with running(tmp_path, monkeypatch) as h:
        save(h.root, "07", "a.jpg")
        first = await h.client.get("/jetson_images/07/a.jpg")

        second = await h.client.get(
            "/jetson_images/07/a.jpg", headers={"If-None-Match": first.headers["ETag"]}
        )

        assert second.status_code == 304
        assert await second.get_data() == b""


async def test_missing_image_is_not_found(tmp_path, monkeypatch):
    async with running(tmp_path, monkeypatch) as h:
        save(h.root, "07", "a.jpg")
        response = await h.client.get("/jetson_images/07/other.jpg")
        assert response.status_code == 404


async def test_missing_uav_folder_is_not_found(tmp_path, monkeypatch):
    async with running(tmp_path, monkeypatch) as h:
        response = await h.client.get("/jetson_images/99/a.jpg")
        assert response.status_code == 404


async def test_empty_file_is_not_served(tmp_path, monkeypatch):
    async with running(tmp_path, monkeypatch) as h:
        save(h.root, "07", "empty.jpg", b"")
        response = await h.client.get("/jetson_images/07/empty.jpg")
        assert response.status_code == 404


async def test_folder_is_not_served_as_an_image(tmp_path, monkeypatch):
    async with running(tmp_path, monkeypatch) as h:
        (h.root / "07" / "folder.jpg").mkdir(parents=True)
        response = await h.client.get("/jetson_images/07/folder.jpg")
        assert response.status_code == 404


@pytest.mark.parametrize("uav_id", ["a:b", "CON", "x" * 33, ".hidden", "a b"])
async def test_invalid_uav_id_in_url_is_bad_request(tmp_path, monkeypatch, uav_id):
    async with running(tmp_path, monkeypatch) as h:
        response = await h.client.get(f"/jetson_images/{uav_id}/a.jpg")
        assert response.status_code == 400


@pytest.mark.parametrize(
    "name", ["a.png", "a.jpg.txt", ".hidden.jpg", "a.jpg:stream", "CON.jpg", "x" * 200 + ".jpg"]
)
async def test_invalid_filename_in_url_is_bad_request(tmp_path, monkeypatch, name):
    async with running(tmp_path, monkeypatch) as h:
        save(h.root, "07", "a.jpg")
        response = await h.client.get(f"/jetson_images/07/{name}")
        assert response.status_code == 400


async def test_part_file_is_not_served(tmp_path, monkeypatch):
    async with running(tmp_path, monkeypatch) as h:
        save(h.root, "07", "0123456789abcdef.part")
        response = await h.client.get("/jetson_images/07/0123456789abcdef.part")
        assert response.status_code == 400


async def _raw_get(port, target):
    with trio.fail_after(10):
        stream = await trio.open_tcp_stream("127.0.0.1", port)
        async with stream:
            await stream.send_all(
                f"GET {target} HTTP/1.1\r\nHost: t\r\nConnection: close\r\n\r\n".encode()
            )
            # Reads as much as Content-Length says, like a browser: Hypercorn may
            # keep the connection open for a while after the response.
            data = b""
            while not _is_complete_response(data):
                chunk = await stream.receive_some()
                if not chunk:
                    break
                data += chunk
    return int(data.split(b" ", 2)[1]), data


def _is_complete_response(data):
    head, separator, body = data.partition(b"\r\n\r\n")
    if not separator:
        return False
    match = re.search(rb"content-length: *(\d+)", head, re.IGNORECASE)
    return match is not None and len(body) >= int(match[1])


async def _start_real_server(h):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    config = HyperConfig()
    config.bind = [f"127.0.0.1:{port}"]
    h.nursery.start_soon(serve, http_server.exports["asgi_app"], config)

    with trio.fail_after(10):
        while True:
            try:
                await (await trio.open_tcp_stream("127.0.0.1", port)).aclose()
                return port
            except OSError:
                await trio.sleep(0.01)


async def test_path_traversal_over_a_real_socket(tmp_path, monkeypatch):
    secret = b"\xff\xd8\xff" + b"TOP-SECRET" + b"\xff\xd9"
    async with running(tmp_path, monkeypatch) as h:
        save(h.root, "07", "a.jpg")
        (tmp_path / "secret.jpg").write_bytes(secret)
        (h.root / "secret.jpg").write_bytes(secret)
        port = await _start_real_server(h)

        # The control proves that this path really reaches the route
        status, data = await _raw_get(port, "/jetson_images/07/a.jpg")
        assert status == 200
        assert JPEG in data

        for target in (
            "/jetson_images/07/../secret.jpg",
            "/jetson_images/07/../../secret.jpg",
            "/jetson_images/../secret.jpg",
            "/jetson_images/07/..%2Fsecret.jpg",
            "/jetson_images/07/..%2F..%2Fsecret.jpg",
            "/jetson_images/07/%2e%2e%2f%2e%2e%2fsecret.jpg",
            "/jetson_images/07/..%5Csecret.jpg",
            "/jetson_images/07/..%5C..%5Csecret.jpg",
            "/jetson_images/07/....%2F%2F..%2F%2Fsecret.jpg",
            "/jetson_images/%2e%2e/secret.jpg",
            "/jetson_images/..%5C/secret.jpg",
            "/jetson_images/07/C:%5Csecret.jpg",
            "/jetson_images/07/a.jpg%00.jpg",
            "/jetson_images/07/a.jpg:secret.jpg",
        ):
            status, data = await _raw_get(port, target)
            assert status in (400, 404), target
            assert b"TOP-SECRET" not in data, target


async def test_symlink_out_of_the_image_folder_is_not_served(tmp_path, monkeypatch):
    outside = tmp_path / "outside.jpg"
    outside.write_bytes(JPEG)
    async with running(tmp_path, monkeypatch) as h:
        (h.root / "07").mkdir(parents=True)
        try:
            os.symlink(outside, h.root / "07" / "link.jpg")
        except (OSError, NotImplementedError):
            pytest.skip("creating symbolic links is not allowed here")

        response = await h.client.get("/jetson_images/07/link.jpg")
        assert response.status_code == 404

        reply = await h.request({"type": SAVED_LIST})
        assert reply["images"] == {}


@pytest.mark.skipif(sys.platform != "win32", reason="junctions exist only on Windows")
async def test_junction_out_of_the_image_folder_is_not_served(tmp_path, monkeypatch):
    import _winapi

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "a.jpg").write_bytes(JPEG)
    async with running(tmp_path, monkeypatch) as h:
        h.root.mkdir()
        _winapi.CreateJunction(str(outside), str(h.root / "07"))
        assert (h.root / "07" / "a.jpg").read_bytes() == JPEG  # the link really works

        response = await h.client.get("/jetson_images/07/a.jpg")
        assert response.status_code == 404

        reply = await h.request({"type": SAVED_LIST})
        assert reply["images"] == {}


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH"])
async def test_only_reading_is_allowed(tmp_path, monkeypatch, method):
    async with running(tmp_path, monkeypatch) as h:
        path = save(h.root, "07", "a.jpg")

        response = await h.client.open("/jetson_images/07/a.jpg", method=method)

        assert response.status_code == 405
        assert path.read_bytes() == JPEG


async def test_serving_does_not_touch_the_stored_image(tmp_path, monkeypatch):
    async with running(tmp_path, monkeypatch) as h:
        path = save(h.root, "07", "a.jpg")
        before = path.stat().st_mtime_ns

        await h.client.get("/jetson_images/07/a.jpg")
        await h.request({"type": SAVED_LIST})

        assert path.read_bytes() == JPEG
        assert path.stat().st_mtime_ns == before
        assert h.saved("07") == ["a.jpg"]


async def test_route_reports_an_unloaded_extension(tmp_path, monkeypatch):
    async with running(tmp_path, monkeypatch) as h:
        save(h.root, "07", "a.jpg")

    response = await h.client.get("/jetson_images/07/a.jpg")
    assert response.status_code == 503
