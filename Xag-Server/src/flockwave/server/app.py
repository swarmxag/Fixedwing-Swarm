"""Application object for the Skybrush server."""

from appdirs import AppDirs
from collections import defaultdict
from inspect import isawaitable, isasyncgen
from os import environ
import re
from trio import BrokenResourceError, move_on_after, sleep, open_nursery
from typing import (
    Any,
    Iterable,
    Optional,
    Sequence,
    Union,
)
from .latlon2xy import geoToCart, write_to_csv
from flockwave.app_framework import DaemonApp
from flockwave.app_framework.configurator import AppConfigurator, Configuration
from flockwave.connections.base import ConnectionState
from flockwave.gps.vectors import GPSCoordinate
from flockwave.server.ports import set_base_port
from flockwave.server.utils import divide_by, rename_keys
from flockwave.server.utils.packaging import is_packaged
from flockwave.server.utils.system_time import (
    can_set_system_time_detailed_async,
    get_system_time_msec,
    set_system_time_msec_async,
)
from .errors import NotSupportedError
from .logger import log
from .message_hub import (
    BatchMessageRateLimiter,
    ConnectionStatusMessageRateLimiter,
    MessageHub,
    RateLimiters,
    UAVMessageRateLimiter,
    SDALMessageRateLimiter,
)
from .commands import CommandExecutionManager, CommandExecutionStatus
from .message_handlers import MessageBodyTransformationSpec, transform_message_body
from .model.client import Client
from .model.devices import DeviceTree, DeviceTreeSubscriptionManager
from .model.errors import ClientNotSubscribedError, NoSuchPathError
from .model.log import LogMessage, Severity
from .model.messages import FlockwaveMessage, FlockwaveNotification, FlockwaveResponse
from .model.object import ModelObject
from .model.transport import TransportOptions
from .model.uav import is_uav, UAV, UAVDriver
from .model.world import World
from .registries import (
    ChannelTypeRegistry,
    ClientRegistry,
    ConnectionRegistry,
    ConnectionRegistryEntry,
    ObjectRegistry,
    UAVDriverRegistry,
    find_in_registry,
)
from .version import __version__ as server_version
from .swarm import *
from .swarm_link import ROUTER as SWARM_ROUTER, collect_failures
from . import autogoal_radius, fence_guard, height_guard
import copy
from flockwave.server.ext.mavlink.automission import AutoMissionManager
from flockwave.server.ext.mavlink.enums import MAVCommand
from typing import List

__all__ = ("app",)

PACKAGE_NAME = __name__.rpartition(".")[0]

#: Table that describes the handlers of several UAV-related command requests
UAV_COMMAND_HANDLERS: dict[str, tuple[str, MessageBodyTransformationSpec]] = {
    "LOG-DATA": ("get_log", rename_keys({"logId": "log_id"})),
    "LOG-INF": ("get_log_list", None),
    "OBJ-CMD": ("send_command", None),
    "PRM-GET": ("get_parameter", None),
    "PRM-SET": ("set_parameter", None),
    "UAV-CALIB": ("calibrate_component", None),
    "UAV-FLY": (
        "send_fly_to_target_signal",
        {"target": GPSCoordinate.from_json},
    ),
    "UAV-HALT": ("send_shutdown_signal", {"transport": TransportOptions.from_json}),
    "UAV-HOVER": ("send_hover_signal", {"transport": TransportOptions.from_json}),
    "UAV-LAND": ("send_landing_signal", {"transport": TransportOptions.from_json}),
    "UAV-MOTOR": (
        "send_motor_start_stop_signal",
        {"transport": TransportOptions.from_json},
    ),
    "UAV-PREFLT": ("request_preflight_report", None),
    "UAV-RST": ("send_reset_signal", {"transport": TransportOptions.from_json}),
    "UAV-RTH": (
        "send_return_to_home_signal",
        {"transport": TransportOptions.from_json},
    ),
    "X-UAV-QLOITER": ("send_loiter_mode", {"transport": TransportOptions.from_json}),
    "X-UAV-GUIDED": ("send_guided_mode", {"transport": TransportOptions.from_json}),
    "X-UAV-AUTO": ("send_auto_mode", {"transport": TransportOptions.from_json}),
    # Generic mode change: the mode travels in the message body ("mode"), so
    # the modes that are nothing but a mode change (QHOVER, QLAND, QRTL,
    # MANUAL, FBWA, ...) share one handler instead of one message type each.
    # The driver validates the name against an allowlist.
    "X-UAV-MODE": ("send_flight_mode", {"transport": TransportOptions.from_json}),
    "UAV-SIGNAL": (
        "send_light_or_sound_emission_signal",
        {"duration": divide_by(1000), "transport": TransportOptions.from_json},
    ),
    "UAV-SLEEP": (
        "enter_low_power_mode",
        {"transport": TransportOptions.from_json},
    ),
    "X-UAV-TAKEOFF": ("send_takeoff_signal", {"transport": TransportOptions.from_json}),
    "UAV-TEST": ("test_component", None),
    "UAV-VER": ("request_version_info", None),
    "UAV-WAKEUP": (
        "resume_from_low_power_mode",
        {"transport": TransportOptions.from_json},
    ),
    # "X-VTOL-UPLOAD-MISSION": ("vtol_upload_mission", None),
    # "X-UAV-ENGINE-START": ("engine_start", None),
    # "X-UAV-STOP-CAPTURE": ("stop_capture_cam", None),
}

#: Constant for a dummy UAV command handler that does nothing
NULL_HANDLER = (None, None)


class SkybrushServer(DaemonApp):
    """Main application object for the Skybrush server."""

    channel_type_registry: ChannelTypeRegistry
    """Central registry for types of communication channels that the server can
    handle and manage. Types of communication channels include Socket.IO
    streams, TCP or UDP sockets and so on.
    """

    client_registry: ClientRegistry
    """Registry for the clients that are currently connected to the server."""

    command_execution_manager: CommandExecutionManager
    """Object that manages the asynchronous execution of commands on remote UAVs
    (i.e. commands that cannot be executed immediately in a synchronous manner)
    """

    device_tree: DeviceTree
    """Tree-like data structure that contains a first-level node for every UAV
    and then contains additional nodes in each UAV subtree for the devices and
    channels of the UAV.
    """

    message_hub: MessageHub
    """Central messaging hub via which one can send Flockwave messages."""

    object_registry: ObjectRegistry
    """Central registry for the objects known to the server."""

    uav_driver_registry: UAVDriverRegistry
    """Registry for UAV drivers that are currently registered in the server."""

    world: World
    """A representation of the "world" in which the flock of UAVs live. By
    default, the world is empty but extensions may extend it with objects.
    """

    def cancel_async_operations(
        self, receipt_ids: Iterable[str], in_response_to: FlockwaveMessage
    ) -> FlockwaveResponse:
        """Handles a request to cancel one or more pending asynchronous operations,
        identified by their receipt IDs.

        Parameters:
            receipt_ids: the receipt IDs of the pending asynchronous operations
            in_response_to: the message that the constructed message will
                respond to
        """
        response = self.message_hub.create_response_or_notification(
            body={}, in_response_to=in_response_to
        )
        valid_ids: list[str] = []

        manager = self.command_execution_manager

        for receipt_id in receipt_ids:
            if manager.is_valid_receipt_id(receipt_id):
                valid_ids.append(receipt_id)
                response.add_success(receipt_id)
            else:
                response.add_error(receipt_id, "no such receipt")

        for receipt_id in valid_ids:
            manager.cancel(receipt_id)

        return response

    def create_CONN_INF_message_for(
        self,
        connection_ids: Iterable[str],
        in_response_to: Optional[FlockwaveMessage] = None,
    ) -> FlockwaveMessage:
        """Creates a CONN-INF message that contains information regarding
        the connections with the given IDs.

        Parameters:
            connection_ids (iterable): list of connection IDs
            in_response_to (FlockwaveMessage or None): the message that the
                constructed message will respond to. ``None`` means that the
                constructed message will be a notification.

        Returns:
            FlockwaveMessage: the CONN-INF message with the status info of
                the given connections
        """
        statuses = {}

        body = {"status": statuses, "type": "CONN-INF"}
        response = self.message_hub.create_response_or_notification(
            body=body, in_response_to=in_response_to
        )

        for connection_id in connection_ids:
            entry = self._find_connection_by_id(connection_id, response)
            if entry:
                statuses[connection_id] = entry.json

        return response

    def create_DEV_INF_message_for(
        self, paths: Iterable[str], in_response_to: Optional[FlockwaveMessage] = None
    ) -> FlockwaveMessage:
        """Creates a DEV-INF message that contains information regarding
        the current values of the channels in the subtrees of the device
        tree matched by the given device tree paths.

        Parameters:
            paths: list of device tree paths
            in_response_to: the message that the constructed message will
                respond to. ``None`` means that the constructed message will be
                a notification.

        Returns:
            the DEV-INF message with the current values of the channels in the
            subtrees matched by the given device tree paths
        """
        return self.device_tree_subscriptions.create_DEV_INF_message_for(
            paths, in_response_to
        )

    def create_DEV_LIST_message_for(
        self,
        object_ids: Iterable[str],
        in_response_to: FlockwaveMessage,
    ) -> FlockwaveMessage:
        """Creates a DEV-LIST message that contains information regarding
        the device trees of the objects with the given IDs.

        Parameters:
            object_ids: list of object IDs
            in_response_to: the message that the constructed message will
                respond to.

        Returns:
            the DEV-LIST message with the device trees of the given objects
        """
        devices = {}

        body = {"devices": devices, "type": "DEV-LIST"}
        response = self.message_hub.create_response_or_notification(
            body=body, in_response_to=in_response_to
        )

        for object_id in object_ids:
            object = self._find_object_by_id(object_id, response)
            if object:
                if object.device_tree_node:
                    devices[object_id] = object.device_tree_node.json  # type: ignore
                else:
                    devices[object_id] = {}

        return response

    def create_DEV_LISTSUB_message_for(
        self,
        client: Client,
        path_filter: Iterable[str],
        in_response_to: FlockwaveMessage,
    ):
        """Creates a DEV-LISTSUB message that contains information about the
        device tree paths that the given client is subscribed to.

        Parameters:
            client: the client whose subscriptions we are interested in
            path_filter: list of device tree paths whose subtrees
                the client is interested in
            in_response_to: the message that the constructed message will
                respond to. ``None`` means that the constructed message will be
                a notification.

        Returns:
            the DEV-LISTSUB message with the subscriptions of the client that
            match the path filters
        """
        manager = self.device_tree_subscriptions
        subscriptions = manager.list_subscriptions(client, path_filter)

        body = {"paths": list(subscriptions.elements()), "type": "DEV-LISTSUB"}

        response = self.message_hub.create_response_or_notification(
            body=body, in_response_to=in_response_to
        )

        return response

    def create_DEV_SUB_message_for(
        self,
        client: Client,
        paths: Iterable[str],
        lazy: bool,
        in_response_to: FlockwaveMessage,
    ) -> FlockwaveMessage:
        """Creates a DEV-SUB response for the given message and subscribes
        the given client to the given paths.

        Parameters:
            client: the client to subscribe to the given paths
            paths: list of device tree paths to subscribe the client to
            lazy: whether the client is allowed to subscribe to paths that do
                not exist yet.
            in_response_to: the message that the constructed message will
                respond to.

        Returns:
            the DEV-SUB message with the paths that the client was subscribed
            to, along with error messages for the paths that the client was not
            subscribed to
        """
        manager = self.device_tree_subscriptions
        response = self.message_hub.create_response_or_notification(
            {}, in_response_to=in_response_to
        )

        for path in paths:
            try:
                manager.subscribe(client, path, lazy)
            except NoSuchPathError:
                response.add_error(path, "No such device tree path")
            else:
                response.add_success(path)

        return response

    def create_DEV_UNSUB_message_for(
        self,
        client: Client,
        paths: Iterable[str],
        *,
        in_response_to: FlockwaveMessage,
        remove_all: bool,
        include_subtrees: bool,
    ) -> FlockwaveResponse:
        """Creates a DEV-UNSUB response for the given message and
        unsubscribes the given client from the given paths.

        Parameters:
            client: the client to unsubscribe from the given paths
            paths: list of device tree paths to unsubscribe the
                given client from
            in_response_to: the message that the
                constructed message will respond to.
            remove_all: when ``True``, the client will be unsubscribed
                from the given paths no matter how many times it is
                subscribed to them. When ``False``, an unsubscription will
                decrease the number of subscriptions to the given path by
                1 only.
            include_subtrees: when ``True``, subscriptions to nodes
                that are in the subtrees of the given paths will also be
                removed

        Returns:
            the DEV-UNSUB message with the paths that the client was
            unsubscribed from, along with error messages for the paths that the
            client was not unsubscribed from
        """
        manager = self.device_tree_subscriptions
        response = self.message_hub.create_response_or_notification(
            {}, in_response_to=in_response_to
        )

        if include_subtrees:
            # Collect all the subscriptions from the subtrees and pretend
            # that the user submitted that
            paths = manager.list_subscriptions(client, paths)

        for path in paths:
            try:
                manager.unsubscribe(client, path, force=remove_all)
            except NoSuchPathError:
                response.add_error(path, "No such device tree path")
            except ClientNotSubscribedError:
                response.add_error(path, "Not subscribed to this path")
            else:
                response.add_success(path)

        return response

    def create_SYS_MSG_message_from(
        self, messages: Iterable[LogMessage]
    ) -> FlockwaveNotification:
        """Creates a SYS-MSG message containing the given list of log messages.

        Typically, you should not use this method (unless you know what you are
        doing) because allows one to bypass the built-in rate limiting for
        SYS-MSG messages. If you only want to broadcast SYS-MSG messages to all
        interested parties, use ``request_to_send_SYS_MSG_message()``
        instead, which will send the notification immediately if the rate
        limiting constraints allow, but it may also wait a bit if the
        SYS-MSG messages are sent too frequently.

        Parameters:
            messages: iterable of log messages to put in the generated SYS-MSG
                message

        Returns:
            FlockwaveNotification: the SYS-MSG message with the given log
                messages
        """
        body = {"items": list(messages), "type": "SYS-MSG"}
        return self.message_hub.create_response_or_notification(body=body)

    def create_UAV_INF_message_for(
        self, uav_ids: Iterable[str], in_response_to: Optional[FlockwaveMessage] = None
    ):
        """Creates an UAV-INF message that contains information regarding
        the UAVs with the given IDs.

        Typically, you should not use this method from extensions because
        it allows one to bypass the built-in rate limiting for UAV-INF
        messages. The only exception is when ``in_response_to`` is set to
        a certain message identifier, in which case it makes sense to send
        the UAV-INF response immediately (after all, it was requested
        explicitly). If you only want to broadcast UAV-INF messages to all
        interested parties, use ``request_to_send_UAV_INF_message_for()``
        instead, which will send the notification immediately if the rate
        limiting constraints allow, but it may also wait a bit if the
        UAV-INF messages are sent too frequently.

        Parameters:
            uav_ids: list of UAV IDs
            in_response_to: the message that the constructed message will
                respond to. ``None`` means that the constructed message will be
                a notification.

        Returns:
            FlockwaveMessage: the UAV-INF message with the status info of
                the given UAVs
        """
        statuses = {}

        body = {"status": statuses, "type": "UAV-INF"}
        response = self.message_hub.create_response_or_notification(
            body=body, in_response_to=in_response_to
        )

        for uav_id in uav_ids:
            uav = self.find_uav_by_id(uav_id, response)
            if uav:
                statuses[uav_id] = uav.status

        return response

    def create_send_reqcontrol(self, in_response_to: Optional[FlockwaveMessage] = None):
        """Creates an UAV-INF message that contains information regarding
        the UAVs with the given IDs.

        Typically, you should not use this method from extensions because
        it allows one to bypass the built-in rate limiting for UAV-INF
        messages. The only exception is when ``in_response_to`` is set to
        a certain message identifier, in which case it makes sense to send
        the UAV-INF response immediately (after all, it was requested
        explicitly). If you only want to broadcast UAV-INF messages to all
        interested parties, use ``request_to_send_UAV_INF_message_for()``
        instead, which will send the notification immediately if the rate
        limiting constraints allow, but it may also wait a bit if the
        UAV-INF messages are sent too frequently.

        Parameters:
            uav_ids: list of UAV IDs
            in_response_to: the message that the constructed message will
                respond to. ``None`` means that the constructed message will be
                a notification.

        Returns:
            FlockwaveMessage: the UAV-INF message with the status info of
                the given UAVs
        """
        statuses = {}

        body = {"status": statuses, "type": "X-REQUEST-CONTROL"}
        response = self.message_hub.create_response_or_notification(
            body=body, in_response_to=in_response_to
        )
        statuses["Data"] = "Data 04"
        # print(response.body)
        return response

    async def disconnect_client(
        self, client: Client, reason: Optional[str] = None, timeout: float = 10
    ) -> None:
        """Disconnects the given client from the server.

        Parameters:
            client: the client to disconnect
            reason: the reason for disconnection. WHen it is not ``None``,
                a ``SYS-CLOSE`` message is sent to the client before the
                connection is closed.
            timeout: maximum number of seconds to wait for the disconnection
                to happen gracefully. A forceful disconnection is attempted
                if the timeout expires.
        """
        if not client.channel:
            return

        if reason:
            message = self.message_hub.create_notification(
                body={"type": "SYS-CLOSE", "reason": reason}
            )
        else:
            message = None

        with move_on_after(timeout) as cancel_scope:
            if message:
                request = await self.message_hub.send_message(message, to=client)
                await request.wait_until_sent()
            await client.channel.close()

        if cancel_scope.cancelled_caught:
            await client.channel.close(force=True)

    async def dispatch_to_uav(
        self, message: FlockwaveMessage, sender: Client, *, id_property: str = "id"
    ) -> FlockwaveMessage:
        """Dispatches a message intended for a single UAV to the appropriate
        UAV driver.

        Parameters:
            message: the message that contains a request that is to be forwarded
                to a single UAV. The message is expected to have an ``id``
                property that contains the ID of the UAV to dispatch the message
                to. The name of the property can be overridden with the
                ``id_property`` parameter.
            sender: the client that sent the message
            id_property: name of the property in the message that contains the
                ID of the UAV to dispatch the message to

        Returns:
            a response to the original message that contains exactly one of the
            following three keys: ``result`` for the result of a successful
            message dispatch, ``error`` for a message dispatch that threw an
            error, or ``receipt`` if calling the message handler returned an
            awaitable
        """
        # Create the response
        response = self.message_hub.create_response_or_notification(
            body={}, in_response_to=message
        )

        # Process the body
        parameters = dict(message.body)
        message_type = parameters.pop("type")
        uav_id: Optional[str] = parameters.pop(id_property, None)
        uav: Optional[UAV] = None
        error: Optional[str] = None
        result: Any = None

        try:
            if uav_id is None:
                raise RuntimeError("message must contain a UAV ID")

            # Find the driver of the UAV
            uav = self.find_uav_by_id(uav_id)

            if uav is None:
                raise RuntimeError("no such UAV")

            # Find the method to invoke on the driver
            method_name, transformer = UAV_COMMAND_HANDLERS.get(
                message_type, NULL_HANDLER
            )

            # Transform the incoming arguments if needed before sending them
            # to the driver method
            parameters = transform_message_body(transformer, parameters)

            # Look up the method in the driver
            try:
                method = getattr(uav.driver, method_name)  # type: ignore
            except (AttributeError, RuntimeError, TypeError):
                raise RuntimeError("Operation not supported") from None

            # Execute the method and catch all runtime errors
            result = method(uav, **parameters)
        except NotImplementedError:
            error = "Operation not implemented"
        except NotSupportedError:
            error = "Operation not supported"
        except RuntimeError as ex:
            error = str(ex)
        except Exception as ex:
            error = "Unexpected error: {0}".format(ex)
            log.exception(ex)

        # Update the response
        if error is not None:
            response.body["error"] = error
        elif isinstance(result, Exception):
            response.body["error"] = str(result)
        elif isawaitable(result) or isasyncgen(result):
            assert uav is not None
            cmd_manager = self.command_execution_manager
            receipt = cmd_manager.new(client_to_notify=sender.id)
            response.body["receipt"] = receipt.id
            response.when_sent(cmd_manager.mark_as_clients_notified, receipt.id, result)
        else:
            response.body["result"] = result

        return response

    # async def camera_actions(
    #     self, message: FlockwaveMessage, sender: Client, *, id_property: str = "id"
    # ) -> FlockwaveMessage:
    #     response = self.message_hub.create_response_or_notification(
    #         body={}, in_response_to=message
    #     )
    #     parameters = dict(message.body)
    #     msg = parameters["message"].lower()

    #     if msg == "start_capture":
    #         from .cameraActions import start_or_stop

    #         data = await start_or_stop("start")

    #     if msg == "stop_capture":
    #         from .cameraActions import start_or_stop

    #         data = await start_or_stop("stop")

    #     if msg == "connect":
    #         from .cameraActions import connect

    #         data = await connect()

    #     if msg == "test":
    #         from .cameraActions import test_single

    #         data = await test_single()

    #     response.body["message"] = data
    #     return response

    def convert_to_missioncmd(
        self, points_coordinate: List[list[GPSCoordinate, MAVCommand]]
    ) -> List[tuple[MAVCommand, dict[str, int]]]:
        points_mission = [
            (
                (point[1]),
                {
                    "x": int(point[0].lat * 1e7),
                    "y": int(point[0].lon * 1e7),
                    "z": int(point[0].ahl),
                    # "frame":
                },
            )
            for point in points_coordinate
        ]
        return points_mission

    def get_mav_command(self, value):
        try:
            return MAVCommand(value)
        except ValueError:
            return None  # or raise Exception, or use a default

    async def upload_mission(
        self, message: FlockwaveMessage, sender: Client, *, id_property: str = "id"
    ) -> FlockwaveMessage:
        response = self.message_hub.create_response_or_notification(
            body={}, in_response_to=message
        )
        parameters = dict(message.body)
        uav: Optional[UAV] = None
        error: Optional[str] = None
        # AutoMissionManager
        uav_id = parameters.pop("uav_id")
        result = False
        try:
            uav = self.find_uav_by_id(uav_id=uav_id)
            if uav is None:
                raise RuntimeError("no such UAV")
            missions = parameters.pop("mission")
            manager = AutoMissionManager.for_uav(uav)
            await manager.clear_mission()
            points_coordinate = []
            for index, mission in enumerate(missions):
                print(mission)
                command = self.get_mav_command(mission["commandId"])
                if command is None:
                    raise RuntimeError("No such Command")
                if index == 0 or command == MAVCommand.NAV_VTOL_TAKEOFF:
                    points_coordinate.append(
                        [
                            GPSCoordinate(
                                mission["lat"], mission["long"], 0, mission["alt"], 0
                            ),
                            command,
                        ]
                    )
                points_coordinate.append(
                    [
                        GPSCoordinate(
                            mission["lat"], mission["long"], 0, mission["alt"], 0
                        ),
                        command,
                    ]
                )
            points_mission = self.convert_to_missioncmd(points_coordinate)
            await manager.upload_AutoMission(points_mission)
            result = True
        except RuntimeError as ex:
            error = str(ex)

        # Update the response
        if error is not None:
            response.body["error"] = error
        else:
            response.body["result"] = result

        return response

    async def CameraControl_swarm(
        self, message: FlockwaveMessage, sender: Client, *, id_property: str = "id"
    ) -> FlockwaveMessage:

        response = self.message_hub.create_response_or_notification(
            body={}, in_response_to=message
        )
        parameters = dict(message.body)
        msg = parameters["message"].lower()
        res = ""
        if msg == "stop":
            from .Cam_Control import stop, camera_control

            packets = bytes.fromhex(stop)
            res = camera_control(packets, parameters.pop("ip"))

        if msg == "left":
            from .Cam_Control import Left, camera_control

            packets = bytes.fromhex(Left)
            res = camera_control(packets, parameters.pop("ip"))

        if msg == "up":
            from .Cam_Control import up, camera_control

            packets = bytes.fromhex(up)
            res = camera_control(packets, parameters.pop("ip"))

        if msg == "down":
            from .Cam_Control import down, camera_control

            packets = bytes.fromhex(down)
            res = camera_control(packets, parameters.pop("ip"))

        if msg == "home":
            from .Cam_Control import Center_gimbal, camera_control

            packets = bytes.fromhex(Center_gimbal)
            res = camera_control(packets, parameters.pop("ip"))

        if msg == "right":
            from .Cam_Control import right, camera_control

            packets = bytes.fromhex(right)
            res = camera_control(packets, parameters.pop("ip"))

        if msg == "zoom_in":
            from .Cam_Control import zoom_in, camera_control

            packet = bytearray(zoom_in)
            bytePacket = bytes(packet)
            res = camera_control(bytePacket, parameters.pop("ip"))

        if msg == "zoom_out":
            from .Cam_Control import zoom_out, camera_control

            packet = bytearray(zoom_out)
            bytePacket = bytes(packet)
            res = camera_control(bytePacket, parameters.pop("ip"))

        if msg == "zoom_stop":
            from .Cam_Control import zoom_stop, camera_control

            packet = bytearray(zoom_stop)
            bytePacket = bytes(packet)
            res = camera_control(bytePacket, parameters.pop("ip"))

        if msg == "stop_track":
            from .Cam_Control import stop_tracking, camera_control

            packets = bytes.fromhex(stop_tracking)
            res = camera_control(packets, parameters.pop("ip"))

        if msg == "start_record":
            from .Cam_Control import start_record, camera_control

            packets = bytes.fromhex(start_record)
            res = camera_control(packets, parameters.pop("ip"))

        if msg == "stop_record":
            from .Cam_Control import stop_record, camera_control

            packets = bytes.fromhex(stop_record)
            res = camera_control(packets, parameters.pop("ip"))

        if msg == "track":
            from .Cam_Control import point_to_track, camera_control, header

            x = parameters.pop("x")
            y = parameters.pop("y")
            data1 = self.decimal_to_twos_complement_hex(int(x))
            data2 = self.decimal_to_twos_complement_hex(int(y))
            data = point_to_track + " " + data1 + " " + data2
            listofdata = self.string_to_byte_list(data)
            serial_checksum_val = self.serial_checksum(listofdata)
            tcp_body = data + " " + self.decimal_to_hex(serial_checksum_val)
            tcp_checksum_val = self.tcp_checksum(bytearray.fromhex(tcp_body))
            hexcode = header + " 10" + " " + tcp_body + " " + tcp_checksum_val
            packet = bytes.fromhex(hexcode)
            # print(packet)
            res = camera_control(packet, parameters.pop("ip"))

        response.body["message"] = res
        return response

    def serial_checksum(self, viewlink_data_buf):
        length = viewlink_data_buf[3]
        checksum = length
        for i in range(length - 2):
            checksum ^= viewlink_data_buf[4 + i]
        return checksum

    def string_to_byte_list(self, hex_string):
        # Split the string by spaces
        hex_values = hex_string.split()
        # Convert each hex string to an integer
        byte_list = [int(value, 16) for value in hex_values]
        return byte_list

    def decimal_to_twos_complement_hex(self, decimal_number):
        # Define the number of bits (4 hex digits -> 16 bits)
        num_bits = 16

        if decimal_number >= 0:
            # Convert directly to binary, then to hex
            binary_repr = f"{decimal_number:0{num_bits}b}"
        else:
            # Compute two's complement for negative numbers
            binary_repr = f"{(1 << num_bits) + decimal_number:0{num_bits}b}"

        # Convert binary to hex and format to 4 hex digits
        hex_repr = f"{int(binary_repr, 2):0{num_bits//4}X}"
        spaced_hex_repr = " ".join(
            hex_repr[i : i + 2] for i in range(0, len(hex_repr), 2)
        )
        return spaced_hex_repr

    def decimal_to_hex(self, decimal_number):
        # Convert decimal to hexadecimal and format it as uppercase
        hex_string = hex(decimal_number).upper().lstrip("0X")
        # Ensure the result is at least two digits long
        return hex_string.zfill(2)

    def tcp_checksum(self, data):
        c_sum = sum(data)
        num = format(c_sum % 256, "X").zfill(2)
        return str(num)

    async def simple_go_to(self, target: list[float], uav: UAV):
        from .VTOL import gps_bearing
        from .socket.globalVariable import getAlts

        # print(uav.id)
        alts = getAlts()
        # No height given for this UAV: None -> fly_to holds its current height.
        ahl = alts.get(int(uav.id))
        for _, point in enumerate(target):
            new_target = GPSCoordinate(lat=point[0], lon=point[1], ahl=ahl)
            await uav.driver._send_fly_to_target_signal_single(uav, new_target)
            while True:
                [dis, _] = gps_bearing(
                    homeLattitude=uav.status.position.lat,
                    homeLongitude=uav.status.position.lon,
                    destinationLattitude=point[0],
                    destinationLongitude=point[1],
                )
                # print(dis)
                if dis < 300:
                    break
                await sleep(0.1)
        # target.pop()
        # target.reverse()
        # for i, tar in enumerate(target):
        #     new_target = GPSCoordinate(lat=tar[0], lon=tar[1], ahl=ahl)
        #     await uav.driver._send_fly_to_target_signal_single(uav, new_target)
        #     while True:
        #         [distance, _] = gps_bearing(
        #             homeLattitude=uav.status.position.lat,
        #             homeLongitude=uav.status.position.lon,
        #             destinationLattitude=tar[0],
        #             destinationLongitude=tar[1],
        #         )
        #         if distance < 250:
        #             break
        #         await sleep(0.1)
        # await uav.driver._send_auto_mode_single(uav)

    def send_message_target(
        self, lat: float, lon: float, in_response_to: Optional[FlockwaveMessage] = None
    ):
        coords = {"lat": lat, "lon": lon}
        body = {"coords": coords, "type": "X-TARGET-CNF"}
        response = self.message_hub.create_response_or_notification(
            body=body, in_response_to=in_response_to
        )
        # print(response.body)
        return response

    async def fetch_target(self, uav: UAV):
        from .VTOL import gps_bearing
        from .socket.globalVariable import update_target_confirmation

        while True:
            tlat, tlon = uav.gimbal.get_target_coords()
            [_, bearing] = gps_bearing(
                homeLattitude=uav.status.position.lat,
                homeLongitude=uav.status.position.lon,
                destinationLattitude=tlat,
                destinationLongitude=tlon,
            )
            # print(f"bearing: {bearing}")
            if 85 <= bearing <= 90:
                update_target_confirmation(tlat, tlon)
                # X-TARGET-CNF
                await self.message_hub.send_message(
                    self.send_message_target(tlat, tlon)
                )
                # print(bearing)
                break
            await sleep(0.1)

    async def settings_swarm(
        self, message: FlockwaveMessage, sender: Client, *, id_property: str = "id"
    ) -> FlockwaveMessage:
        response = self.message_hub.create_response_or_notification(
            body={}, in_response_to=message
        )
        parameters = dict(message.body)
        msg = parameters["message"].lower()

        if msg == "speed":
            selectedIds = parameters.pop("selected")
            speed = parameters.pop("speed")
            for id in selectedIds:
                uav = self.find_uav_by_id(id)
                if uav:
                    await uav.driver._send_speed_correction(uav, int(speed))

        if msg == "rad":
            selectedIds = parameters.pop("selected")
            rad = parameters.get("radius")
            if parameters.get("direction").lower().startswith("a"):
                rad = -rad
            changed_ids = []
            for id in selectedIds:
                try:
                    changed_ids.append(int(id))
                except (TypeError, ValueError):
                    pass
            # A UAV on "Automate Goals" is re-spaced with its new radius on the
            # swarm: refuse BEFORE writing WP_LOITER_RAD if that would put a
            # circle outside the geofence (nothing is written then).
            if refused := autogoal_radius.check_radius_change(changed_ids, rad):
                print("[fence-guard] radius change refused:", refused)
                response.body["message"] = refused
                return response
            for id in selectedIds:
                uav = self.find_uav_by_id(id)
                if uav:
                    print([uav], "WP_LOITER_RAD", int(rad))
                    await uav.driver._set_parameter_single(
                        uav, "WP_LOITER_RAD", int(rad)
                    )
            # Tell the swarm the radius of these UAVs changed. It re-spaces the
            # "Automate Goals" circles ONLY of selected UAVs that are still on
            # auto-goal (goal.regenerate_autogoal); any other UAV -- and any UAV
            # given another command since -- is never pulled into auto-goal,
            # and the running mission is not interrupted.
            # Signed (negative = anticlockwise) so the swarm's saved ring radius
            # keeps the direction just set; auto-goal spacing uses abs().
            autogoal_radius.note_radius_change(changed_ids, rad)
            autogoal_radius_socket(int(rad), selectedIds)

        if msg == "setaltitude":
            alts = parameters.pop("alts", "")
            from .socket.globalVariable import changeAlts

            newalts = changeAlts(alts)
            print(newalts)

        if msg == "singlechangealt":
            from .socket.globalVariable import changeSingleAlt

            id = parameters.pop("id")
            alt = parameters.pop("alt")
            res = changeSingleAlt(id, alt)
            send_alts(res)

        if msg == "all":
            from .socket.globalVariable import changeClockOrAnticlock, changeRadius

            radius = parameters.get("radius")
            rad = 1
            if parameters.get("Direction").lower().startswith("a"):
                rad = -rad

            changeClockOrAnticlock(rad)
            changeRadius(radius)

        response.body["message"] = "Sent"

        return response

    async def vtol_swarm(
        self, message: FlockwaveMessage, sender: Client, *, id_property: str = "id"
    ) -> FlockwaveMessage:
        response = self.message_hub.create_response_or_notification(
            body={}, in_response_to=message
        )
        delivery_failures = collect_failures()
        parameters = dict(message.body)
        msg = parameters["message"].lower()
        ids = parameters.pop("ids", ())
        uavid = parameters.pop("uavid")
        selectedIds = parameters.pop("selected")

        if msg == "target":
            from .VTOL import Guided_Mission

            lat = float(parameters.pop("lat"))
            lon = float(parameters.pop("lon"))

            res_latlon = Guided_Mission(lat, lon)
            uav = self.find_uav_by_id(uavid)

            if not uav:
                result = "No vehicle Connected"
                return response
            await uav.driver._send_guided_mode_single(uav)
            # protected=True: per-UAV helpers, never worth killing the server for.
            self.run_in_background(self.simple_go_to, res_latlon, uav, protected=True)
            self.run_in_background(self.fetch_target, uav, protected=True)
            result = "success"

        if msg == "start_capture":
            from .cameraActions import start

            result = await start()

        if msg == "stop_capture":
            from .cameraActions import stop

            result = await stop()

        if msg == "payload_drop":
            lat = float(parameters.get("lat"))
            lon = float(parameters.get("lon"))
            # uav = self.find_uav_by_id(uavid)
            # if uav is None:
            #     print("No Such UAV")
            #     return
            # print(
            #     uav.status.position.amsl,
            #     uav.status.wind_direction,
            #     uav.status.wind_speed,
            # )

        if msg == "uploadmission":
            from .VTOL import Dynamic_main, main, GridFormation

            mission = parameters.pop("missiontype")

            uavs = {}

            for uav_id in selectedIds:
                uav = self.find_uav_by_id(uav_id)
                if uav:
                    uavs[uav_id] = uav

            coords = parameters.pop("points")

            grid = GridFormation(
                coords[1],
                coords[0],
                int(parameters.get("numofdrone")),
                int(parameters.pop("gridspacing")),
                int(parameters.pop("coverage")),
            )

            if not grid:
                print("Grid", grid)
                return

            if mission == "dynamic type":
                result = await Dynamic_main(uavs)
            else:
                initial_mission = parameters.pop("mission")
                landingMission = parameters.pop("landingMission")
                downloadedMission = initial_mission if len(initial_mission) != 0 else []
                result = await main(
                    parameters.pop("turn"),
                    int(parameters.pop("numofdrone")),
                    downloadedMission,
                    landingMission,
                    uavs,
                )

        if msg == "skipwaypoint":
            skip = int(parameters.pop("skip"))
            for id in selectedIds:
                uav = self.find_uav_by_id(id)
                if uav:
                    result = await uav.driver._skip_waypoint(uav, skip)

        if msg == "download":
            from .socket.globalVariable import (
                update_mission,
                get_mission,
                update_mission_index,
                get_mission_index,
                empty_mission,
            )

            mission_index = get_mission_index()
            print("mission_index", mission_index, mission_index % 2)
            if mission_index % 2 == 0:
                empty_mission()
                for uavid in selectedIds:
                    uav = self.find_uav_by_id(uavid)
                    if uav:
                        manager = AutoMissionManager.for_uav(uav)
                        status = await manager.get_automission_areas()
                        update_mission(status)
                    print(uavid)
            mission = get_mission()
            update_mission_index()
            print("Downloaded")
            print(mission)
            result = mission

        if msg == "spilt_mission":
            from .VTOL import SplitMission

            uavs = {}

            for uavid in selectedIds:
                uav = self.find_uav_by_id(uav_id)
                if uav:
                    uavs.append(uav)

            result = await SplitMission(
                center_latlon=parameters.pop("center_latlon"),
                num_of_drones=int(parameters.pop("numofdrone")),
                grid_spacing=int(parameters.pop("gridspacing")),
                coverage_area=int(parameters.pop("coverage")),
                uavs=uavs,
            )

        if msg == "grid":
            from .VTOL import GridFormation

            coords = parameters.pop("points")
            try:
                result = GridFormation(
                    coords[1],
                    coords[0],
                    int(parameters.pop("numofdrone")),
                    int(parameters.pop("gridspacing")),
                    int(parameters.pop("coverage")),
                )
            except Exception as e:
                result = str(e)

        response.body["message"] = result
        response.body["method"] = msg
        if delivery_failures:
            # The swarm computer never ACKed (or refused) at least one command
            # this request sent -- say so instead of reporting success.
            response.body["delivery"] = {"ok": False, "failures": delivery_failures}
            print(
                "[swarm_link] request %r not fully delivered: %s"
                % (msg, delivery_failures)
            )

        return response

    async def socket_response(
        self, message: FlockwaveMessage, sender: Client, *, id_property: str = "id"
    ) -> FlockwaveMessage:
        # Create the response
        response = self.message_hub.create_response_or_notification(
            body={}, in_response_to=message
        )
        delivery_failures = collect_failures()
        from .socket.globalVariable import get_coverage_time, get_log_file_path

        # Process the body
        parameters = dict(message.body)
        result = ""
        msg = parameters["message"].lower()
        # print(f"[GUI->SERVER] command={msg} parameters={parameters}")

        async def master_snapshot():
            import trio

            return await trio.to_thread.run_sync(SWARM_ROUTER.master_snapshot)

        async def height_refusal(uav_ids=None):
            # Refusal for the GUI if a target UAV is not on the height the
            # operator gave (empty ids: the whole swarm). Checked against what
            # the master reports, before anything is sent, even stop.
            return height_guard.check(uav_ids, await master_snapshot())

        async def read_aircraft_radii(uav_ids, snapshot):
            # WP_LOITER_RAD of every target UAV, read from the aircraft now
            # (autogoal_radius.read_loiter_radii). Targets: the selected ids
            # the swarm flies, in its slot order; none selected = every UAV it
            # flies. Returns (targets, {id: signed radius}, None) or
            # (targets, None, refusal text for the GUI).
            requested = []
            for uav_id in uav_ids or []:
                try:
                    requested.append(int(uav_id))
                except (TypeError, ValueError):
                    pass
            targets = [
                u
                for u in height_guard._ints((snapshot or {}).get("uav_ids"))
                if not requested or u in requested
            ]
            if not targets:
                return targets, None, autogoal_radius.refusal(
                    "none of the selected UAVs is flown by the swarm"
                )
            uavs_by_id = {}
            for uav_id in self.object_registry.ids_by_type(UAV):
                try:
                    uavs_by_id[int(uav_id)] = self.find_uav_by_id(uav_id)
                except (TypeError, ValueError):
                    pass
            radii, refused = await autogoal_radius.read_loiter_radii(
                uavs_by_id, targets
            )
            return targets, radii, refused

        if msg == "master":
            # Decentralised mode: without confirm=True this only returns the
            # eligibility report; with it, runs the fenced master transition.
            import trio

            node = int(parameters.get("ids", "")[0])
            confirm = bool(parameters.get("confirm", False))
            result = await trio.to_thread.run_sync(lambda: master(node, confirm))

        if msg == "recover_resume":
            # Operator-confirmed: resume only the goal tasks the new master has
            # re-verified against live telemetry. Never automatic. A new master
            # is on its default heights until it is given one.
            import trio
            from .swarm_link import ROUTER

            if refused := await height_refusal():
                result = {"ok": False, "reason": refused.split("|", 1)[1]}
            else:
                result = await trio.to_thread.run_sync(ROUTER.resume_recovery)

        if msg == "swarm_status":
            # Everything shown comes from the nodes themselves (probe), not
            # from what the server last asked them to do.
            import trio
            from .swarm_link import ROUTER

            result = await trio.to_thread.run_sync(ROUTER.status)

        if msg == "swarm_nodes":
            # GCS node table editor: single-laptop / onboard-computer mode and
            # the UAV number -> onboard computer IP list. Saved to the node
            # table file and applied at once (no restart). The master is not
            # chosen here: that stays an operator action in the swarm panel.
            import trio

            mode = parameters.get("mode")
            nodes = parameters.get("nodes") or []
            result = await trio.to_thread.run_sync(
                lambda: SWARM_ROUTER.configure(mode, nodes)
            )

        if msg == "coverage":
            result = get_coverage_time()

        if msg == "start":
            result = start_socket()

        if msg == "stop":
            result = explicit_stop()
            autogoal_radius.forget()  # the swarm drops its layouts on stop too

        if msg == "home_lock":
            result = home_lock()

        if msg == "fence":
            import traceback

            try:
                from .swarm_autoscript import run_server_exe, is_server_running
                from .geofence_validator import Fence, GoalFenceValidator
                from shapely.geometry import Polygon as ObstaclePolygon

                print("[fence] handler entered")

                stop_socket()
                await sleep(2)

                coords = []
                label = []
                features = parameters.get("features")
                for feature in features:
                    points = feature["points"]
                    label_value = feature.get("label", None)
                    label.append(label_value)
                    points_array = []
                    for point in points:
                        point.reverse()
                        points_array.append(point)
                    coords.append(points_array)
                print(f"[fence] parsed {len(coords)} feature(s), labels={label}")

                obstacle_polygons = [
                    ObstaclePolygon([(c[1], c[0]) for c in coord_list])
                    for coord_list, lbl in zip(coords, label)
                    if lbl != "outer"
                ]
                outer_fence = Fence(coords[label.index("outer")], label="outer")
                validator = GoalFenceValidator(outer_fence)
                print(
                    f"[fence] outer fence + {len(obstacle_polygons)} obstacle(s) built"
                )

                selected_ids = parameters.get("ids", [])
                all_uav_ids = (
                    selected_ids
                    if selected_ids
                    else list(self.object_registry.ids_by_type(UAV))
                )
                print(f"[fence] checking uav ids: {all_uav_ids}")

                in_obstacle_zone = False
                for uav_id in all_uav_ids:
                    uav = self.find_uav_by_id(uav_id)
                    if uav:
                        check = validator.is_point_inside(
                            (uav.status.position.lat, uav.status.position.lon),
                            obstacles=obstacle_polygons,
                        )
                        if check == "in_obstacle":
                            in_obstacle_zone = True
                            break

                if in_obstacle_zone:
                    print("[fence] rejected: uav inside obstacle zone")
                    result = "in_obstacle"
                else:
                    print("[fence] calling process_fence()...")
                    generated_origin = process_fence(coords, label)
                    print(f"[fence] rectangles.yaml written, origin={generated_origin}")
                    # With a node table (separate swarm computers) the swarm runs
                    # on them: never start a second one on this machine.
                    if SWARM_ROUTER.legacy and not is_server_running(
                        "medur_fixed_wing.exe"
                    ):
                        print("[fence] swarm script not running, launching...")
                        run_server_exe()

                    # Step 2: build/cache the terrain elevation grid for the
                    # Origin operating area (the outer fence polygon). Fired
                    # in the background so it never delays this response --
                    # same relationship the SRTM tile pre-fetch in Step 1 has
                    # to the "Set Origin" request on the frontend side.
                    from flockwave.server.ext.terrain import (
                        generate_terrain_grid_for_origin,
                    )

                    outer_polygon = coords[label.index("outer")]
                    self.run_in_background(
                        generate_terrain_grid_for_origin,
                        self,
                        outer_polygon,
                        generated_origin,
                        protected=True,
                    )

                    result = coords
            except Exception:
                print("[fence] EXCEPTION while handling fence message:")
                traceback.print_exc()
                result = "error"

        if msg == "home":
            # was `parameters.pop()` with no key, which always raised TypeError.
            # rtl_height is validated but, as before, not used by home_socket().
            rtl_height, home_error = parse_rtl_height(parameters)
            # Home flies the commanded height, so it needs one like any other.
            result = home_error or await height_refusal() or home_socket()

        if msg == "share_data":
            result = share_data_func()

        if msg == "disperse":
            result = await height_refusal() or disperse_socket()

        if msg == "check_origin":
            # Read-only status query the UI sends once on connect so it can
            # warn the operator immediately after a server restart, instead
            # of only finding out origin is unset when a command bounces.
            result = "origin_not_set" if get_origin() is None else "origin_set"

        if msg == "search":
            if get_origin() is None:
                print("[origin reminder] Set Origin/Geofence before sending search")
                result = "origin_not_set"
            elif refused := await height_refusal(parameters.get("ids")):
                result = refused
            elif refused := fence_guard.check_areas(
                [[p[1], p[0]] for p in (parameters.get("coords") or [])[:1]],
                parameters.get("coverage"),
                "search",
            ):
                print("[fence-guard]", refused)
                result = refused
            else:
                # requested_ids non-empty means the operator targeted a specific
                # UAV subset -- skip stop_socket() (broadcasts stop to everyone)
                # so the rest of the swarm's current mission is left alone, and
                # size the search grid for just that subset instead of every
                # connected UAV.
                requested_ids = [int(uav_id) for uav_id in parameters.get("ids", [])]
                ids = requested_ids or [
                    int(uav_id) for uav_id in app.object_registry.ids_by_type(UAV)
                ]
                if not requested_ids:
                    stop_socket()
                    await sleep(1)
                points = parameters.get("coords")
                gridSpacing = parameters.get("gridSpacing")
                coverage = parameters.get("coverage")
                path, time_min = search_socket(
                    points, gridSpacing, coverage, ids, poses=app.lane_entry_poses()
                )
                result = path
                response.body["time"] = time_min
                # Tags each drone's path with its actual UAV id (path[i] is
                # assumed to correspond to ids[i], same order both were
                # generated in) so the UI can merge this into a per-UAV
                # overlay instead of replacing whatever other UAVs are
                # currently showing -- separate from "message"/"result"
                # above so nothing that already reads that field breaks.
                response.body["missionByUav"] = {
                    str(uav_id): path[i]
                    for i, uav_id in enumerate(ids)
                    if i < len(path)
                }

        if msg == "aggregate":
            result = await height_refusal() or aggregate_socket()

        if msg == "different":  # TODO
            ids = parameters.get("ids")
            from .socket.globalVariable import changeAlts

            # No terrain check on this command: medur_swarm/terrain_gate.py is
            # currently not called. Terrain safety is only the map overlay
            # (terrain_safety.py).
            swarm_state = await master_snapshot()  # UAVs it flies, for ids == []
            # Same rule as the swarm computer (medur_swarm/heights.py): base +
            # step * position in the selection sorted by UAV id; nothing
            # selected = every UAV the master flies.
            data = height_guard.ladder(
                parameters.get("alt"), parameters.get("alt_diff"), ids, swarm_state
            )
            print("[altitude] different:", height_guard.describe(data))
            result = different_alt_socket(
                parameters.get("alt"), parameters.get("alt_diff"), ids
            )
            # Only once the swarm computer has acknowledged it.
            if not delivery_failures:
                height_guard.note_heights(data, (swarm_state or {}).get("uav_ids"))
                response.body["heights"] = {str(u): h for u, h in data.items()}
            if data:
                newalts = changeAlts(data)

        if msg == "same":  # TODO
            # Terrain safety follows the GCS "Calculate" altitude and telemetry
            # (terrain_safety.py); an altitude change is picked up from telemetry.
            result = same_alt_socket(parameters["same_alt"])
            if not delivery_failures:
                height_guard.note_same(parameters["same_alt"])

        if msg == "clear_csv":
            result = clear_csv()

        if msg == "return":
            result = return_socket()

        if msg == "specific_bot_goal":
            result = await height_refusal(
                [parameters["uav"]]
            ) or specific_bot_goal_socket(parameters["uav"], parameters["goal"])

        if msg == "goal":
            # Every UAV circles the final point at its OWN WP_LOITER_RAD, read
            # from the aircraft now (as for "autogoal") -- not the radius typed
            # in the GCS, which may be 0 or an old value. The largest one read
            # is what the fence check and the message carry.
            snapshot = None
            goal_radius = None
            if get_origin() is None:
                print("[origin reminder] Set Origin/Geofence before sending goal")
                result = "origin_not_set"
            elif refused := height_guard.check(
                parameters.get("ids"), snapshot := await master_snapshot()
            ):
                result = refused
            elif (
                refused := (
                    read := await read_aircraft_radii(parameters.get("ids"), snapshot)
                )[2]
            ):
                print("[goal]", refused)  # nothing is sent, not even stop
                result = refused
            elif refused := fence_guard.check_points(
                [[p[1], p[0]] for p in parameters.get("coords") or []], "goal"
            ) or fence_guard.check_loiter(
                # only the final point is loitered around; earlier ones are flown through
                [[p[1], p[0]] for p in (parameters.get("coords") or [])[-1:]],
                (goal_radius := max(abs(r) for r in read[1].values())),
                "final goal",
            ):
                print("[fence-guard]", refused)  # nothing is sent, not even stop
                result = refused
            else:
                # requested_ids non-empty means the operator targeted a specific
                # UAV subset (e.g. just UAV3) rather than the whole swarm -- in
                # that case skip stop_socket(), which broadcasts a stop to every
                # connected vehicle, so the rest of the swarm's current mission
                # is left alone. The swarm computer's goal-task runner handles
                # this subset concurrently instead of preempting anything.
                requested_ids = [int(uav_id) for uav_id in parameters.get("ids", [])]
                if not requested_ids:
                    stop_socket()
                    await sleep(1)
                dir = parameters.get("Direction", "")
                direction = (
                    1 if parameters.get("Direction", "").lower().startswith("c") else -1
                )
                # No terrain check on this command, here or on the swarm computer:
                # medur_swarm/terrain_gate.py is currently not called (see
                # tasks/goal.py). Terrain safety is only the map overlay
                # (terrain_safety.py).
                # The radius field > 0 is what makes the swarm circle at the
                # goal (a Guided Plan WAYPOINT sends 0 to fly through), so the
                # GCS Goal always circles, even with the GCS radius at 0. The
                # circle itself is each UAV's own WP_LOITER_RAD on the swarm;
                # this number (the largest radius read) is not its size.
                result = goal_socket(
                    parameters.get("coords"),
                    direction,
                    goal_radius,
                    requested_ids,
                )
                if result is True:  # these UAVs are no longer on auto-goal
                    autogoal_radius.forget(requested_ids or None)

        if msg == "autogoal":
            # "Automate Goals" button -- same front end as "goal" (one
            # drawn point, the selected UAV subset, the Swarm-UAVs loiter
            # radius/direction) plus a bearing and a safety margin from the
            # panel. The swarm computer turns the single point into one
            # non-overlapping loiter circle per UAV along that bearing.
            # Each UAV's circle uses its OWN loiter radius and direction, read
            # once from the aircraft now (autogoal_radius.py), not the radius
            # typed in the GCS. All targets are read at the same time.
            snapshot = None
            if get_origin() is None:
                print("[origin reminder] Set Origin/Geofence before sending autogoal")
                result = "origin_not_set"
            elif refused := height_guard.check(
                parameters.get("ids"), snapshot := await master_snapshot()
            ):
                result = refused
            else:
                requested_ids = [int(uav_id) for uav_id in parameters.get("ids", [])]
                # Swarm slot order (the master's own list), as the swarm lays
                # the circles out; an empty selection means every UAV it flies.
                targets = [
                    u
                    for u in height_guard._ints(snapshot.get("uav_ids"))
                    if not requested_ids or u in requested_ids
                ]
                uavs_by_id = {}
                for uav_id in self.object_registry.ids_by_type(UAV):
                    try:
                        uavs_by_id[int(uav_id)] = self.find_uav_by_id(uav_id)
                    except (TypeError, ValueError):
                        pass
                if not targets:
                    radii, refused = None, autogoal_radius.refusal(
                        "none of the selected UAVs is flown by the swarm"
                    )
                else:
                    radii, refused = await autogoal_radius.read_loiter_radii(
                        uavs_by_id, targets
                    )
                bearing = parameters.get("automateBearing", 90)
                margin = parameters.get("automateSafetyMargin", 50)
                if refused:
                    print("[autogoal]", refused)  # nothing is sent, not even stop
                    result = refused
                elif refused := fence_guard.check_autogoal(
                    parameters.get("coords"),
                    len(targets),
                    autogoal_radius.radii_in_order(radii, targets),
                    bearing,
                    margin,
                ):
                    print("[fence-guard]", refused)
                    result = refused
                else:
                    gui_coords = copy.deepcopy(parameters.get("coords"))
                    if not requested_ids:
                        stop_socket()
                        await sleep(1)
                    direction = (
                        1
                        if parameters.get("Direction", "").lower().startswith("c")
                        else -1
                    )
                    result = autogoal_socket(
                        parameters.get("coords"),
                        direction,
                        autogoal_radius.radius_table(radii, targets),
                        requested_ids,
                        bearing,
                        margin,
                    )
                    if result is True:
                        autogoal_radius.remember(
                            gui_coords, targets, radii, bearing, margin
                        )

        if msg == "home_goto":
            result = await height_refusal() or home_goto_socket()

        if msg == "plot":
            result = airport_selection(
                parameters["location"].capitalize()
                + str("_")
                + parameters["runwayName"].lower()
            )

        if msg == "log":
            result = fetch_file_content(get_log_file_path())

        # No stop before adding/removing a UAV: the swarm applies it to the
        # running mission and only the added/removed UAV is affected
        # (medur_swarm/uav/topology.py). A stop here ended the mission for
        # every UAV.
        # `result` is True only once the swarm ACKed the command. The UAV's
        # swarm-link flag (purple "excluded" state in the GUI) is NOT changed
        # here: it changes when the swarm reports that it really removed / added
        # the UAV (see _apply_swarm_link_from_status). A failed delivery is also
        # reported to the GUI through the "delivery" field of the response.
        if msg == "remove_link":
            uav = int(parameters.get("id"))
            result = mavlink_remove(uav)

        if msg == "add_link":
            uav = int(parameters.get("id"))
            result = mavlink_add(uav)

        if msg == "remove_uav":
            result = bot_remove(int(parameters.get("ids")[0]))

        if msg == "landing":
            stop_socket()
            await sleep(1)
            result = landing_mission_send(parameters.get("mission"))

        # "navigate" isn't needed for this mission -- disabled front-to-back
        # (button removed in GCS-live's SwarmPanel.jsx; handler commented
        # out here). Left in place rather than deleted in case it's needed
        # again later.
        # if msg == "navigate":
        #     if get_origin() is None:
        #         print("[origin reminder] Set Origin/Geofence before sending navigate")
        #         result = "origin_not_set"
        #     else:
        #         print("............................")
        #         stop_socket()
        #         await sleep(1)
        #         center_latlon = parameters.get("coords")
        #         gridSpacing = parameters.get("gridSpacing")
        #         coverage = parameters.get("coverage")
        #         requested_ids = [int(uav_id) for uav_id in (parameters.get("ids") or [])]
        #         ids = requested_ids or [
        #             int(uav_id) for uav_id in app.object_registry.ids_by_type(UAV)
        #         ]
        #         path, time = navigate(center_latlon, gridSpacing, coverage, ids)
        #         result = path
        #         response.body["time"] = time
        #         response.body["missionByUav"] = {
        #             str(uav_id): path[i]
        #             for i, uav_id in enumerate(ids or [])
        #             if i < len(path)
        #         }

        if msg == "loiter":
            if refused := await height_refusal():
                result = refused
            else:
                stop_socket()
                await sleep(1)
                center_latlon = parameters.get("coords")
                direction = (
                    1 if parameters.get("direction", "").lower().startswith("a") else -1
                )
                result = loiter(center_latlon, direction)

        if msg == "skip":
            point = parameters.get("skip_waypoint")
            result = skip_point(point)

        if msg == "landingmission":
            from .VTOL import landing_main
            from .socket.globalVariable import getAlts

            stop_socket()
            await sleep(1)
            landingMission = parameters.get("landing")
            selectedIds = parameters.get("ids")
            uavs = {}

            for uav_id in selectedIds:
                uav = self.find_uav_by_id(uav_id)
                if uav:
                    uavs[uav_id] = uav

            result = await landing_main(landingMission, len(selectedIds), uavs)

        if msg == "groupsplit":
            if get_origin() is None:
                result = "no_fence_drawn"
            elif refused := await height_refusal(parameters.get("ids")):
                result = refused
            elif refused := fence_guard.check_areas(
                [[p[1], p[0]] for p in parameters.get("coords") or []],
                parameters.get("coverage"),
                "split",
            ):
                print("[fence-guard]", refused)
                result = refused
            else:
                import traceback

                try:
                    coords = parameters.get("coords")
                    selectedIds = [int(uav_id) for uav_id in parameters.get("ids")]
                    log.warning(coords)
                    gridSpacing = parameters.get("gridSpacing")
                    coverage = parameters.get("coverage")
                    print(
                        f"[groupsplit] coords={coords} ids={selectedIds} grid={gridSpacing} coverage={coverage}"
                    )
                    # Subset gate: the selection must be a non-empty subset of the
                    # currently-connected UAVs -- it no longer has to be all of
                    # them, so a 2-of-3 split leaves the 3rd UAV free for a
                    # separate command (goal/search/another split) afterward.
                    connected_ids = {
                        int(uav_id) for uav_id in self.object_registry.ids_by_type(UAV)
                    }
                    # Only broadcast stop (affects every connected UAV) when this
                    # split actually covers the whole swarm -- a partial subset
                    # must leave everyone else's current mission alone.
                    if set(selectedIds) == connected_ids:
                        stop_socket()
                        await sleep(1)
                    if not selectedIds or not set(selectedIds).issubset(connected_ids):
                        print(
                            f"[groupsplit] rejected: selection {set(selectedIds)} not a subset of connected {connected_ids}"
                        )
                        result = "uav_selection_mismatch"
                    else:
                        result = splitmission(
                            center_latlon=coords,
                            uavs=selectedIds,
                            coverage=coverage,
                            gridspace=gridSpacing,
                            poses=self.lane_entry_poses(),
                        )
                        response.body["missionByUav"] = {
                            str(uav_id): result[i]
                            for i, uav_id in enumerate(selectedIds)
                            if i < len(result)
                        }
                        print("[groupsplit] splitmission() returned, UDP sent")
                except Exception:
                    print("[groupsplit] EXCEPTION:")
                    traceback.print_exc()
                    result = "error"

        if msg == "spificsplit":
            if get_origin() is None:
                result = "no_fence_drawn"
            else:
                import traceback

                try:
                    group = parameters.get("groups")
                    coverage = parameters.get("coverage")
                    gridSpacing = parameters.get("gridSpacing")
                    sam = dict(group)
                    latlon = []
                    uavs = []
                    print(group)
                    for key, value in sam.items():
                        keys = key.split(",")
                        latlon.append([float(keys[0]), float(keys[1])])
                        for i in range(len(value)):
                            value[i] = int(value[i])
                        uavs.append(value)
                    print(
                        f"[spificsplit] latlon={latlon} uavs={uavs} grid={gridSpacing} coverage={coverage}"
                    )
                    # Subset gate: assigned UAVs must be a non-empty subset of
                    # the connected UAVs and each UAV assigned to at most one
                    # group -- they no longer have to cover every connected
                    # UAV, so some can be left out for a separate command.
                    assigned_ids = [uav_id for grp in uavs for uav_id in grp]
                    connected_ids = {
                        int(uav_id) for uav_id in self.object_registry.ids_by_type(UAV)
                    }
                    # Group centres arrive as [lat, lon]; refuse before anything is sent.
                    refused = await height_refusal(
                        assigned_ids
                    ) or fence_guard.check_areas(latlon, coverage, "split")
                    if refused:
                        print("[spificsplit] refused:", refused)
                    # Only broadcast stop (affects every connected UAV) when this
                    # assignment actually covers the whole swarm.
                    if not refused and set(assigned_ids) == connected_ids:
                        stop_socket()
                        await sleep(1)
                    if refused:
                        result = refused
                    elif (
                        not assigned_ids
                        or len(assigned_ids) != len(set(assigned_ids))
                        or not set(assigned_ids).issubset(connected_ids)
                    ):
                        print(
                            f"[spificsplit] rejected: assignment {assigned_ids} not a valid subset of connected {connected_ids}"
                        )
                        result = "uav_coverage_mismatch"
                    else:
                        path, time = specificsplit(
                            latlon,
                            uavs,
                            gridSpacing,
                            coverage,
                            poses=self.lane_entry_poses(),
                        )
                        print("[spificsplit] specificsplit() returned, UDP sent")
                        result = path
                        response.body["time"] = time
                        # Assumes path[i] corresponds to assigned_ids[i] (flattened
                        # group order) -- same one-file-per-UAV convention the
                        # swarm computer already uses (uav_{id}_path.csv). Please
                        # verify this pairing on the bench.
                        response.body["missionByUav"] = {
                            str(uav_id): path[i]
                            for i, uav_id in enumerate(assigned_ids)
                            if i < len(path)
                        }
                except Exception:
                    print("[spificsplit] EXCEPTION:")
                    traceback.print_exc()
                    result = "error"

        if msg == "startsimulation":
            from .swarm_autoscript import is_server_running
            from .simulation_autoscript import simulation_exe
            from .swarm_network_ip import NetworkIP

            if is_server_running("sim_launcher.exe"):
                result = "Already Simulation Running"
            else:
                coords = parameters.get("coords")
                lon, lat = coords[0]
                simulation_exe(
                    count=parameters.get("simNoUAVs"),
                    spacing=parameters.get("simSpacing"),
                    home_lat=lat,
                    home_lon=lon,
                    # Same address the swarm program listens on (its
                    # connection.py uses NetworkIP.get_ip() too).
                    server_address=NetworkIP.get_ip(),
                    row=parameters.get("simRow"),
                    col=parameters.get("simColumn"),
                    pattern=parameters.get("simPattern"),
                    vehicle=parameters.get("simVehicle", "plane"),
                )
                result = True

        if msg == "endsimulation":
            from .simulation_autoscript import stop_simulation

            stop_simulation()
            result = True

        response.body["message"] = result
        response.body["method"] = msg
        if delivery_failures:
            # The swarm computer never ACKed (or refused) at least one command
            # this request sent -- say so instead of reporting success.
            response.body["delivery"] = {"ok": False, "failures": delivery_failures}
            print(
                "[swarm_link] request %r not fully delivered: %s"
                % (msg, delivery_failures)
            )

        return response

    outer_boundary = []

    def set_outer_boundary(boundary):
        global outer_boundary
        outer_boundary = boundary

    def get_outer_boundary():
        global outer_boundary
        return outer_boundary

    def lane_entry_poses(self):
        """{UAV id: (lat, lon, heading deg)} from live telemetry, for the
        lane start-end decision of search / split / specific split
        (lane_entry.py). UAVs without a position are left out."""
        poses = {}
        for uav_id in self.object_registry.ids_by_type(UAV):
            uav = self.find_uav_by_id(uav_id)
            try:
                position = uav.status.position
                poses[int(uav_id)] = (
                    position.lat,
                    position.lon,
                    uav.status.heading,
                )
            except Exception:
                continue
        return poses

    async def push_takeoff_heights(self, heights):
        """Sends {UAV id: takeoff height} of this takeoff to every swarm node
        (master and standbys, so a new master knows them too)."""
        import json

        import trio

        payload = "takeoff_heights," + json.dumps(
            {str(uav_id): height for uav_id, height in heights.items()}
        )
        results = await trio.to_thread.run_sync(SWARM_ROUTER.send_all, payload)
        failed = {node: why for node, why in results.items() if why is not True}
        if failed or not results:
            log.warning(
                f"Takeoff heights not delivered to swarm node(s) {failed or 'none'}: "
                "UAVs of this takeoff take swarm commands only once in GUIDED"
            )

    async def _goto_first_guided_point(self, uav_id, slot, res, heights):
        """Waits for ONE UAV to reach ITS OWN takeoff height, then sends it to
        its own first guided point.

        One of these runs per UAV, so each transitions the moment it is at its
        own height: with heights 50 / 60 / 70 the UAV at 50 m goes as soon as
        it is there instead of holding until the highest has finished climbing.

        Never raises: a fault here must not cancel the sibling tasks watching
        the other UAVs of the same takeoff.
        """
        # A UAV that has not reached its height by now is not going to without
        # help (failed climb, lost telemetry). Give up watching rather than
        # leave a task polling for the rest of the server's life.
        climb_timeout_s = 180

        try:
            uav = self.find_uav_by_id(uav_id)
            # Skip a UAV whose height / waypoint is missing instead of raising:
            # one unknown id must not abort the climb of every OTHER UAV.
            if uav is None:
                print(f"[check_height] skipping unknown UAV id {uav_id!r}")
                return

            key = int(uav.id)
            if key not in heights:
                print(f"[check_height] skipping UAV {key}: no takeoff height")
                return

            # i-th selected UAV -> i-th generated point (there is one point per
            # selected UAV), not a fixed slot by id: with a selection other than
            # UAVs 1..N the slot fell outside the generated points and the UAV
            # was skipped.
            if not (0 <= slot < len(res)):
                print(
                    f"[check_height] skipping UAV {key}: position {slot} "
                    f"outside the {len(res)} generated waypoints"
                )
                return

            height = heights[key]
            reached = False
            with move_on_after(climb_timeout_s):
                while True:
                    # Tolerate a telemetry gap: no fix yet simply means not
                    # there yet, it must not drop this UAV out of the takeoff.
                    position = uav.status.position
                    ahl = position.ahl if position is not None else None
                    if ahl is not None and ahl > height - 1:
                        reached = True
                        break
                    await sleep(0.5)

            if not reached:
                print(
                    f"[check_height] UAV {key} did not reach {height} m within "
                    f"{climb_timeout_s} s -- not sent to its guided point"
                )
                return

            coords = GPSCoordinate(lat=res[slot][0], lon=res[slot][1], ahl=height)
            await uav.driver._send_fly_to_target_signal_single(uav, coords)
            print(f"[check_height] UAV {key} reached {height} m -> guided point")
        except Exception as e:
            log.warning(f"[check_height] UAV {uav_id}: {e!r}")

    async def check_height(self, ids, res):
        """Sends each UAV to its first guided point at takeoff_alt + slot *
        alt_diff, both entered by the operator at takeoff.

        Each UAV is watched independently and leaves as soon as it is at its
        own height; it does not wait for the rest of the batch.
        """
        from .socket.globalVariable import get_vtol_takeoff_height

        # {UAV id: height} of THIS takeoff. Kept here: a later takeoff replaces
        # the table, not this one.
        heights = get_vtol_takeoff_height()

        async with open_nursery() as nursery:
            for slot, uav_id in enumerate(ids):
                nursery.start_soon(
                    self._goto_first_guided_point, uav_id, slot, res, heights
                )

    async def dispatch_to_uavs(
        self, message: FlockwaveMessage, sender: Client
    ) -> FlockwaveMessage:
        """Dispatches a message intended for multiple UAVs to the appropriate
        UAV drivers.

        Parameters:
            message: the message that contains a request that is to be forwarded
                to multiple UAVs. The message is expected to have an ``ids``
                property that lists the UAVs to dispatch the message to.
            sender: the client that sent the message

        Returns:
            a response to the original message that lists the IDs of the UAVs
            for which the message has been sent successfully and also the IDs of
            the UAVs for which the dispatch failed (in the ``success`` and
            ``failure`` keys).
        """
        # Create the response
        response = self.message_hub.create_response_or_notification(
            body={}, in_response_to=message
        )
        # Process the body
        parameters = dict(message.body)
        message_type = parameters.pop("type")
        uav_ids: Sequence[str] = parameters.pop("ids", ())
        transport: Any = parameters.get("transport")

        if message_type == "X-UAV-TAKEOFF":
            from .socket.globalVariable import update_Takeoff_Alt

            alt = parameters.pop("alt")
            # Refused here, before the takeoff is sent: the first guided point
            # has no default height (e.g. a GCS older than this input).
            alt_diff = parameters.pop("alt_diff", None)
            if not isinstance(alt_diff, (int, float)) or alt_diff < 0:
                log.error(f"X-UAV-TAKEOFF: unusable height difference {alt_diff!r}")
                raise ValueError("Takeoff needs a height difference of 0 or more")
            update_Takeoff_Alt(alt)
            from .socket.globalVariable import generate_heights

            takeoff_heights = generate_heights(alt, uav_ids, alt_diff)
            # Every swarm computer learns each UAV's takeoff height: a UAV is
            # included in swarm commands only once it is there (or in GUIDED),
            # so one still climbing never inherits another UAV's goal.
            # In the background: a slow swarm link must not delay the takeoff.
            self.run_in_background(
                self.push_takeoff_heights, dict(takeoff_heights), protected=True
            )

            # Terrain safety: Takeoff only flies. The safety altitude comes from
            # the GCS "Calculate" button (X-TERRAIN-CALC-REQ, ext/terrain.py)
            # and, once airborne, from telemetry -- see terrain_safety.py.
            point = parameters.pop("coords")
            # A client may send the coordinates as strings (a marker restored
            # from persisted GCS state does). The VTOL math below multiplies
            # them by a float, and a str is a sequence, so that raises
            # "can't multiply sequence by non-int" instead of coercing.
            try:
                point = [float(c) for c in point]
            except (TypeError, ValueError):
                log.error(f"X-UAV-TAKEOFF: unusable coords {point!r}")
                raise
            log.warning(str(point))
            from .VTOL.new_left import generate_XY_Positions

            res = generate_XY_Positions(len(uav_ids), 100, 0, point)
            uav_ids = sorted(uav_ids, key=int)
            log.warning(str(res))
            # protected=True: a fault in this per-sortie helper is logged and
            # swallowed instead of cancelling the application's main nursery.
            # Without it a single bad lookup here terminates the whole server,
            # which drops every UAV -- see the KeyError guarded above.
            self.run_in_background(
                self.check_height,
                uav_ids,
                res,
                protected=True,
            )

        # Sort the UAVs being targeted by drivers. If `transport` is a
        # TransportOptions object and it indicates that we should ignore the
        # UAV IDs, get hold of all registered UAV drivers as well and extend
        # the uavs_by_drivers dict

        uavs_by_drivers = self.sort_uavs_by_drivers(uav_ids, response)

        if transport and isinstance(transport, dict) and transport.get("ignoreIds"):
            # TODO(ntamas): we do not have legitimate ways to communicate an
            # error back from a driver if the driver has no associated UAVs.
            for driver in self.uav_driver_registry:
                if driver not in uavs_by_drivers:
                    uavs_by_drivers[driver] = []

        # Find the method to invoke on the driver
        method_name, transformer = UAV_COMMAND_HANDLERS.get(message_type, NULL_HANDLER)
        # Transform the incoming arguments if needed before sending them
        # to the driver method
        parameters = transform_message_body(transformer, parameters)
        # Ask each affected driver to send the message to the UAV
        for driver, uavs in uavs_by_drivers.items():
            # Look up the method in the driver
            common_error, results = None, None
            try:
                method = getattr(driver, method_name)  # type: ignore
            except (AttributeError, RuntimeError, TypeError) as ex:
                common_error = "Operation not supported"
                method = None

            # Execute the method and catch all runtime errors
            if method is not None:
                try:
                    results = method(uavs, **parameters)
                except NotImplementedError:
                    common_error = "Operation not implemented"
                except NotSupportedError:
                    common_error = "Operation not supported"
                except Exception as ex:
                    common_error = "Unexpected error: {0}".format(ex)
                    log.exception(ex)

            # Update the response
            if common_error is not None:
                for uav in uavs:
                    response.add_error(uav.id, common_error)
            else:
                if isawaitable(results):
                    # Results are produced by an async function; we have to wait
                    # for it
                    # TODO(ntamas): no, we don't have to wait for it; we have
                    # to create a receipt for each UAV and then send a response
                    # now
                    try:
                        results = await results
                    except RuntimeError as ex:
                        # this is probably okay
                        results = ex
                    except Exception as ex:
                        # this is unexpected; let's log it
                        results = ex
                        log.exception(ex)

                if isinstance(results, Exception):
                    # Received an exception; send it back for all UAVs
                    for uav in uavs:
                        response.add_error(uav.id, str(results))
                elif not isinstance(results, dict):
                    # Common result has arrived, send it back for all UAVs
                    for uav in uavs:
                        response.add_result(uav.id, results)
                else:
                    # Results have arrived for each UAV individually, process them
                    for uav, result in results.items():
                        if isinstance(result, Exception):
                            response.add_error(uav.id, str(result))
                        elif isawaitable(result) or isasyncgen(result):
                            cmd_manager = self.command_execution_manager
                            receipt = cmd_manager.new(client_to_notify=sender.id)
                            response.add_receipt(uav.id, receipt)
                            response.when_sent(
                                cmd_manager.mark_as_clients_notified, receipt.id, result
                            )
                        else:
                            response.add_result(uav.id, result)
        return response

    def find_uav_by_id(
        self,
        uav_id: str,
        response: Optional[Union[FlockwaveResponse, FlockwaveNotification]] = None,
    ) -> Optional[UAV]:
        """Finds the UAV with the given ID in the object registry or registers
        a failure in the given response object if there is no UAV with the
        given ID.

        Parameters:
            uav_id: the ID of the UAV to find
            response: the response in which the failure can be registered

        Returns:
            the UAV with the given ID or ``None`` if there is no such UAV
        """
        return find_in_registry(
            self.object_registry,
            uav_id,
            predicate=is_uav,
            response=response,
            failure_reason="No such UAV",
        )  # type: ignore

    @property
    def num_clients(self) -> int:
        """The number of clients connected to the server."""
        return self.client_registry.num_entries

    def resume_async_operations(
        self,
        receipt_ids: Iterable[str],
        values: dict[str, Any],
        in_response_to: FlockwaveMessage,
    ) -> FlockwaveResponse:
        """Handles a request to resume one or more pending asynchronous operations,
        identified by their receipt IDs.

        Parameters:
            receipt_ids: the receipt IDs of the suspended asynchronous operations
            values: mapping from receipt IDs to the values to send back into
                the suspended asynchronous operations
            in_response_to: the message that the constructed message will
                respond to
        """
        response = self.message_hub.create_response_or_notification(
            body={}, in_response_to=in_response_to
        )
        valid_ids: list[str] = []

        if not isinstance(values, dict):
            for receipt_id in receipt_ids:
                response.add_error(receipt_id, "invalid values")
            return response

        manager = self.command_execution_manager

        for receipt_id in receipt_ids:
            if manager.is_valid_receipt_id(receipt_id):
                receipt = manager.find_by_id(receipt_id)
                if receipt.is_suspended:
                    valid_ids.append(receipt_id)
                    response.add_success(receipt_id)
                else:
                    response.add_error(receipt_id, "command is not suspended")
            else:
                response.add_error(receipt_id, "no such receipt")

        for receipt_id in valid_ids:
            manager.resume(receipt_id, values.get(receipt_id))

        return response

    def request_to_send_SYS_MSG_message(
        self,
        message: str,
        *,
        severity: Severity = Severity.INFO,
        sender: Optional[str] = None,
        timestamp: Optional[int] = None,
    ):
        """Requests the application to send a SYS-MSG message to the connected
        clients with the given message body, severity, sender ID and timestamp.
        The application may send the message immediately or opt to delay it a
        bit in order to ensure that SYS-MSG notifications are not emitted too
        frequently.

        Parameters:
            message: the body of the message
            severity: the severity level of the message
            sender: the ID of the object that the message originates from if
                the server is relaying messages from an object that it manages
                (e.g. an UAV), or `None` if the server sends the message on its
                own
            timestamp: the timestamp of the message; `None` means that the
                timestamp is not relevant and it will be omitted from the
                generated message
        """
        entry = LogMessage(
            message=message, severity=severity, sender=sender, timestamp=timestamp
        )
        self.rate_limiters.request_to_send("SYS-MSG", entry)

    def request_to_send_UAV_INF_message_for(self, uav_ids: Iterable[str]) -> None:
        """Requests the application to send an UAV-INF message that contains
        information regarding the UAVs with the given IDs. The application
        may send the message immediately or opt to delay it a bit in order
        to ensure that UAV-INF notifications are not emitted too frequently.

        Parameters:
            uav_ids: list of UAV IDs
        """
        uav_ids = list(uav_ids)
        self.rate_limiters.request_to_send("UAV-INF", uav_ids)

        # Terrain safety: telemetry changed for these UAVs (event-driven, no
        # polling; returns at once unless something needs tracking).
        from .terrain_safety import on_uav_status_updated

        on_uav_status_updated(self, uav_ids)

    async def run(self) -> None:
        self.run_in_background(self.command_execution_manager.run)
        self.run_in_background(self.message_hub.run)
        self.run_in_background(self.rate_limiters.run)
        self._report_swarm_command_status_to_clients()
        return await super().run()

    # Swarm command statuses shown to the operator, and how. "started" and
    # "running" are progress only; "rejected" is already reported as a
    # delivery failure in the response to the request that sent it.
    _SWARM_STATUS_SEVERITY = {
        "received": Severity.INFO,
        "completed": Severity.INFO,
        "superseded": Severity.WARNING,
        "discarded": Severity.WARNING,
        "preempted": Severity.WARNING,
        "cancelled": Severity.WARNING,
        "interrupted": Severity.WARNING,
        "failed": Severity.ERROR,
        "error": Severity.ERROR,
    }

    def _report_swarm_command_status_to_clients(self) -> None:
        """Turns every swarm command status change (swarm_link) into a SYS-MSG
        notification, so the GUI shows each command the swarm computer
        received and any failure or exception it reported."""
        import trio

        from . import swarm_link

        token = trio.lowlevel.current_trio_token()

        def send(entry: dict) -> None:
            # Runs on the trio thread; an exception here would crash trio
            try:
                self._send_swarm_command_status(entry)
            except Exception as e:
                print("[swarm_link] could not report command status:", repr(e))

        def on_status(entry: dict) -> None:
            # Statuses arrive on swarm_link's reader threads and on the worker
            # threads of send_all(), while the trio thread may be blocked
            # waiting for those very threads (send_all, an ACK wait). So only
            # queue the SYS-MSG for the trio thread, never wait for it: a
            # blocking trio.from_thread.run_sync() here deadlocked the server
            # when a geofence was sent to a swarm that ACKed instantly.
            token.run_sync_soon(send, entry)

        swarm_link.on_command_status = on_status

    def _apply_swarm_link_from_status(self, entry: dict) -> None:
        """Updates the swarm-link flag of a UAV when the swarm reports that it
        finished a ``remove,N`` / ``add,N`` command. Only "completed" and
        "running" mean the change really happened; "failed", "rejected", etc.
        leave the flag as it was (and are reported to the GUI as errors)."""
        if entry.get("status") not in ("completed", "running"):
            return
        match = re.fullmatch(r"(add|remove),\s*(\d+)", entry.get("cmd") or "")
        if not match:
            return

        linked = match.group(1) == "add"
        number = int(match.group(2))
        for uav_id in list(self.object_registry.ids_by_type(UAV)):
            try:
                if int(uav_id) != number:
                    continue
            except ValueError:
                continue
            uav = self.find_uav_by_id(uav_id)
            if uav is not None and uav.set_swarm_link(linked):
                self.request_to_send_UAV_INF_message_for([uav_id])

    def _send_swarm_command_status(self, entry: dict) -> None:
        from .swarm_link import LEGACY_NODE

        self._apply_swarm_link_from_status(entry)

        status = entry.get("status")
        severity = self._SWARM_STATUS_SEVERITY.get(status)
        if severity is None:
            return
        cmd = entry.get("cmd") or ""
        name = re.split(r"[_,{\[ ]", cmd, maxsplit=1)[0] or cmd
        node = entry.get("node")
        where = "swarm" if node == LEGACY_NODE else f"swarm node UAV {node}"
        why = entry.get("why")
        self.request_to_send_SYS_MSG_message(
            f"{where}: '{name}' {status.upper()}" + (f": {why}" if why else ""),
            severity=severity,
        )

    def sort_uavs_by_drivers(
        self, uav_ids: Iterable[str], response: Optional[FlockwaveResponse] = None
    ) -> dict[UAVDriver, list[UAV]]:
        """Given a list of UAV IDs, returns a mapping that maps UAV drivers
        to the UAVs specified by the IDs.

        Parameters:
            uav_ids: list of UAV IDs
            response: optional response in which UAV lookup failures can be
                registered

        Returns:
            mapping of UAV drivers to the UAVs that were selected by the given UAV IDs
        """
        result: defaultdict[UAVDriver, list[UAV]] = defaultdict(list)
        for uav_id in uav_ids:
            uav = self.find_uav_by_id(uav_id, response)
            if uav:
                result[uav.driver].append(uav)
        return result

    def _create_components(self) -> None:
        # Register skybrush.server.ext as an entry point group that is used to
        # discover extensions
        self.extension_manager.module_finder.add_entry_point_group(
            "skybrush.server.ext"
        )

        # Log requests to restart an extension
        self.extension_manager.restart_requested.connect(
            self._on_restart_requested, sender=self.extension_manager
        )

        # Create an object that can be used to get hold of commonly used
        # directories within the app
        self.dirs = AppDirs("XAG-Live Live", "Fixedwing VTOL")

        # Create an object to hold information about all the registered
        # communication channel types that the server can handle
        self.channel_type_registry = ChannelTypeRegistry()

        # Create an object to hold information about all the connected
        # clients that the server can talk to
        self.client_registry = ClientRegistry(self.channel_type_registry)
        self.client_registry.count_changed.connect(
            self._on_client_count_changed, sender=self.client_registry
        )

        # Create an object that keeps track of commands being executed
        # asynchronously on remote UAVs
        self.command_execution_manager = CommandExecutionManager()
        self.command_execution_manager.progress_updated.connect(
            self._on_command_execution_progress_updated,
            sender=self.command_execution_manager,
        )
        self.command_execution_manager.suspended.connect(
            self._on_command_execution_suspended,
            sender=self.command_execution_manager,
        )
        self.command_execution_manager.expired.connect(
            self._on_command_execution_timeout, sender=self.command_execution_manager
        )
        self.command_execution_manager.finished.connect(
            self._on_command_execution_finished, sender=self.command_execution_manager
        )

        # Creates an object to hold information about all the connections
        # to external data sources that the server manages
        self.connection_registry = ConnectionRegistry()
        self.connection_registry.connection_state_changed.connect(
            self._on_connection_state_changed, sender=self.connection_registry
        )
        self.connection_registry.added.connect(
            self._on_connection_added, sender=self.connection_registry
        )
        self.connection_registry.removed.connect(
            self._on_connection_removed, sender=self.connection_registry
        )

        # Create an object that keeps track of registered UAV drivers
        self.uav_driver_registry = UAVDriverRegistry()

        # Create a message hub that will handle incoming and outgoing
        # messages
        self.message_hub = MessageHub()
        self.message_hub.channel_type_registry = self.channel_type_registry
        self.message_hub.client_registry = self.client_registry

        # Create an object that manages rate-limiting for specific types of
        # messages
        self.rate_limiters = RateLimiters(dispatcher=self.message_hub.send_message)
        self.rate_limiters.register(
            "CONN-INF",
            ConnectionStatusMessageRateLimiter(self.create_CONN_INF_message_for),
        )
        self.rate_limiters.register(
            "SYS-MSG", BatchMessageRateLimiter(self.create_SYS_MSG_message_from)
        )
        self.rate_limiters.register(
            "UAV-INF", UAVMessageRateLimiter(self.create_UAV_INF_message_for)
        )
        # Create an object to hold information about all the objects that
        # the server knows about
        self.object_registry = ObjectRegistry()
        self.object_registry.removed.connect(
            self._on_object_removed, sender=self.object_registry
        )

        # Create the global world object
        self.world = World()

        # Create a global device tree and ensure that new UAVs are
        # registered in it
        self.device_tree = DeviceTree()
        self.device_tree.object_registry = self.object_registry

        # Create an object to manage the associations between clients and
        # the device tree paths that the clients are subscribed to
        self.device_tree_subscriptions = DeviceTreeSubscriptionManager(
            self.device_tree,
            client_registry=self.client_registry,
            message_hub=self.message_hub,
        )

        # Ask the extension manager to scan the entry points for user-defined
        # extensions and plugins
        self.extension_manager.rescan()

    def _find_connection_by_id(
        self,
        connection_id: str,
        response: Optional[Union[FlockwaveResponse, FlockwaveNotification]] = None,
    ) -> Optional[ConnectionRegistryEntry]:
        """Finds the connection with the given ID in the connection registry
        or registers a failure in the given response object if there is no
        connection with the given ID.

        Parameters:
            connection_id (str): the ID of the connection to find
            response (Optional[FlockwaveResponse]): the response in which
                the failure can be registered

        Returns:
            Optional[ConnectionRegistryEntry]: the entry in the connection
                registry with the given ID or ``None`` if there is no such
                connection
        """
        return find_in_registry(
            self.connection_registry,
            connection_id,
            response=response,
            failure_reason="No such connection",
        )

    def _find_object_by_id(
        self,
        object_id: str,
        response: Optional[Union[FlockwaveResponse, FlockwaveNotification]] = None,
    ) -> Optional[ModelObject]:
        """Finds the object with the given ID in the object registry or registers
        a failure in the given response object if there is no object with the
        given ID.

        Parameters:
            object_id: the ID of the UAV to find
            response: the response in which the failure can be registered

        Returns:
            the object with the given ID or ``None`` if there is no such object
        """
        return find_in_registry(
            self.object_registry,
            object_id,
            response=response,
            failure_reason="No such object",
        )

    def _on_client_count_changed(self, sender: ClientRegistry) -> None:
        """Handler called when the number of clients attached to the server
        has changed.
        """
        if self.extension_manager:
            self.run_in_background(
                self.extension_manager.set_spinning, self.num_clients > 0
            )

    def _on_connection_state_changed(
        self,
        sender: ConnectionRegistry,
        entry: ConnectionRegistryEntry,
        old_state: ConnectionState,
        new_state: ConnectionState,
    ) -> None:
        """Handler called when the state of a connection changes somewhere
        within the server. Dispatches an appropriate ``CONN-INF`` message.

        Parameters:
            sender (ConnectionRegistry): the connection registry
            entry (ConnectionEntry): a connection entry from the connection
                registry
            old_state (ConnectionState): the old state of the connection
            new_state (ConnectionState): the old state of the connection
        """
        self.rate_limiters.request_to_send("CONN-INF", entry.id, old_state, new_state)

    def _on_command_execution_finished(
        self, sender: CommandExecutionManager, status: CommandExecutionStatus
    ) -> None:
        """Handler called when the execution of a remote asynchronous
        command finished. Dispatches an appropriate ``ASYNC-RESP`` message.

        Parameters:
            sender: the command execution manager
            status: the status object corresponding to the command whose
                execution has just finished.
        """
        body = {"type": "ASYNC-RESP", "id": status.id}

        if status.error:
            body["error"] = (
                str(status.error)
                if not hasattr(status.error, "json")
                else status.error.json  # type: ignore
            )
        else:
            body["result"] = status.result

        message = self.message_hub.create_response_or_notification(body)
        for client_id in status.clients_to_notify:
            self.message_hub.enqueue_message(message, to=client_id)

    def _on_command_execution_progress_updated(
        self, sender: CommandExecutionManager, status: CommandExecutionStatus
    ) -> None:
        """Handler called when the progress of the execution of a remote
        asynchronous command is updated. Dispatches an appropriate
        ``ASYNC-ST`` message.

        Parameters:
            sender: the command execution manager
            status: the status object corresponding to the command whose
                execution has just finished.
        """
        body = {
            "type": "ASYNC-ST",
            "id": status.id,
            "progress": status.progress.json,  # type: ignore
        }
        if status.is_suspended:
            body["suspended"] = True
        message = self.message_hub.create_response_or_notification(body)
        for client_id in status.clients_to_notify:
            self.message_hub.enqueue_message(message, to=client_id)

    _on_command_execution_suspended = _on_command_execution_progress_updated

    def _on_command_execution_timeout(
        self,
        sender: CommandExecutionManager,
        statuses: Iterable[CommandExecutionStatus],
    ) -> None:
        """Handler called when the execution of a remote asynchronous
        command was abandoned with a timeout. Dispatches an appropriate
        ``ASYNC-TIMEOUT`` message.

        Parameters:
            sender: the command execution manager
            statuses: the status objects corresponding to the commands whose
                execution has timed out.
        """
        # Multiple commands may have timed out at the same time, and we
        # need to sort them by the clients that originated these requests
        # so we can dispatch individual ASYNC-TIMEOUT messages to each of
        # them
        receipt_ids_by_clients: defaultdict[str, list[str]] = defaultdict(list)
        for status in statuses:
            receipt_id = status.id
            for client in status.clients_to_notify:
                receipt_ids_by_clients[client].append(receipt_id)

        hub = self.message_hub
        for client, receipt_ids in receipt_ids_by_clients.items():
            body = {"type": "ASYNC-TIMEOUT", "ids": receipt_ids}
            message = hub.create_response_or_notification(body)
            hub.enqueue_message(message, to=client)

    def _on_connection_added(
        self, sender: ConnectionRegistry, entry: ConnectionRegistryEntry
    ) -> None:
        """Handler called when a connection is added to the connection registry.

        Sends a CONN-INF notification to all connected clients so they know that
        the connection was added.

        Parameters:
            sender: the connection registry
            object: the connection that was added
        """
        notification = self.create_CONN_INF_message_for([entry.id])
        self.message_hub.enqueue_message(notification)

    def _on_connection_removed(
        self, sender: ConnectionRegistry, entry: ConnectionRegistryEntry
    ) -> None:
        """Handler called when a connection is removed from the connection
        registry.

        Sends a CONN-DEL notification to all connected clients so they know that
        the connection was removed.

        Parameters:
            sender: the connection registry
            object: the connection that was removed
        """
        notification = self.message_hub.create_response_or_notification(
            {"type": "CONN-DEL", "ids": [entry.id]}
        )
        try:
            self.message_hub.enqueue_message(notification)
        except BrokenResourceError:
            # App is probably shutting down, this is OK.
            pass

    def _on_object_removed(self, sender: ObjectRegistry, object: ModelObject) -> None:
        """Handler called when an object is removed from the object registry.

        Parameters:
            sender: the object registry
            object: the object that was removed
        """
        notification = self.message_hub.create_response_or_notification(
            {"type": "OBJ-DEL", "ids": [object.id]}
        )
        try:
            self.message_hub.enqueue_message(notification)
        except BrokenResourceError:
            # App is probably shutting down, this is OK.
            pass

    def _on_restart_requested(self, sender, name: str) -> None:
        """Handler called when an extension requests the server to restart
        itself.
        """
        self.log.warning(
            "The server should be restarted in order for the changes to take effect",
            extra={"id": name},
        )

    def _process_configuration(self, config: Configuration) -> Optional[int]:
        # Process the configuration options
        cfg = config.get("COMMAND_EXECUTION_MANAGER", {})
        self.command_execution_manager.timeout = cfg.get("timeout", 90)
        # Override the base port if needed
        port_from_env: Optional[str] = environ.get("PORT")
        port: Optional[int] = config.get("PORT")
        if port_from_env:
            try:
                port = int(port_from_env)
            except ValueError:
                pass
        if port is not None:
            set_base_port(port)

        # Force-load the ext_manager and the licensing extension
        cfg = config.setdefault("EXTENSIONS", {})
        cfg["ext_manager"] = {}
        cfg["license"] = {}

    def _setup_app_configurator(self, configurator: AppConfigurator) -> None:
        configurator.key_filter = str.isupper
        configurator.merge_keys = ["EXTENSIONS"]
        configurator.safe = is_packaged()


############################################################################

app = SkybrushServer("skybrush", PACKAGE_NAME)


# ######################################################################## #


@app.message_hub.on("ASYNC-CANCEL")
def handle_ASYNC_CANCEL(message: FlockwaveMessage, sender: Client, hub: MessageHub):
    return app.cancel_async_operations(message.get_ids(), in_response_to=message)


@app.message_hub.on("ASYNC-RESUME")
def handle_ASYNC_RESUME(message: FlockwaveMessage, sender: Client, hub: MessageHub):
    return app.resume_async_operations(
        message.get_ids(), message.body.get("values") or {}, in_response_to=message
    )


@app.message_hub.on("CONN-INF")
def handle_CONN_INF(message: FlockwaveMessage, sender: Client, hub: MessageHub):

    return app.create_CONN_INF_message_for(message.get_ids(), in_response_to=message)


@app.message_hub.on("CONN-LIST")
def handle_CONN_LIST(message: FlockwaveMessage, sender: Client, hub: MessageHub):
    return {"ids": list(app.connection_registry.ids)}


@app.message_hub.on("DEV-INF")
def handle_DEV_INF(message: FlockwaveMessage, sender: Client, hub: MessageHub):
    return app.create_DEV_INF_message_for(message.body["paths"], in_response_to=message)


@app.message_hub.on("DEV-LIST")
def handle_DEV_LIST(message: FlockwaveMessage, sender: Client, hub: MessageHub):
    return app.create_DEV_LIST_message_for(message.get_ids(), in_response_to=message)


@app.message_hub.on("DEV-LISTSUB")
def handle_DEV_LISTSUB(message: FlockwaveMessage, sender: Client, hub: MessageHub):
    return app.create_DEV_LISTSUB_message_for(
        client=sender,
        path_filter=message.body.get("pathFilter", ("/",)),
        in_response_to=message,
    )


@app.message_hub.on("DEV-SUB")
def handle_DEV_SUB(message: FlockwaveMessage, sender: Client, hub: MessageHub):
    return app.create_DEV_SUB_message_for(
        client=sender,
        paths=message.body["paths"],
        lazy=bool(message.body.get("lazy")),
        in_response_to=message,
    )


@app.message_hub.on("DEV-UNSUB")
def handle_DEV_UNSUB(message: FlockwaveMessage, sender: Client, hub: MessageHub):
    return app.create_DEV_UNSUB_message_for(
        client=sender,
        paths=message.body["paths"],
        in_response_to=message,
        remove_all=message.body.get("removeAll", False),
        include_subtrees=message.body.get("includeSubtrees", False),
    )


@app.message_hub.on("OBJ-LIST")
def handle_OBJ_LIST(message: FlockwaveMessage, sender: Client, hub: MessageHub):
    filter = message.body.get("filter")
    if filter is None:
        it = app.object_registry.ids
    else:
        it = app.object_registry.ids_by_types(filter)
    return {"ids": list(it)}


@app.message_hub.on("SYS-PING")
def handle_SYS_PING(message: FlockwaveMessage, sender: Client, hub: MessageHub):
    return hub.acknowledge(message)


@app.message_hub.on("SYS-TIME")
async def handle_SYS_TIME(message: FlockwaveMessage, sender: Client, hub: MessageHub):
    adjustment = message.body.get("adjustment")
    if adjustment is not None:
        adjustment = float(adjustment)
        allowed, reason = await can_set_system_time_detailed_async()
        if not allowed:
            return hub.acknowledge(
                message, outcome=False, reason=f"Permission denied. {reason}"
            )

        if adjustment != 0:
            # This branch is required so the client can test whether time
            # adjustments are supported by sending an adjustment with zero delta
            adjusted_time_msec = get_system_time_msec() + adjustment
            try:
                await set_system_time_msec_async(adjusted_time_msec)
            except Exception as ex:
                return hub.acknowledge(message, outcome=False, reason=str(ex))

    return {"timestamp": get_system_time_msec()}


@app.message_hub.on("SYS-VER")
def handle_SYS_VER(message: FlockwaveMessage, sender: Client, hub: MessageHub):
    return {"software": "skybrushd", "version": server_version}


@app.message_hub.on("UAV-INF")
def handle_UAV_INF(message: FlockwaveMessage, sender: Client, hub: MessageHub):
    return app.create_UAV_INF_message_for(message.get_ids(), in_response_to=message)


@app.message_hub.on("UAV-LIST")
def handle_UAV_LIST(message: FlockwaveMessage, sender: Client, hub: MessageHub):
    return {"ids": list(app.object_registry.ids_by_type(UAV))}


@app.message_hub.on("LOG-DATA")
async def handle_single_uav_operations(
    message: FlockwaveMessage, sender: Client, hub: MessageHub
):
    if message.get_type() == "LOG-DATA":
        id_property = "uavId"
    else:
        id_property = "id"
    return await app.dispatch_to_uav(message, sender, id_property=id_property)


@app.message_hub.on(
    "LOG-INF",
    "OBJ-CMD",
    "PRM-GET",
    "PRM-SET",
    "UAV-CALIB",
    "UAV-FLY",
    "UAV-HALT",
    "UAV-HOVER",
    "UAV-LAND",
    "UAV-MOTOR",
    "UAV-PREFLT",
    "UAV-RST",
    "UAV-RTH",
    "UAV-SLEEP",
    "UAV-SIGNAL",
    "UAV-TEST",
    "UAV-VER",
    "UAV-WAKEUP",
    "X-UAV-TAKEOFF",
    "X-UAV-GUIDED",
    "X-UAV-socket",
    "X-UAV-MISSION",
    "X-UAV-AUTO",
    "X-UAV-QLOITER",
    "X-UAV-MODE",
)
async def handle_multi_uav_operations(
    message: FlockwaveMessage, sender: Client, hub: MessageHub
):
    if message.get_type() == "X-UAV-socket" or message.get_type() == "X-UAV-MISSION":
        return await app.socket_response(message, sender)
    else:
        return await app.dispatch_to_uavs(message, sender)


@app.message_hub.on("X-VTOL-MISSION")
async def handleVTOLSwarm(message: FlockwaveMessage, sender: Client, hub: MessageHub):
    return await app.vtol_swarm(message, sender)


@app.message_hub.on("X-SETTINGS")
async def handleRequestControl(
    message: FlockwaveMessage, sender: Client, hub: MessageHub
):
    return await app.settings_swarm(message, sender)


@app.message_hub.on("X-Camera-MISSION")
async def handleCameraMission(
    message: FlockwaveMessage, sender: Client, hub: MessageHub
):
    return await app.CameraControl_swarm(message, sender)


@app.message_hub.on("X-AUTO-MISSION")
async def handleHomeLock(message: FlockwaveMessage, sender: Client, hub: MessageHub):
    return await app.upload_mission(message, sender)


@app.message_hub.on("X-PLAN-MISSION")
async def handle_plan_mission(
    message: FlockwaveMessage, sender: Client, hub: MessageHub
):
    """Plan Mission panel: write / read / terrain-check the mission stored on
    the flight controller. Never arms, changes mode or starts a mission.

    action "upload": {"plans": {uav_id: [item, ...]}} -> per UAV: upload,
        read back and compare. The terrain check does NOT stop the write: its
        findings come back as `terrain_warnings` next to the result, and the
        operator decides what to change (the plan was usually made against
        the unsafe terrain areas shown on the map).
    action "read":   {"uav_id": id} -> the UAV's current mission, or
        {"uav_ids": [...]} -> {uav_id: {"ok", "plan" | "reason"}}, read one
        UAV at a time so several downloads never share the link at once.
    action "check":  {"plans": {...}} -> terrain problems only.
    action "set_current": {"uav_ids": [...], "seq": n, "command": name} ->
        Mission Planner's "Set WP" on each UAV (no mode change).
    action "autoplan": {"uav_ids": [...], "settings": {...}} -> generated
        3-item plans for those UAVs (auto_planner.py); nothing is written.
    action "landplan": {"uavs": [...], "settings": {...}} -> landing items
        (DO_LAND_START, 3 WPs, VTOL_LAND) to append to an auto plan, with the
        landing order, gaps and safe arcs (landing_planner.py); nothing is
        written.
    """
    from . import mission_plan

    response = app.message_hub.create_response_or_notification(
        body={}, in_response_to=message
    )
    body = dict(message.body)
    action = body.get("action")

    async def one(uav_id, plan, write):
        uav = app.find_uav_by_id(uav_id)
        if uav is None:
            return {"ok": False, "reason": "no_such_uav"}
        try:
            mission_plan.build_items(plan)  # validate before touching anything
            if not write:
                # "check": the terrain findings are the answer
                problems = await mission_plan.check_terrain(uav, plan)
                if problems:
                    return {"ok": False, "reason": "terrain", "detail": problems}
                return {"ok": True}
            # "upload": terrain is a warning, never a gate. A check that
            # cannot run (no SRTM tile, download failure) must not stop the
            # write either; it is reported as a warning instead.
            try:
                warnings = await mission_plan.check_terrain(uav, plan) or []
            except Exception as e:
                log.warning(f"[plan mission] UAV {uav_id}: terrain check failed: {e!r}")
                warnings = [f"terrain check not done: {e}"]
            result = await mission_plan.upload_and_verify(uav, plan)
            if warnings:
                result = {**result, "terrain_warnings": warnings}
            return result
        except mission_plan.PlanError as e:
            return {"ok": False, "reason": "invalid", "detail": str(e)}
        except Exception as e:  # timeouts, refusals: report, never crash the hub
            log.warning(f"[plan mission] UAV {uav_id}: {e!r}")
            return {"ok": False, "reason": "error", "detail": str(e)}

    if action in ("upload", "check"):
        results = {}
        for uav_id, plan in (body.get("plans") or {}).items():
            results[uav_id] = await one(uav_id, plan or [], action == "upload")
        response.body["result"] = results
    elif action == "read":
        # Batch form: {"uav_ids": [...]} -> {uav_id: {"ok": True, "plan": [...]}}
        # or {"ok": False, "reason": ...} per UAV.
        #
        # Read ONE AT A TIME, never in parallel: a mission download is a round
        # trip per waypoint (mission_plan.download), and running several at
        # once interleaves that many MAVLink transfers on one radio link. One
        # UAV that fails does not stop the others.
        if body.get("uav_ids") is not None:
            results = {}
            for uav_id in body.get("uav_ids") or []:
                uav = app.find_uav_by_id(uav_id)
                if uav is None:
                    results[uav_id] = {"ok": False, "reason": "no_such_uav"}
                    continue
                try:
                    results[uav_id] = {
                        "ok": True,
                        "plan": await mission_plan.download(uav),
                    }
                except Exception as e:  # timeout, refusal: report, never crash
                    log.warning(f"[plan mission] reading UAV {uav_id}: {e!r}")
                    results[uav_id] = {
                        "ok": False,
                        "reason": "error",
                        "detail": str(e),
                    }
            response.body["result"] = results
        else:
            uav = app.find_uav_by_id(body.get("uav_id"))
            if uav is None:
                response.body["error"] = "no such UAV"
            else:
                try:
                    response.body["result"] = await mission_plan.download(uav)
                except Exception as e:
                    response.body["error"] = str(e)
    elif action == "set_current":
        results = {}
        for uav_id in body.get("uav_ids") or []:
            uav = app.find_uav_by_id(uav_id)
            if uav is None:
                results[uav_id] = {"ok": False, "reason": "no_such_uav"}
                continue
            try:
                results[uav_id] = await mission_plan.set_current(
                    uav, body.get("seq"), body.get("command")
                )
            except Exception as e:  # never crash the hub
                log.warning(f"[plan mission] set current on UAV {uav_id}: {e!r}")
                results[uav_id] = {"ok": False, "reason": "error", "detail": str(e)}
        response.body["result"] = results
    elif action == "autoplan":
        # Auto planner ("Same plan for all UAVs"): {"uav_ids": [...],
        # "settings": {...}} -> {"ok", "plans", "summary", "warnings"} or
        # {"ok": False, "reasons"}. Reads position, heading and wind only;
        # nothing is sent to any vehicle (the GCS writes the plans through
        # the normal "upload" action once the operator confirms).
        from . import auto_planner
        import trio

        snapshots, missing = [], []
        for uav_id in body.get("uav_ids") or []:
            uav = app.find_uav_by_id(uav_id)
            if uav is None:
                missing.append(str(uav_id))
            else:
                snapshots.append(auto_planner.snapshot_uav(uav_id, uav))
        if missing:
            result = {
                "ok": False,
                "reasons": [f"UAV {', '.join(missing)} not connected"],
                "warnings": [],
            }
        else:
            try:
                result = await trio.to_thread.run_sync(
                    auto_planner.plan_selected, snapshots, body.get("settings") or {}
                )
            except Exception as e:  # never crash the hub
                log.warning(f"[plan mission] auto planner: {e!r}")
                result = {"ok": False, "reasons": [f"planner error: {e}"], "warnings": []}
        response.body["result"] = result
    elif action == "landplan":
        # Landing planner (after an auto plan): {"uavs": [{"id", "pad",
        # "loiter", "radius_flown"}], "settings": {...}} -> landing items per
        # UAV, order, gaps and safe arcs, or {"ok": False, "reasons"}. Only
        # the wind of the UAVs that are connected is read; nothing is sent to
        # any vehicle.
        from . import auto_planner, landing_planner
        import trio

        uavs = body.get("uavs") or []
        snapshots = []
        for row in uavs:
            uav = app.find_uav_by_id((row or {}).get("id"))
            if uav is not None:
                snapshots.append(auto_planner.snapshot_uav(row["id"], uav))
        try:
            result = await trio.to_thread.run_sync(
                landing_planner.plan_landing, uavs, snapshots, body.get("settings") or {}
            )
        except Exception as e:  # never crash the hub
            log.warning(f"[plan mission] landing planner: {e!r}")
            result = {"ok": False, "reasons": [f"planner error: {e}"], "warnings": []}
        response.body["result"] = result
    else:
        response.body["error"] = f"unknown action {action!r}"
    return response


@app.message_hub.on("X-GUIDED-PLAN")
async def handle_guided_plan(
    message: FlockwaveMessage, sender: Client, hub: MessageHub
):
    """Plan Mission panel, guided mission (guided_plan.py): a stored list of
    the ordinary swarm commands played one after another by the plan runner
    next to the swarm program.

    action "start":  {"items": [...], "uav_ids": [...]} -> validate, load,
                     start. The GCS then sends its normal arm + X-UAV-TAKEOFF
                     when the plan starts with TAKEOFF.
    action "continue" | "skip" | "resume" | "abort" (abort = stop + RTL)
    action "status"
    """
    import trio

    from . import guided_plan, height_guard

    response = app.message_hub.create_response_or_notification(
        body={}, in_response_to=message
    )
    body = dict(message.body)
    action = body.get("action")
    try:
        if action == "start":
            result = await trio.to_thread.run_sync(
                lambda: guided_plan.SERVICE.start(
                    body.get("items") or [],
                    body.get("uav_ids") or [],
                    lambda ids: height_guard.check(ids, SWARM_ROUTER.master_snapshot()),
                )
            )
            if result.get("ok"):
                app.run_in_background(guided_plan.monitor, app, protected=True)
        elif action in ("continue", "skip", "resume"):
            result = await trio.to_thread.run_sync(
                lambda: guided_plan.SERVICE.control(action)
            )
            if result.get("ok") and guided_plan.SERVICE.plan is not None:
                app.run_in_background(guided_plan.monitor, app, protected=True)
        elif action == "abort":
            result = await guided_plan.abort_and_rtl(app)
        elif action == "status":
            await trio.to_thread.run_sync(guided_plan.SERVICE.poll)
            result = guided_plan.SERVICE.snapshot()
        else:
            result = {"ok": False, "reason": f"unknown action {action!r}"}
    except guided_plan.PlanError as e:
        result = {"ok": False, "reason": str(e)}
    except Exception as e:  # report, never crash the hub
        log.warning(f"[guided plan] {action}: {e!r}")
        result = {"ok": False, "reason": str(e)}
    response.body["result"] = result
    return response


# ######################################################################## #
