import base64, os, json, socket, time, csv
from math import radians, cos, sin, sqrt, atan2
from .search import BezierCurve
from .AutoMission import AutoSplitMission
from .SpecificSplitMission import SpecificSplitMission
from .time import TimeCalculation
from . import fence_guard, lane_entry
from .mission_paths import uav_path_csv


def fetch_file_content(file_path):
    lines = []
    try:
        with open(file_path, "r") as file:
            file_content = file.read()
            new_lines = file_content.split("\n")

            # Compare new lines with existing lines and append only unique ones
            unique_new_lines = [line for line in new_lines]
            parsed_messages = []
            for line in unique_new_lines:
                if line == "":
                    continue
                time, message = line.split("\t")
                parsed_messages.append({"timestamp": time, "message": message})

            lines.extend(parsed_messages)
    except IOError as error:
        print("Error reading file:", error)
    return lines


from .swarm_link import ROUTER, RoutedSocket, _NullSocket

# Every mission command goes to the ACTIVE MASTER only, ACKed and retried, and
# is refused loudly when there is no master (see swarm_link.Router). The old
# second sendto() argument is just a port kind now: 2 = command port, 1 = control.
master_udp = RoutedSocket(ROUTER)

adderss = {1: "ctl", 2: "cmd"}

master_num = 0
origin = None  # set by process_fence() once a fence has been drawn; consumed
# directly by splitmission()/specificsplit() below, same
# pattern as the copter server's swarm.py
# udp_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
# server_address1 = ('192.168.6.151', 12008)
# udp_socket2 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
# server_address2 = ('192.168.6.152', 12008)
udp_socket3 = master_udp  # legacy fan-out now routed to the active master
server_address3 = ("192.168.6.153", 12008)
# udp_socket4 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
# server_address4 = ('192.168.6.154', 12008)
udp_socket5 = _NullSocket()
server_address5 = ("192.168.6.155", 12008)
# udp_socket6 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
# server_address6 = ('192.168.6.156', 12008)
# udp_socket7 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
# server_address7 = ('192.168.6.157', 12008)
# udp_socket8 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
# server_address8 = ('192.168.6.158', 12008)
# udp_socket9 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
# server_address9 = ('192.168.6.159', 12008)
udp_socket10 = _NullSocket()
server_address10 = ("192.168.6.160", 12008)

# share_data_udp_socket1 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
# share_data_server_address1 = ('192.168.6.151', 12008)
# share_data_udp_socket2 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
# share_data_server_address2 = ('192.168.6.152', 12008)
share_data_udp_socket3 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
share_data_server_address3 = ("192.168.6.153", 12008)
# share_data_udp_socket4 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
# share_data_server_address4 = ('192.168.6.154', 12008)
share_data_udp_socket5 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
share_data_server_address5 = ("192.168.6.155", 12008)
# udp_socket6 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
# server_address6 = ('192.168.6.156', 12008)
# share_data_udp_socket7 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
# share_data_server_address7 = ('192.168.6.157', 12008)
# udp_socket8 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
# server_address8 = ('192.168.6.158', 12008)
# udp_socket9 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
# server_address9 = ('192.168.6.159', 12008)
share_data_udp_socket10 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
share_data_server_address10 = ("192.168.6.160", 12008)

# socket1 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
# server_address11 = ('192.168.6.151', 12002)
# socket2 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
# server_address12 = ('192.168.6.152', 12002)
socket3 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
server_address13 = ("192.168.6.153", 12002)
# socket4 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
# server_address14 = ('192.168.6.154', 12002)
socket5 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
server_address15 = ("192.168.6.155", 12002)
# socket6 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
# server_address16 = ('192.168.6.156', 12002)
# socket7 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
# server_address17 = ('192.168.6.157', 12002)
# socket8 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
# server_address18 = ('192.168.6.158', 12002)
# socket9 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
# server_address19 = ('192.168.6.159', 12002)
socket10 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
server_address20 = ("192.168.6.160", 12002)

# file_sock1 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
# file_server_address1 = ('192.168.6.151', 12003)
# file_sock2 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
# file_server_address2 = ('192.168.6.152', 12003)
file_sock3 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
file_server_address3 = ("192.168.6.153", 12003)
# file_sock4 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
# file_server_address4 = ('192.168.6.154', 12003)
file_sock5 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
file_server_address5 = ("192.168.6.155", 12003)
# file_sock6 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
# file_server_address6 = ('192.168.6.156', 12003)
# file_sock7 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
# file_server_address7 = ('192.168.6.157', 12003)
# file_sock8 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
# file_server_address8 = ('192.168.6.158', 12003)
# file_sock9 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
# file_server_address9 = ('192.168.6.159', 12003)
file_sock10 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
file_server_address10 = ("192.168.6.160", 12003)

"""
mavlink_sock1 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
mavlink_server_address1 = ('192.168.6.151', 12045)

mavlink_sock2 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
mavlink_server_address2 = ('192.168.6.152', 12045)
"""
mavlink_sock3 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
mavlink_server_address3 = ("192.168.6.153", 12045)

# mavlink_sock4 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
# mavlink_server_address4 = ('192.168.6.154', 12045)

mavlink_sock5 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
mavlink_server_address5 = ("192.168.6.155", 12045)

# mavlink_sock6 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
# mavlink_server_address6 = ('192.168.6.156', 12045)

# mavlink_sock7 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
# mavlink_server_address7 = ('192.168.6.157', 12045)

# mavlink_sock8 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
# mavlink_server_address8 = ('192.168.6.158', 12045)

# mavlink_sock9 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
# mavlink_server_address9 = ('192.168.0.159', 12045)

mavlink_sock10 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
mavlink_server_address10 = ("192.168.6.160", 12045)

from .YamlCreation import FenceToYAML


def _origin_file_path():
    swarm_folder = os.path.join(os.path.expanduser("~"), "Documents", "swarm_env")
    os.makedirs(swarm_folder, exist_ok=True)
    return os.path.join(swarm_folder, "rectangles.yaml")


server_address_220 = ("127.0.0.1", 12008)


# def push_origin_and_geofence(origin1):
#     """Origin + geofence-refresh go to EVERY node (not just the master) so a
#     standby that is later promoted already has the right origin. Each node
#     must ACK; the origin is validated again on the receiving side. Returns
#     True only if every node accepted both messages."""
#     results = ROUTER.send_all("origin,{},{}".format(origin1[0], origin1[1]))
#     results.update({f"geofence:{k}": v for k, v in ROUTER.send_all("geofence").items()})
#     return all(v is True for v in results.values()) and bool(results)


def push_origin_and_geofence(origin1, yaml_text):
    b64 = base64.b64encode(yaml_text.encode()).decode()
    results = ROUTER.send_all("origin,{},{}".format(*origin1))
    results.update(
        {f"geofence:{k}": v for k, v in ROUTER.send_all("geofence," + b64).items()}
    )
    return bool(results) and all(v is True for v in results.values())


def get_origin():
    """Getter, not a bare name -- app.py does `from .swarm import *`, which
    would otherwise capture a frozen copy of `origin` at import time instead
    of staying linked to this module's live value. A function call resolves
    it fresh, inside this module's own namespace, every time."""
    return origin


def process_fence(coords, labels):
    """coords/labels: parsed the same way app.py's "fence" handler parses them.
    Writes rectangles.yaml (origin + obstacle walls) and pushes the refresh."""
    global origin
    from .fence_guard import set_outer_fence

    set_outer_fence(coords[labels.index("outer")])  # commands are checked against it
    fence_yaml = FenceToYAML(fence_coordinates=coords, labels=labels)
    fence_yaml.process_fences()
    new_origin, yaml_text = fence_yaml.generate_yaml(_origin_file_path())
    origin = new_origin
    push_origin_and_geofence(origin, yaml_text)
    return origin


def haversine(lat1, lon1, lat2, lon2):
    """
    Calculate the great-circle distance between two points
    on the Earth's surface using the Haversine formula.

    Parameters:
    - lat1, lon1: Latitude and longitude of the first point (in degrees).
    - lat2, lon2: Latitude and longitude of the second point (in degrees).

    Returns:
    - The distance between the two points (in meters).
    """
    # Convert latitude and longitude from degrees to radians
    lat1, lon1, lat2, lon2 = map(radians, [lat1, lon1, lat2, lon2])

    # Haversine formula
    dlat = lat2 - lat1
    dlon = lon2 - lon1
    a = sin(dlat / 2) ** 2 + cos(lat1) * cos(lat2) * sin(dlon / 2) ** 2
    c = 2 * atan2(sqrt(a), sqrt(1 - a))
    distance = 6371000 * c  # Radius of Earth in meters

    return distance


def calculate_flight_time():
    global flight_time_var, csv_files
    total_distance = 0
    num_uavs = 0

    for uav, csv_path in csv_files.items():
        lat_lon_points = []
        with open(csv_path, "rt") as csvfile:
            csv_reader = csv.reader(csvfile)
            next(csv_reader)  # Skip the header (first row)
            for row in csv_reader:
                lat, lon = map(float, row)
                lat_lon_points.append((lat, lon))

        total_distance_uav = 0
        for i in range(len(lat_lon_points) - 1):
            lat1, lon1 = lat_lon_points[i]
            lat2, lon2 = lat_lon_points[i + 1]
            distance = haversine(lat1, lon1, lat2, lon2)
            total_distance_uav += distance

        total_distance += total_distance_uav
        num_uavs += 1

    average_total_distance = total_distance / num_uavs
    average_speed = 3  # Assume average speed between 4 m/s and 5 m/s
    flight_time_seconds = average_total_distance / average_speed
    flight_time_minutes = flight_time_seconds / 60

    flight_time_var.set("Flight Time = {:.2f} minutes".format(flight_time_minutes))


def clear_csv():
    """Explicit scope: every node. Idempotent (clearing twice is harmless),
    ACKed per node; failures are reported to the GUI."""
    print("!!!CSV Cleared!!")
    results = ROUTER.send_all("clear_csv")
    return all(v is True for v in results.values()) and bool(results)


def start_socket():
    print("!!!Start!!")
    global udp_socket, udp_socket2, server_address1, server_address2
    # udp_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    data = "start"
    """
    udp_socket.sendto(str(data).encode(), server_address1)
    time.sleep(0.5)
    udp_socket2.sendto(str(data).encode(), server_address2)
    time.sleep(0.5)
    """
    udp_socket3.sendto(str(data).encode(), server_address3)
    time.sleep(0.5)
    """
    udp_socket4.sendto(str(data).encode(), server_address4)
    time.sleep(0.5)
    """
    udp_socket5.sendto(str(data).encode(), server_address5)
    time.sleep(0.5)
    """
    udp_socket6.sendto(str(data).encode(), server_address6)
    time.sleep(0.5)

    udp_socket7.sendto(str(data).encode(), server_address7)
    time.sleep(0.5)

    udp_socket8.sendto(str(data).encode(), server_address8)
    time.sleep(0.5)
    udp_socket9.sendto(str(data).encode(), server_address9)
    time.sleep(0.5)
    """
    udp_socket10.sendto(str(data).encode(), server_address10)

    return True


def start1_socket():
    print("Start1........")
    global udp_socket, server_address1, server_address2, udp_socket2
    # udp_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    data = "start1"
    """
    udp_socket.sendto(str(data).encode(), server_address1)
    time.sleep(0.5)
    udp_socket2.sendto(str(data).encode(), server_address2)
    time.sleep(0.5)
    """
    udp_socket3.sendto(str(data).encode(), server_address3)
    time.sleep(0.5)
    """
    udp_socket4.sendto(str(data).encode(), server_address4)
    time.sleep(0.5)
    """
    udp_socket5.sendto(str(data).encode(), server_address5)
    time.sleep(0.5)
    """
    udp_socket6.sendto(str(data).encode(), server_address6)
    time.sleep(0.5)

    udp_socket7.sendto(str(data).encode(), server_address7)

    time.sleep(0.5)
    udp_socket8.sendto(str(data).encode(), server_address8)
    time.sleep(0.5)
    udp_socket9.sendto(str(data).encode(), server_address9)
    time.sleep(0.5)
    """
    udp_socket10.sendto(str(data).encode(), server_address10)
    return True


def home_lock():
    print("Home position Locked....!!!!")
    global udp_socket, server_address1, server_address2, udp_socket2
    # udp_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    data = "home_lock"
    """
    udp_socket.sendto(str(data).encode(), server_address1)
    time.sleep(0.5)
    udp_socket2.sendto(str(data).encode(), server_address2)
    time.sleep(0.5)
    """
    udp_socket3.sendto(str(data).encode(), server_address3)
    time.sleep(0.5)
    """
    udp_socket4.sendto(str(data).encode(), server_address4)
    time.sleep(0.5)
    """
    udp_socket5.sendto(str(data).encode(), server_address5)
    time.sleep(0.5)
    """
    udp_socket6.sendto(str(data).encode(), server_address6)
    time.sleep(0.5)

    udp_socket7.sendto(str(data).encode(), server_address7)

    time.sleep(0.5)
    udp_socket8.sendto(str(data).encode(), server_address8)
    time.sleep(0.5)
    udp_socket9.sendto(str(data).encode(), server_address9)
    time.sleep(0.5)
    """
    udp_socket10.sendto(str(data).encode(), server_address10)
    return True


def select_plot(filename):
    if filename != "":

        """
        file_sock1.sendto(str(filename).encode(),file_server_address1)
        time.sleep(0.5)
        file_sock2.sendto(str(filename).encode(),file_server_address2)
        time.sleep(0.5)
        """
        file_sock3.sendto(str(filename).encode(), file_server_address3)
        time.sleep(0.5)
        """
        file_sock4.sendto(str(filename).encode(),file_server_address4)
        time.sleep(0.5)
        """
        file_sock5.sendto(str(filename).encode(), file_server_address5)
        time.sleep(0.5)
        """
        file_sock6.sendto(str(filename).encode(),file_server_address6)
        time.sleep(0.5)

        file_sock7.sendto(str(filename).encode(),file_server_address7)		
        time.sleep(0.5)

        file_sock8.sendto(str(filename).encode(),file_server_address8)
        time.sleep(0.5)
        file_sock9.sendto(str(filename).encode(),file_server_address9)
        time.sleep(0.5)
        """
        file_sock10.sendto(str(filename).encode(), file_server_address10)
        return True


def share_data_func():
    from flockwave.server.socket.globalVariable import (
        get_goal_table,
        get_return_goal_table,
        get_grid_path_table,
    )

    # global goal_table,return_goal_table,filename,udp_socket,server_address1,server_address2,udp_socket2,grid_path_table
    # goal_table=[]
    grid_path_table = get_grid_path_table()
    goal_table = get_goal_table()

    if get_return_goal_table() is not None:
        combined_goal_table = get_goal_table() + get_return_goal_table()
        print("combined_goal_table", combined_goal_table)
        """
        share_data_udp_socket1.sendto(("share_data" + "," + str(combined_goal_table)+","+"grid_path_table" +","+str( grid_path_table)).encode(), share_data_server_address1)
        time.sleep(0.5)
        share_data_udp_socket2.sendto(("share_data" + "," + str(combined_goal_table)+","+"grid_path_table" +","+str( grid_path_table)).encode(), share_data_server_address2)
        time.sleep(0.5)
        """
        share_data_udp_socket3.sendto(
            (
                "share_data"
                + ","
                + str(combined_goal_table)
                + ","
                + "grid_path_table"
                + ","
                + str(grid_path_table)
            ).encode(),
            share_data_server_address3,
        )
        time.sleep(0.5)
        """
        share_data_udp_socket4.sendto(("share_data" + "," + str(combined_goal_table)+","+"grid_path_table" +","+str( grid_path_table)).encode(), share_data_server_address4)
        time.sleep(0.5)
        """
        share_data_udp_socket5.sendto(
            (
                "share_data"
                + ","
                + str(combined_goal_table)
                + ","
                + "grid_path_table"
                + ","
                + str(grid_path_table)
            ).encode(),
            share_data_server_address5,
        )
        time.sleep(0.5)
        """
        share_data_udp_socket6.sendto(("share_data" + "," + str(combined_goal_table)+","+"grid_path_table" +","+str( grid_path_table)).encode(), share_data_server_address6)
        time.sleep(0.5)

        share_data_udp_socket7.sendto(("share_data" + "," + str(combined_goal_table)+","+"grid_path_table" +","+str( grid_path_table)).encode(), share_data_server_address7)

        time.sleep(0.5)
        share_data_udp_socket8.sendto(("share_data" + "," + str(combined_goal_table)+","+"grid_path_table" +","+str( grid_path_table)).encode(), share_data_server_address8)
        time.sleep(0.5)
        share_data_udp_socket9.sendto(("share_data" + "," + str(combined_goal_table)+","+"grid_path_table" +","+str( grid_path_table)).encode(), share_data_server_address9)
        time.sleep(0.5)
        """
        share_data_udp_socket10.sendto(
            (
                "share_data"
                + ","
                + str(combined_goal_table)
                + ","
                + "grid_path_table"
                + ","
                + str(grid_path_table)
            ).encode(),
            share_data_server_address10,
        )

    else:

        """
        share_data_udp_socket1.sendto(("share_data"+","+ str(goal_table)+","+"grid_path_table" +","+str( grid_path_table)).encode(), share_data_server_address1)
        time.sleep(0.5)
        share_data_udp_socket2.sendto(("share_data"+","+ str(goal_table)+","+"grid_path_table" +","+str( grid_path_table)).encode(), share_data_server_address2)
        time.sleep(0.5)
        """
        share_data_udp_socket3.sendto(
            (
                "share_data"
                + ","
                + str(goal_table)
                + ","
                + "grid_path_table"
                + ","
                + str(grid_path_table)
            ).encode(),
            share_data_server_address3,
        )
        time.sleep(0.5)
        """
        share_data_udp_socket4.sendto(("share_data"+","+ str(goal_table)+","+"grid_path_table" +","+str( grid_path_table)).encode(), share_data_server_address4)
        time.sleep(0.5)
        """
        share_data_udp_socket5.sendto(
            (
                "share_data"
                + ","
                + str(goal_table)
                + ","
                + "grid_path_table"
                + ","
                + str(grid_path_table)
            ).encode(),
            share_data_server_address5,
        )
        time.sleep(0.5)
        """
        share_data_udp_socket6.sendto(("share_data"+","+ str(goal_table)+","+"grid_path_table" +","+str( grid_path_table)).encode(), share_data_server_address6)
        time.sleep(0.5)

        share_data_udp_socket7.sendto(("share_data"+","+ str(goal_table)+","+"grid_path_table" +","+str( grid_path_table)).encode(), share_data_server_address7)

        time.sleep(0.5)
        share_data_udp_socket8.sendto(("share_data"+","+ str(goal_table)+","+"grid_path_table" +","+str( grid_path_table)).encode(), share_data_server_address8)
        time.sleep(0.5)
        share_data_udp_socket9.sendto(("share_data"+","+ str(goal_table)+","+"grid_path_table" +","+str( grid_path_table)).encode(), share_data_server_address9)
        time.sleep(0.5)
        """
        share_data_udp_socket10.sendto(
            (
                "share_data"
                + ","
                + str(goal_table)
                + ","
                + "grid_path_table"
                + ","
                + str(grid_path_table)
            ).encode(),
            share_data_server_address10,
        )
    return True


def disperse_socket():
    global udp_socket, server_address1, server_address2, udp_socket2
    print("Disperse!!!!!!")
    # udp_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    data = "disperse"
    """
    udp_socket.sendto(str(data).encode(), server_address1)
    time.sleep(0.5)
    udp_socket2.sendto(str(data).encode(), server_address2)
    time.sleep(0.5)
    """
    udp_socket3.sendto(str(data).encode(), server_address3)
    time.sleep(0.5)
    """
    udp_socket4.sendto(str(data).encode(), server_address4)
    time.sleep(0.5)
    """
    udp_socket5.sendto(str(data).encode(), server_address5)
    time.sleep(0.5)
    """
    udp_socket6.sendto(str(data).encode(), server_address6)
    time.sleep(0.5)

    udp_socket7.sendto(str(data).encode(), server_address7)

    time.sleep(0.5)
    udp_socket8.sendto(str(data).encode(), server_address8)
    time.sleep(0.5)
    udp_socket9.sendto(str(data).encode(), server_address9)
    time.sleep(0.5)
    """
    udp_socket10.sendto(str(data).encode(), server_address10)
    return True


def takeoff_socket(alt):
    print("Takeoff...........")
    takeoff_alt = alt
    global udp_socket, server_address1, server_address2, udp_socket2
    # udp_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    data = "takeoff" + "," + str(takeoff_alt)
    """
    sent = udp_socket.sendto(str(data).encode(), server_address1)
    time.sleep(0.5)
    sent = udp_socket2.sendto(str(data).encode(), server_address2)
    time.sleep(0.5)
    """
    sent = udp_socket3.sendto(str(data).encode(), server_address3)
    time.sleep(0.5)
    """
    sent = udp_socket4.sendto(str(data).encode(), server_address4)
    time.sleep(0.5)
    """
    sent = udp_socket5.sendto(str(data).encode(), server_address5)
    time.sleep(0.5)
    """
    sent = udp_socket6.sendto(str(data).encode(), server_address6)
    time.sleep(0.5)

    sent = udp_socket7.sendto(str(data).encode(), server_address7)

    time.sleep(0.5)
    sent = udp_socket8.sendto(str(data).encode(), server_address8)
    time.sleep(0.5)
    sent = udp_socket9.sendto(str(data).encode(), server_address9)

    time.sleep(0.5)
    """
    sent = udp_socket10.sendto(str(data).encode(), server_address10)
    return True


def _lane_flips(generator, poses):
    """Decide which UAVs fly their path from the east end (lane_entry.py),
    mirror those in the generator's preview path and its path files, and
    return the ;flip=[...] suffix for the command -- one decision for both
    the GCS preview and the swarm computer, so the two always match."""
    ids = list(getattr(generator, "path_ids", []) or [])
    try:
        # Pure decision: nothing is changed until it has fully succeeded
        flips = lane_entry.decide_flips(
            generator.path, ids, poses or {}, origin, fence_guard.check_points
        )
    except Exception as e:  # never block the mission on the start-end choice
        print("[lane-entry] decision failed, no UAV flipped:", e)
        flips = []
    # Preview and the command carry the same list from here on
    lane_entry.apply_flips(generator.path, ids, flips, uav_path_csv)
    return lane_entry.flip_suffix(flips)


def search_socket(points, gridspacing, coverage, ids, poses=None):
    global master_udp, origin
    # global udp_socket,server_address1,server_address2,udp_socket2
    ids = ids or []
    print("Searching........")
    # udp_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    for num in points:
        num.reverse()
    data = str(
        "search"
        + ","
        + str(points[0][0])
        + ","
        + str(points[0][1])
        + ","
        + str(len(ids))
        + ","
        + str(gridspacing)
        + ","
        + json.dumps(coverage)
        + ","
        + json.dumps(ids)
    )
    print(points, len(ids), gridspacing, coverage, ids)
    try:
        curve = BezierCurve(
            origin=origin,
            center_latitude=points[0][0],
            center_longitude=points[0][1],
            coverage_area=coverage,
            grid_space=gridspacing,
            num_of_drones=len(ids),
            uav_ids=ids,
        )
        curve.GridFormation()
        curve.generate_bezier_curve()
    except Exception:
        # No preview: the command still goes out as before, with no flips
        master_udp.sendto(data.encode(), adderss.get(2))
        raise
    # Same start-end decision for the GCS preview and the swarm computer
    data += _lane_flips(curve, poses)
    master_udp.sendto(data.encode(), adderss.get(2))
    # curve.plot_curve()
    path = curve.return_latlon()
    time_sample = TimeCalculation(
        missions=curve.search_grid, speed=18, loiter_radius=250
    )
    """
    udp_socket.sendto(str(data).encode(), server_address1)
    time.sleep(0.5)
    udp_socket2.sendto(str(data).encode(), server_address2)
    time.sleep(0.5)
    """
    # udp_socket3.sendto(str(data).encode(), server_address3)
    # time.sleep(0.5)
    """
    udp_socket4.sendto(str(data).encode(), server_address4)
    time.sleep(0.5)
    """
    # udp_socket5.sendto(str(data).encode(), server_address5)
    #
    # time.sleep(0.5)
    """
    udp_socket6.sendto(str(data).encode(), server_address6)
    time.sleep(0.5)          
    udp_socket7.sendto(str(data).encode(), server_address7) 
    time.sleep(0.5)
    udp_socket8.sendto(str(data).encode(), server_address8)
    time.sleep(0.5)
    udp_socket9.sendto(str(data).encode(), server_address9)    
    time.sleep(0.5)
    """
    # udp_socket10.sendto(str(data).encode(), server_address10)
    return path, time_sample.max_time()


def aggregate_socket():
    print("Aggregation..!!!!")
    data = "aggregate"
    """
    udp_socket.sendto(str(data).encode(), server_address1)
    time.sleep(0.5)
    udp_socket2.sendto(str(data).encode(), server_address2)
    time.sleep(0.5)
    """
    udp_socket3.sendto(str(data).encode(), server_address3)
    time.sleep(0.5)
    """
    udp_socket4.sendto(str(data).encode(), server_address4)
    time.sleep(0.5)
    """
    udp_socket5.sendto(str(data).encode(), server_address5)
    time.sleep(0.5)
    """     
    udp_socket6.sendto(str(data).encode(), server_address6)
    time.sleep(0.5)

    udp_socket7.sendto(str(data).encode(), server_address7)

    time.sleep(0.5)
    udp_socket8.sendto(str(data).encode(), server_address8)
    time.sleep(0.5)
    udp_socket9.sendto(str(data).encode(), server_address9)

    time.sleep(0.5)
    """
    udp_socket10.sendto(str(data).encode(), server_address10)
    return True


def home_socket():
    print("Home....******")
    data = "home"
    """
    udp_socket.sendto(str(data).encode(), server_address1)
    time.sleep(0.5)
    udp_socket2.sendto(str(data).encode(), server_address2)
    time.sleep(0.5)
    """
    udp_socket3.sendto(str(data).encode(), server_address3)
    time.sleep(0.5)
    """
    udp_socket4.sendto(str(data).encode(), server_address4)
    time.sleep(0.5)
    """
    udp_socket5.sendto(str(data).encode(), server_address5)
    time.sleep(0.5)
    """
    udp_socket6.sendto(str(data).encode(), server_address6)
    time.sleep(0.5)
    udp_socket7.sendto(str(data).encode(), server_address7)     
    time.sleep(0.5)
    udp_socket8.sendto(str(data).encode(), server_address8)
    time.sleep(0.5)
    udp_socket9.sendto(str(data).encode(), server_address9)      
    time.sleep(0.5)
    """
    udp_socket10.sendto(str(data).encode(), server_address10)
    return True


def airport_selection(filename):
    print(filename)
    """
    file_sock1.sendto(str(filename).encode(),file_server_address1)
    time.sleep(0.5)
    file_sock2.sendto(str(filename).encode(),file_server_address2)
    time.sleep(0.5)
    """
    file_sock3.sendto(str(filename).encode(), file_server_address3)
    time.sleep(0.5)
    """
    file_sock4.sendto(str(filename).encode(),file_server_address4)
    time.sleep(0.5)
    """
    file_sock5.sendto(str(filename).encode(), file_server_address5)
    time.sleep(0.5)
    """
    file_sock6.sendto(str(filename).encode(),file_server_address6)
    time.sleep(0.5)
    
    file_sock7.sendto(str(filename).encode(),file_server_address7)		
    time.sleep(0.5)
    
    file_sock8.sendto(str(filename).encode(),file_server_address8)
    time.sleep(0.5)
    file_sock9.sendto(str(filename).encode(),file_server_address9)
    time.sleep(0.5)
    """
    file_sock10.sendto(str(filename).encode(), file_server_address10)
    return True


def different_alt_socket(initial_alt, alt_diff, ids=None):
    global master_udp
    ids = ids or []
    data = str(initial_alt) + str(",") + str(alt_diff)
    g = str("different" + "," + str(data) + "," + json.dumps(ids))
    print(g)
    master_udp.sendto(g.encode(), adderss.get(2))
    """
    udp_socket.sendto(str(g).encode(), server_address1)
    time.sleep(0.5)
    udp_socket2.sendto(str(g).encode(), server_address2)
    time.sleep(0.5)
    """
    """
    udp_socket4.sendto(str(g).encode(), server_address4)
    time.sleep(0.5)
    """
    udp_socket5.sendto(str(g).encode(), server_address5)
    time.sleep(0.5)
    """

    udp_socket6.sendto(str(g).encode(), server_address6)
    time.sleep(0.5)

    udp_socket7.sendto(str(g).encode(), server_address7)

    time.sleep(0.5)
    udp_socket8.sendto(str(g).encode(), server_address8)
    time.sleep(0.5)
    udp_socket9.sendto(str(g).encode(), server_address9)

    time.sleep(0.5)
    """
    udp_socket10.sendto(str(g).encode(), server_address10)
    return True


def same_alt_socket(alt_same):
    print("Same_altitude")
    data = alt_same
    print(data, "data")
    f = "same" + "," + str(data)
    print(f, "f")
    """
    udp_socket.sendto(str(f).encode(), server_address1)
    time.sleep(0.5)
    udp_socket2.sendto(str(f).encode(), server_address2)
    time.sleep(0.5)
    """
    udp_socket3.sendto(str(f).encode(), server_address3)
    time.sleep(0.5)
    """
    udp_socket4.sendto(str(f).encode(), server_address4)
    time.sleep(0.5)
    """
    udp_socket5.sendto(str(f).encode(), server_address5)
    time.sleep(0.5)
    """
    udp_socket6.sendto(str(f).encode(), server_address6)
    time.sleep(0.5)      
    udp_socket7.sendto(str(f).encode(), server_address7)

    time.sleep(0.5)
    udp_socket8.sendto(str(f).encode(), server_address8)
    time.sleep(0.5)
    udp_socket9.sendto(str(f).encode(), server_address9)       
    time.sleep(0.5)
    """
    udp_socket10.sendto(str(f).encode(), server_address10)
    return True


def home_goto_socket():
    # udp_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    data = "home_goto"
    print(data)
    """
    udp_socket.sendto(str(data).encode(), server_address1)
    time.sleep(0.5)
    udp_socket2.sendto(str(data).encode(), server_address2)
    time.sleep(0.5)
    """
    udp_socket3.sendto(str(data).encode(), server_address3)
    time.sleep(0.5)
    """
    udp_socket4.sendto(str(data).encode(), server_address4)
    time.sleep(0.5)
    """
    udp_socket5.sendto(str(data).encode(), server_address5)
    time.sleep(0.5)
    """
    udp_socket6.sendto(str(data).encode(), server_address6)
    time.sleep(0.5)

    udp_socket7.sendto(str(data).encode(), server_address7)

    time.sleep(0.5)
    udp_socket8.sendto(str(data).encode(), server_address8)
    time.sleep(0.5)
    udp_socket9.sendto(str(data).encode(), server_address9)

    time.sleep(0.5)
    """
    udp_socket10.sendto(str(data).encode(), server_address10)
    return True


def rtl_socket():
    global socket, udp_socket, server_address1, server_address2, udp_socket2
    # udp_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    data = "rtl"
    """
    udp_socket.sendto(str(data).encode(), server_address1)
    time.sleep(0.5)
    udp_socket2.sendto(str(data).encode(), server_address2)
    time.sleep(0.5)
    """
    udp_socket3.sendto(str(data).encode(), server_address3)
    time.sleep(0.5)
    """
    udp_socket4.sendto(str(data).encode(), server_address4)
    time.sleep(0.5)
    """
    udp_socket5.sendto(str(data).encode(), server_address5)
    time.sleep(0.5)
    """
    udp_socket6.sendto(str(data).encode(), server_address6)
    time.sleep(0.5)      
    udp_socket7.sendto(str(data).encode(), server_address7)       
    time.sleep(0.5)
    udp_socket8.sendto(str(data).encode(), server_address8)
    time.sleep(0.5)
    udp_socket9.sendto(str(data).encode(), server_address9)      
    time.sleep(0.5)
    """
    udp_socket10.sendto(str(data).encode(), server_address10)
    return True


def explicit_stop():
    """The operator's Stop button. "stop" means two different things on the
    swarm computer and BOTH are needed to actually stop commanding:

      * control port (12002): sets state.index = b"stop", which breaks every
        FOREGROUND mission loop (search / split / goal / home / formation...).
      * command port (12008): main.py runs runner.clear_all_active_tasks(),
        dropping every BACKGROUND per-UAV task and the stored auto-goal layout
        that the task thread keeps driving after a foreground loop has ended.

    stop_socket() below (control port only) is still what every command sends
    as a precursor to a new full-swarm mission, so adding or removing one UAV
    does not wipe the goals of the others.

    Neither signal commands the aircraft to hold: UAVs keep their last guided
    target and then fall back to the autopilot's own behaviour. Returns True
    only if both signals were ACKed."""
    ctl = master_udp.sendto(b"stop", adderss.get(1))
    cmd = master_udp.sendto(b"stop", adderss.get(2))
    return bool(ctl and cmd)


def parse_rtl_height(parameters):
    """(height_m, error) from a "home" request body. rtl_height is optional
    (default 50 m, as in app_1.py) but must be a finite number in (0, 1000]
    when given. The swarm side does not use it today (see home_socket)."""
    raw = parameters.get("rtl_height", 50)
    try:
        height = float(raw)
    except (TypeError, ValueError):
        return None, "invalid_rtl_height"
    if height != height or not (0 < height <= 1000):
        return None, "invalid_rtl_height"
    return height, None


def stop_socket():
    print("STOP>>>>>>>>>>>>")
    global master_udp
    data = "stop"
    master_udp.sendto(data.encode(), adderss.get(1))

    # socket1.sendto(str(data).encode(), server_address11)
    # time.sleep(0.5)
    # socket2.sendto(str(data).encode(), server_address12)
    # time.sleep(0.5)
    #
    # socket3.sendto(str(data).encode(), server_address13)
    # time.sleep(0.5)
    #
    # socket4.sendto(str(data).encode(), server_address14)
    # time.sleep(0.5)
    #
    # socket5.sendto(str(data).encode(), server_address15)
    # time.sleep(0.5)
    #
    # socket6.sendto(str(data).encode(), server_address16)
    # time.sleep(0.5)
    #
    # socket7.sendto(str(data).encode(), server_address17)
    #
    # time.sleep(0.5)
    # socket8.sendto(str(data).encode(), server_address18)
    # time.sleep(0.5)
    # socket9.sendto(str(data).encode(), server_address19)
    # time.sleep(0.5)
    #
    # socket10.sendto(str(data).encode(), server_address20)
    return True


def return_socket():
    global socket, return_flag, udp_socket, server_address1, server_address2, udp_socket2
    # print("&&&&&")
    print("return")
    return_flag = True
    # udp_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    data = "return"
    """
    udp_socket.sendto(str(data).encode(), server_address1)
    time.sleep(0.5)
    udp_socket2.sendto(str(data).encode(), server_address2)
    time.sleep(0.5)
    """
    udp_socket3.sendto(str(data).encode(), server_address3)
    time.sleep(0.5)
    """
    udp_socket4.sendto(str(data).encode(), server_address4)
    time.sleep(0.5)
    """
    udp_socket5.sendto(str(data).encode(), server_address5)
    time.sleep(0.5)
    """
    udp_socket6.sendto(str(data).encode(), server_address6)
    time.sleep(0.5)

    udp_socket7.sendto(str(data).encode(), server_address7)

    time.sleep(0.5)
    udp_socket8.sendto(str(data).encode(), server_address8)
    time.sleep(0.5)
    udp_socket9.sendto(str(data).encode(), server_address9)
    time.sleep(0.5)
    """
    udp_socket10.sendto(str(data).encode(), server_address10)
    return True


def specific_bot_goal_socket(drone_num, goal_num):
    print("$$$##Specific_bot_goal###")
    d = "specific_bot_goal" + "," + str(drone_num) + "," + str(goal_num)
    print("d", d)
    """
    udp_socket.sendto(str(d).encode(), server_address1)
    time.sleep(0.5)
    udp_socket2.sendto(str(d).encode(), server_address2)
    time.sleep(0.5)
    """
    udp_socket3.sendto(str(d).encode(), server_address3)
    time.sleep(0.5)
    """
    udp_socket4.sendto(str(d).encode(), server_address4)
    time.sleep(0.5)
    """
    udp_socket5.sendto(str(d).encode(), server_address5)
    time.sleep(0.5)
    """
    udp_socket6.sendto(str(d).encode(), server_address6)
    time.sleep(0.5)

    udp_socket7.sendto(str(d).encode(), server_address7)

    time.sleep(0.5)
    udp_socket8.sendto(str(d).encode(), server_address8)
    time.sleep(0.5)
    udp_socket9.sendto(str(d).encode(), server_address9)
    time.sleep(0.5)
    """
    udp_socket10.sendto(str(d).encode(), server_address10)
    return True


def goal_socket(goal_num, direction, radius, ids=None):
    print("***Group goal*****!!!!!")
    ids = ids or []
    for num in goal_num:
        num.reverse()
    data = str(
        "goal"
        + "_"
        + json.dumps(goal_num)
        + "_"
        + str(direction)
        + "_"
        + str(radius)
        + "_"
        + json.dumps(ids)
    )
    print("d", data)
    master_udp.sendto(data.encode(), adderss.get(2))
    # udp_socket.sendto(str(d).encode(), server_address1)
    # time.sleep(0.5)
    # udp_socket2.sendto(str(d).encode(), server_address2)
    # time.sleep(0.5)
    #
    # # udp_socket3.sendto(str(d).encode(), server_address3)
    # # time.sleep(0.5)
    # udp_socket4.sendto(str(d).encode(), server_address4)
    # time.sleep(0.5)
    #
    # udp_socket5.sendto(str(d).encode(), server_address5)
    # time.sleep(0.5)
    #
    # udp_socket6.sendto(str(d).encode(), server_address6)
    # time.sleep(0.5)
    #
    # udp_socket7.sendto(str(d).encode(), server_address7)
    #
    # time.sleep(0.5)
    # udp_socket8.sendto(str(d).encode(), server_address8)
    # time.sleep(0.5)
    # udp_socket9.sendto(str(d).encode(), server_address9)
    # time.sleep(0.5)
    #
    # udp_socket10.sendto(str(d).encode(), server_address10)
    return True


def autogoal_socket(
    goal_num, direction, radius, ids=None, bearing=90, safety_margin=50
):
    """'Automate Goals' -- one operator point fans out into one
    non-overlapping loiter circle per selected UAV on the swarm computer
    (see medur_swarm/goal_point_generator.generate_loiter_goal_points).

    Wire format mirrors goal_socket, with two trailing fields:
        autogoal_<[[lat,lon]]>_<direction>_<radius>_<[ids]>_<bearing>_<safety_margin>

    <radius> is either one number or, as app.py sends it now, the per-UAV
    table read from the aircraft: {"<id>":<signed radius>,...} (no '_').
    """
    print("***Automate goals*****!!!!!")
    ids = ids or []

    def _num(value, fallback):
        try:
            if value is None:
                return fallback
            value = float(value)
            return fallback if value != value else value  # NaN guard
        except (TypeError, ValueError):
            return fallback

    bearing = _num(bearing, 90)
    safety_margin = _num(safety_margin, 50)
    if not (isinstance(radius, str) and radius.startswith("{")):
        radius = _num(radius, 0)
    for num in goal_num:
        num.reverse()
    data = "_".join(
        [
            "autogoal",
            json.dumps(goal_num),
            str(direction),
            str(radius),
            json.dumps(ids),
            str(bearing),
            str(safety_margin),
        ]
    )
    print("d", data)
    master_udp.sendto(data.encode(), adderss.get(2))
    return True


def autogoal_radius_socket(radius, ids=None):
    """Additive on-board loiter-radius change for an active 'Automate
    Goals' layout -- the swarm computer regenerates every circle at the
    new radius. Sent alongside (not instead of) the existing WP_LOITER_RAD
    push, and a no-op on the swarm side if no autogoal layout is running.
    """
    ids = ids or []
    data = "_".join(["autogoalrad", str(radius), json.dumps(ids)])
    print("d", data)
    master_udp.sendto(data.encode(), adderss.get(2))
    return True


def master(master_num, confirm=False):
    """Master selection.

    Decentralised mode: an operator-confirmed, eligibility-checked, epoch-fenced
    transition (swarm_link.Router.set_master). Without `confirm` nothing
    changes -- the eligibility report is returned for the GUI to show.
    Legacy single-computer mode keeps the original master-N + add flow."""
    if not ROUTER.legacy:
        if not confirm:
            return {"confirmation_required": True, **ROUTER.eligibility(master_num)}
        return ROUTER.set_master(master_num)
    data = "master" + "-" + str(master_num)
    print("data", data)
    ok = master_udp.sendto(data.encode(), adderss.get(1))
    return mavlink_add(master_num) and ok


def mavlink_add(uav):
    global master_udp
    data = str(str("add") + "," + str(uav))
    print(data)
    # True only once the master ACKed the command; the failure reason is
    # recorded for the request (swarm_link.collect_failures)
    delivered = master_udp.sendto(data.encode(), adderss.get(2))
    if not delivered:
        return False
    """
    mavlink_sock1.sendto((data+port_array[0]).encode(), mavlink_server_address1)
    time.sleep(0.5)
    mavlink_sock2.sendto((data+port_array[1]).encode(), mavlink_server_address2)
    time.sleep(0.5)
   
    mavlink_sock3.sendto((data+port_array[2]).encode(), mavlink_server_address3)
    time.sleep(0.5)
    
    mavlink_sock4.sendto((data+port_array[3]).encode(), mavlink_server_address4)
    time.sleep(0.5)
  
    mavlink_sock5.sendto((data+port_array[4]).encode(), mavlink_server_address5)
    time.sleep(0.5)
   
    mavlink_sock6.sendto((data+port_array[5]).encode(), mavlink_server_address6)
    time.sleep(0.5)

    mavlink_sock7.sendto((data+port_array[6]).encode(), mavlink_server_address7)

    time.sleep(0.5)
    mavlink_sock8.sendto((data+port_array[7]).encode(), mavlink_server_address8)
    time.sleep(0.5)
    mavlink_sock9.sendto((data+port_array[8]).encode(), mavlink_server_address9)
    time.sleep(0.5)
    mavlink_sock10.sendto((data+port_array[9]).encode(), mavlink_server_address10)
    """
    return True


def mavlink_remove(uav):
    global master_udp
    data = str("remove" + "," + str(uav))
    print(data)
    # True only once the master ACKed the command; the failure reason is
    # recorded for the request (swarm_link.collect_failures)
    return bool(master_udp.sendto(data.encode(), adderss.get(2)))


def bot_remove(remove_uav_num):
    print("!!!bot_remove!!")

    data = "remove_bot" + "," + str(remove_uav_num)
    print("remove_link_num", remove_uav_num)
    """
    udp_socket.sendto(str(data).encode(), server_address1)
    time.sleep(0.5)
    udp_socket2.sendto(str(data).encode(), server_address2)
    time.sleep(0.5)
    """
    udp_socket3.sendto(str(data).encode(), server_address3)
    time.sleep(0.5)
    """
    udp_socket4.sendto(str(data).encode(), server_address4)
    time.sleep(0.5)
    """
    udp_socket5.sendto(str(data).encode(), server_address5)
    time.sleep(0.5)
    """
    udp_socket6.sendto(str(data).encode(), server_address6)
    time.sleep(0.5)

    udp_socket7.sendto(str(data).encode(), server_address7)

    time.sleep(0.5)
    udp_socket8.sendto(str(data).encode(), server_address8)
    time.sleep(0.5)
    udp_socket9.sendto(str(data).encode(), server_address9)
    time.sleep(0.5)
    """
    udp_socket10.sendto(str(data).encode(), server_address10)
    return True


def landing_mission_send(mission):
    for num in mission:
        num.reverse()
    global master_udp
    data = str("home,{}".format(mission))
    master_udp.sendto(data.encode(), adderss.get(2))
    return True


def navigate(center_latlon, gridspacing, coverage, ids):
    global master_udp, origin
    latlng = str(str(center_latlon[0][1]) + "," + str(center_latlon[0][0]))
    data = str(
        "navigate"
        + ","
        + str(latlng)
        + ","
        + str(1)
        + ","
        + str(gridspacing)
        + ","
        + json.dumps(coverage)
    )

    master_udp.sendto(data.encode(), adderss.get(2))
    curve = BezierCurve(
        origin=origin,
        center_latitude=center_latlon[0][1],
        center_longitude=center_latlon[0][0],
        coverage_area=coverage,
        grid_space=gridspacing,
        num_of_drones=1,
        uav_ids=ids,
    )
    curve.GridFormation()
    curve.generate_bezier_curve()
    path = curve.return_latlon()
    time_sample = TimeCalculation(
        missions=curve.search_grid, speed=18, loiter_radius=250
    )
    return path, time_sample.max_time()


def loiter(center_latlon, direction):
    global master_udp
    s = str(str(center_latlon[0][1]) + "," + str(center_latlon[0][0]))
    data = str("loiter pointer" + "," + str(s) + "," + str(direction))
    print(data)
    master_udp.sendto(data.encode(), adderss.get(2))
    return True


def skip_point(skip_waypoint):
    global master_udp
    data = str("skip" + "," + str(skip_waypoint))
    master_udp.sendto(data.encode(), adderss.get(2))
    return True


def send_alts(alts):
    global master_udp
    data = str("alt" + "," + str(alts))
    print(data, adderss.get(2))
    master_udp.sendto(data.encode(), adderss.get(2))
    return True


def splitmission(center_latlon, uavs, gridspace, coverage, poses=None):
    global master_udp, origin
    # group_split_center_lat_lon_array_len(uavs)_grid_space_coverage_area
    for latlon in center_latlon:
        latlon.reverse()
        latlon[0] = float(latlon[0])
        latlon[1] = float(latlon[1])
    data = str(
        "split"
        + "_"
        + json.dumps(center_latlon)
        + "_"
        + json.dumps(uavs)
        + "_"
        + json.dumps(gridspace)
        + "_"
        + json.dumps(coverage)
    )
    try:
        split = AutoSplitMission(
            origin=origin,
            center_lat_lons=center_latlon,
            coverage_area=coverage,
            drone_list=uavs,
            grid_spacing=gridspace,
        )
    except Exception:
        # No preview: the command still goes out as before, with no flips
        master_udp.sendto(data.encode(), adderss.get(2))
        raise
    # Same start-end decision for the GCS preview and the swarm computer
    data += _lane_flips(split, poses)
    master_udp.sendto(data.encode(), adderss.get(2))
    path = split.return_latlon()
    return path


def specificsplit(center_latlon, uavs, gridspace, coverage, poses=None):
    global master_udp, origin
    grid = []
    coverageSpace = []
    for i in range(len(uavs)):
        grid.append(gridspace)
        coverageSpace.append(coverage)
    print(center_latlon, uavs, gridspace, coverage)
    split = SpecificSplitMission(
        origin=origin,
        center_lat_lons=center_latlon,
        drone_array=uavs,
        grid_spacing=grid,
        coverage_area=coverageSpace,
    )
    split.GroupSplitting(
        center_lat_lons=center_latlon,
        drone_array=uavs,
        grid_spacing=grid,
        coverage_area=coverageSpace,
    )
    # Same start-end decision for the GCS preview and the swarm computer
    suffix = _lane_flips(split, poses)
    path = split.return_latlon()
    data = str(
        "specificsplit"
        + "_"
        + json.dumps(center_latlon)
        + "_"
        + json.dumps(uavs)
        + "_"
        + json.dumps(grid)
        + "_"
        + json.dumps(coverageSpace)
    ) + suffix
    master_udp.sendto(data.encode(), adderss.get(2))
    # split.waypoints/path store (lon, lat) pairs; TimeCalculation's haversine
    # call expects (lat, lon), so swap before estimating flight time.
    missions = [[(lat, lon) for lon, lat in segment] for segment in path]
    time_sample = TimeCalculation(missions=missions, speed=20, loiter_radius=250)
    return path, time_sample.max_time()
