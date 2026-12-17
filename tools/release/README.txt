===============================================================================
  XAG FIXED-WING SWARM  -  USER GUIDE
===============================================================================

This guide is for installing and running the XAG Fixed-Wing Swarm software
from "Xag FixedWing Swarm <version> Setup.exe". You do not need Python,
Node.js or any developer tools.

Contents
  1. What gets installed
  2. Installing
  3. Starting the software
  4. Choosing how the swarm runs (one laptop, or onboard computers)
  5. Normal flight sequence
  6. Simulation
  7. Settings you can change (no reinstall needed)
  8. Upgrading and uninstalling
  9. Troubleshooting
 10. Where things are stored


-------------------------------------------------------------------------------
1. WHAT GETS INSTALLED
-------------------------------------------------------------------------------

Default folder: C:\Xag FixedWing Swarm

  Xag_Swarm_FixedWing_GCS.exe   The launcher. Always start the software with this
                                (or the desktop shortcut).
  xag_swarm_settings.json       Your settings: role, node id, ports, paths.
  swarm_nodes.example.json      Example node table (see section 4).
  server\                       Ground-station server.
  gui\                          The GCS screen ("XAG Swarm GCS").
  swarm_server\                 The swarm program (medur_fixed_wing.exe) and the
                                guided plan runner (medur_plan_runner.exe).
  simulator\                    ArduPlane simulator for testing on the ground.
  terrain\                      Terrain data, downloaded automatically when needed.

Shortcuts:
  Desktop      XAG Fixed-Wing Swarm
  Start menu   XAG Fixed-Wing Swarm, Edit settings, Read me, Uninstall


-------------------------------------------------------------------------------
2. INSTALLING
-------------------------------------------------------------------------------

1. Copy "Xag FixedWing Swarm <version> Setup.exe" to the laptop.
2. Double-click it and accept the administrator prompt.
3. Keep the folder C:\Xag FixedWing Swarm unless you have a reason to change it.
   Do NOT install into "Program Files": the software writes files into its
   own folder, and Windows blocks that there.
4. Leave both options ticked:
     - Create a desktop shortcut
     - Allow the server and swarm through Windows Firewall
   Without the firewall rules, UAVs and swarm commands may be blocked.
5. Finish. You can start the software straight away.


-------------------------------------------------------------------------------
3. STARTING THE SOFTWARE
-------------------------------------------------------------------------------

Double-click "XAG Fixed-Wing Swarm" on the desktop.

With the default settings (role "gcs") you will see:
  - a small launcher window that shows the settings in use,
  - the server window (black console) -- keep it open, it shows errors,
  - the GCS screen, which opens once the server is ready (up to ~60 s).

Before starting, close any other copy of the software, including older
versions. Two copies cannot share the same ports.

To stop: close the GCS screen, the server window and any swarm window.


-------------------------------------------------------------------------------
4. CHOOSING HOW THE SWARM RUNS
-------------------------------------------------------------------------------

The swarm program sends the flight commands for swarm operations (goal,
search, split, ...). It can run in one of two ways:

  * ONE-LAPTOP MODE        the swarm runs on this laptop (default on a
                           fresh install)
  * ONBOARD-COMPUTER MODE  the swarm runs on the UAVs' onboard computers

Choose the mode in the GCS: swarm panel -> "Swarm computers..." button.
Pick the mode, enter each UAV number and the IP of its onboard computer
("+ Add UAV" fills in the next number and IP), press Save. It takes effect
at once; no restart and no file to edit. The GCS saves it in

        Documents\swarm_env\swarm_nodes.json

(no file = one-laptop mode). The IP list is kept when you switch to
one-laptop mode, so switching back needs no retyping.

For safety the GCS refuses to switch while the other mode's swarm is still
running: close the medur_fixed_wing window before switching to onboard
computers, and close the master node's swarm program before switching to
one laptop.

A) ONE-LAPTOP MODE  (simplest; use this for simulation and bench tests)
-----------------------------------------------------------------------
  - "Swarm computers..." -> "Single laptop" -> Save.
  - Keep "role": "gcs" in xag_swarm_settings.json.
  - The swarm program starts by itself when you press SET ORIGIN.
    A new window "medur_fixed_wing" opens.
  - This laptop is always the swarm master. Nothing to promote.
  - Guided plans (Plan Mission -> Guided mission): the plan runner starts by
    itself, in its own window "medur_plan_runner", when you press
    START MISSION the first time.

B) ONBOARD-COMPUTER MODE  (swarm runs on the UAVs' onboard computers)
---------------------------------------------------------------------
  On the GCS laptop:
    1. Swarm panel -> "Swarm computers..." -> "Onboard computers", list
       every onboard computer (UAV 1 = 192.168.6.101, UAV 2 = ...), Save.
       The number is the UAV number; every IP must be different.
    2. Keep "role": "gcs" in xag_swarm_settings.json.

  On EACH onboard computer (Windows):
    1. Install the same Setup.exe.
    2. Start menu -> "Edit settings", set
           "role": "swarm_node",
           "swarm_node_id": "1"        (this computer's UAV number)
       and save.
    3. Start the software. The swarm window and the guided plan runner
       window ("medur_plan_runner") open (no GCS screen); the node waits as
       STANDBY. The plan runner only sends swarm commands while a guided
       plan runs on the master; keep its window open.

  Then in the GCS:
    1. Press SET ORIGIN (the geofence is sent to every node).
    2. In the swarm panel, click the UAV whose computer should be master and
       confirm. It becomes MASTER and connects to the UAVs.
    3. Swarm commands now work. If the master stops answering, the panel
       says "NOT responding"; nothing is switched automatically -- choose a
       new master yourself.

  Using the GCS laptop itself as node 1 (testing with one laptop)
  ----------------------------------------------------------------
  The GCS does NOT start a swarm in this mode. Enter this laptop's own IP
  as UAV 1 under "Swarm computers...", start the software normally (role "gcs"),
  then start node 1 yourself in a Command Prompt window:

        cd /d "C:\Xag FixedWing Swarm\swarm_server"
        set SWARM_NODE_ID=1
        medur_fixed_wing.exe

  Then press SET ORIGIN and promote UAV 1 in the swarm panel.


-------------------------------------------------------------------------------
5. NORMAL FLIGHT SEQUENCE
-------------------------------------------------------------------------------

  1. Start the software (section 3). Power on the UAVs, or start the simulator
     (section 6). The UAVs appear in the GCS UAV list.
  2. Draw the geofence and press SET ORIGIN.
     - One-laptop mode: the swarm window opens.
     - Onboard-computer mode: promote the master now (section 4B).
  3. TAKEOFF: select the UAVs, enter the takeoff height and the height
     difference between UAVs, choose the point, send.
     Each UAV climbs to its own height, then flies to its own guided point
     near the chosen point and circles there.
     Use a height difference greater than 0 so the circles are separated
     in height.
  4. Swarm commands: goal, automate goals, search, split, and the others.
  5. Return / land as usual.

  Changing LOITER RADIUS or SPEED (Settings -> Swarm):
     SELECT THE UAVs FIRST (on the map or in the UAV list), then change the
     value and press Save. With no UAV selected nothing is sent to the
     aircraft, even if a success message appears.
     After a change, the server window shows one "WP_LOITER_RAD" line per UAV.


-------------------------------------------------------------------------------
6. SIMULATION
-------------------------------------------------------------------------------

  - Start the simulation from the GCS (number of UAVs, spacing, pattern,
    vehicle). Simulator windows open; the simulated UAVs appear in the
    UAV list after a few seconds.
  - Then follow section 5 from step 2.
  - One-laptop mode (4A) is the easiest way to simulate.
  - The swarm program and the simulator find this laptop's IP by themselves
    (Ethernet first, then Wi-Fi, otherwise 127.0.0.1). Do not change the
    network connection while a simulation is running.


-------------------------------------------------------------------------------
7. SETTINGS YOU CAN CHANGE  (no reinstall, just restart the software)
-------------------------------------------------------------------------------

A) xag_swarm_settings.json   (Start menu -> "Edit settings")
   Keep the quotes and commas exactly as they are. Leave a value as ""
   to use the default.

   role                  "gcs" = ground station (server + GCS screen)
                         "swarm_node" = onboard computer (swarm only)
   swarm_node_id         Onboard computer only: its UAV number, e.g. "1".
                         Leave "" on the ground station.
   swarm_nodes_file      Other location of swarm_nodes.json. "" = the
                         default Documents\swarm_env\swarm_nodes.json.
   swarm_cmd_port        Default 12008. Must be the SAME on every machine
   swarm_ctl_port        Default 12002. and in swarm_nodes.json.
   plan_runner_port      Guided plan runner, default 12030. SAME on every
                         machine. (Missing in a settings file from an older
                         version = 12030, nothing to add.)
   swarm_state_dir       Where the swarm keeps its journal. "" = default.
   swarm_ack_timeout_s,
   swarm_retries,
   swarm_recover_max_age_s   Command delivery tuning. Leave "".
   server_config         Server settings file (see C).
   server_port           Default 5000.
   server_start_timeout_s    How long to wait for the server. Default 60.
   simulator_dir         "" = the simulator folder of this install.
   run_as_admin          false. Set true only if told to.

B) Documents\swarm_env\swarm_nodes.json
   The mode and the onboard computers' IPs (section 4). Edit it from the
   GCS ("Swarm computers..."), not by hand.

C) C:\Xag FixedWing Swarm\server\etc\conf\skybrush-outdoor.jsonc
   Server settings: MAVLink port (UDP 14550), map cache, terrain folder,
   terrain safety margin. Change only if you know what the setting does.

Upgrading to a newer version keeps your changes to A and C.
B lives in your Documents folder and is never touched by the installer.


-------------------------------------------------------------------------------
8. UPGRADING AND UNINSTALLING
-------------------------------------------------------------------------------

Upgrade:   Close the software, run the newer Setup.exe and install into the
           SAME folder. Your settings are kept.
Uninstall: Start menu -> "Uninstall XAG Fixed-Wing Swarm" (or Windows
           Settings -> Apps). This also removes the firewall rules.
           Your settings files and Documents\swarm_env are left in place.


-------------------------------------------------------------------------------
9. TROUBLESHOOTING
-------------------------------------------------------------------------------

Problem: Error message at start "Settings file ... is not valid JSON".
  -> A quote or comma is missing in xag_swarm_settings.json. Open it with
     "Edit settings" and fix the line the message names.

Problem: "Server not found" / "GUI exe not found".
  -> The installation is incomplete. Run Setup.exe again.

Problem: GCS screen opens but shows no UAVs.
  -> Is another copy of the software (or a developer server) still running?
     Close all copies and start again; UDP port 14550 must be free.
  -> Firewall: re-run Setup.exe with "Allow ... through Windows Firewall"
     ticked, or allow operation_server.exe when Windows asks.
  -> Real UAVs: check the telemetry radio / network sends to this laptop.

Problem: Swarm commands are refused, or "no master selected".
  -> You are in onboard-computer mode.
     Start the node(s), press SET ORIGIN, then promote a master (4B).
     For a one-laptop test, switch to "Single laptop" under
     "Swarm computers..." (4A).

Problem: "Master UAV n is NOT responding (... missed heartbeats)".
  -> The swarm program of node n is not running or cannot be reached.
     Start it (section 4B), check its IP in swarm_nodes.json, check the
     firewall. Then promote it again if the panel asks.

Problem: Promotion refused with a reason:
     unreachable                     node not running / wrong IP / firewall
     no_geofence                     press SET ORIGIN first
     node_not_in_decentralised_mode  node started without its node id
                                     (role "swarm_node" + swarm_node_id,
                                     or SWARM_NODE_ID=<n> before starting)

Problem: SET ORIGIN pressed but no swarm window opens.
  -> One-laptop mode only starts the swarm in "Single laptop" mode. In
     onboard-computer mode the swarm runs on the nodes (section 4B).
  -> A swarm program is already running (check the taskbar); only one may run.

Problem: Changed the loiter radius, but the UAVs keep the old circle.
  -> No UAV was selected when you pressed Save. Select them and save again;
     the server window must show a "WP_LOITER_RAD" line for each UAV.

Problem: "invalid node table" in the server window.
  -> swarm_nodes.json has an error (bad or duplicate IP, missing "nodes").
     Fix it under "Swarm computers..." and press Save.

When asking for help, send:
  - the version (VERSION.txt in the install folder),
  - a photo or copy of the server window and of the swarm window,
  - the message shown in the GCS.


-------------------------------------------------------------------------------
10. WHERE THINGS ARE STORED
-------------------------------------------------------------------------------

  C:\Xag FixedWing Swarm\                     the software and its settings
  C:\Xag FixedWing Swarm\terrain\             terrain tiles (downloaded)
  Documents\swarm_env\swarm_nodes.json        node table (onboard mode)
  Documents\swarm_env\swarm_master.json       last chosen master
  Documents\swarm_env\rectangles.yaml         last geofence / origin
  Documents\swarm_env\missions\               mission files
  %LOCALAPPDATA%\Fixedwing VTOL\XAG-Live Live\Logs\   server logs
