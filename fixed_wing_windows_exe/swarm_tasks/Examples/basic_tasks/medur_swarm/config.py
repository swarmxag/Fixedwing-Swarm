"""Static configuration and tuning constants for the fixed-wing swarm script.

Nothing in this module is ever reassigned at runtime -- values that change
while the swarm is running (connected vehicles, origin, per-bot task state,
...) live in state.py instead.
"""

import os

# Persisted geofence/origin drawn by the operator in the GCS. Read at
# startup (main.py) and re-read whenever a "geofence" or "search" command
# needs the latest drawn fence.
RECTANGLES_PATH = os.path.join(
    os.path.expanduser("~"), "Documents", "swarm_env", "rectangles.yaml"
)

# --- MAVLink / networking -----------------------------------------------

# sys_id -> local mavlink UDP port the corresponding SITL/companion computer
# listens on.
PORT_DICT = {
    1: 14551,
    2: 14552,
    3: 14553,
    4: 14554,
    5: 14555,
    6: 14556,
    7: 14557,
    8: 14558,
    9: 14559,
    10: 14560,
    11: 14561,
    12: 14562,
    13: 14563,
    14: 14564,
    15: 14565,
}

# Parallel connection (uav/connection.py). None -> one worker per endpoint.
CONNECT_MAX_WORKERS = None
# Whole-cycle cap = longest heartbeat timeout + this. Covers dronekit's
# unbounded "wait until board has booted" step after the first heartbeat.
CONNECT_DEADLINE_GRACE_S = 60

# --- In-flight MAVLink link watch (uav/link_monitor.py) ---------------------
# No heartbeat for LINK_STALE_S: the UAV's bot is held (its mission does not
# advance on frozen telemetry). LINK_LOST_S: reported as lost. When heartbeats
# return, the bot is moved to the aircraft's first fresh GPS position and the
# mission continues; no position within LINK_POSITION_WAIT_S -> ask the
# autopilot for its telemetry streams again. A link whose dronekit threads
# stopped is reconnected on the same slot, retrying every LINK_RECONNECT_RETRY_S.
LINK_STALE_S = 3.0
LINK_LOST_S = 10.0
LINK_CHECK_INTERVAL_S = 0.5
LINK_POSITION_WAIT_S = 3.0
LINK_RECONNECT_TIMEOUT_S = 30
LINK_RECONNECT_RETRY_S = 5.0

# Pinged on promotion (sockets.CHECK_network_connection): a UAV whose IP does
# not answer got a 1 s heartbeat timeout instead of 30 s. The old
# 192.168.0.151-165 list is not used on any current network -- every ping
# failed (~4 s each, before connecting) and every UAV then had only 1 s to send
# a heartbeat. Empty: no pinging, every UAV gets the full 30 s
# (state.heartbeat_ip_timeout); connections run in parallel.
HEARTBEAT_IP = []

# --- Coordinate conversion --------------------------------------------------

END_DISTANCE = 500000
RADIUS_OF_EARTH = 6378100.0  # metres

# --- Per-tick sleep, keyed by current fleet size ---------------------------

SLEEP_TIMES = {
    15: 0.1,
    14: 0.1,
    13: 0.1,
    12: 0.1,
    11: 0.1,
    10: 0.1,
    9: 0.1,
    8: 0.11,
    7: 0.11,
    6: 0.12,
    5: 0.12,
    4: 0.123,
    3: 0.125,
    2: 0.13,
    1: 0.13,
}

# Shortest time between two GUIDED position commands (simple_goto) to one UAV,
# seconds -- see uav/goto.py. Each one resets ArduPlane's altitude target to
# the current altitude, so sending one every tick above stalls climbs.
GOTO_MIN_INTERVAL_S = 1.0

# --- GPS resync ---------------------------------------------------------

# Seconds between real-GPS corrections per bot. Also how often an idle bot is
# moved to its UAV's GPS while no command is running (main.py), so a UAV that
# took off and circles its first guided point is not shown, or avoided, at home.
GPS_RESYNC_INTERVAL = 2.0

# --- Which UAVs take mission commands (uav/airborne.py) ---------------------
#
# A UAV is included in a mission command only if it is armed AND either in
# GUIDED or at/above its own takeoff height (sent by the server at takeoff)
# minus this tolerance. A UAV still on the ground or climbing is left out, so
# after it takes off it goes to its first guided point and waits for its own
# command instead of flying a goal given to the others earlier.
TAKEOFF_REACHED_TOLERANCE_M = 5.0

# --- Virtual-leader pacing (see uav/guidance.py for the rationale) ---------

UAV_MAX_VIRTUAL_STEP = 1.0
UAV_FOLLOW_WINDOW_M = 700.0  # centre of the full-pace/crawl transition
UAV_MAX_VIRTUAL_LEAD_M = 700.0  # expected worst-case lead at UAV_MIN_VIRTUAL_STEP
UAV_MIN_VIRTUAL_STEP = 0.15  # floor once well past UAV_FOLLOW_WINDOW_M -- never 0
# Width of the linear ramp centred on UAV_FOLLOW_WINDOW_M: step_size is
# UAV_MAX_VIRTUAL_STEP at (UAV_FOLLOW_WINDOW_M - ramp/2) and below, and
# UAV_MIN_VIRTUAL_STEP at (UAV_FOLLOW_WINDOW_M + ramp/2) and above, sliding
# smoothly in between. A hard single-point threshold here chatters: real
# GPS/bot-motion noise straddling the cutoff flips step_size between the
# two extremes almost every tick (observed directly in flight logs -- `dis`
# oscillating a few metres either side of the threshold, step_size flipping
# 1.0/0.15/1.0/0.15 tick to tick). The ramp removes the cutoff entirely, so
# there's nothing for that noise to trigger a full-swing flip on.
UAV_FOLLOW_RAMP_M = 100.0

# --- Groundspeed pacing (uav/guidance.py _groundspeed_step_size) -----------
#
# The bot's distance per tick is min(cmd.speed, bot.max_speed) * step_size in
# sim units (utils/robot.py move/step). With a FIXED step_size that works out
# to ~3 m per tick, and the tick period is SLEEP_TIMES[num_bots] plus however
# long the loop body takes -- so the virtual leader's effective ground speed
# landed somewhere around 15-30 m/s and drifted with bot count and CPU load,
# untethered from the aircraft's real speed. The aircraft then either
# overran the bot (and, having reached its GUIDED target, started loitering
# on it until the bot caught up) or fell behind it.
#
# Deriving step_size from (live groundspeed x measured dt) instead makes the
# bot cover exactly what the aircraft covers, so the lead between them stays
# constant by construction -- no runaway lead to brake for, and no overrun.
GROUNDSPEED_PACING = True

# --- Bot <-> UAV leash (uav/guidance.py _leash_factor) ----------------------
#
# Groundspeed pacing alone never lets the bot react to WHERE its UAV is, so
# once the UAV fell behind (a turn, a slow climb, a late handoff) the bot kept
# going at full speed and the gap only grew (observed: lead -1.3 km). The leash
# scales the bot's step so it holds UAV_BOT_GAP_M ahead of its UAV: it slows
# for a lagging UAV and pulls ahead of one catching up.
LEASH_PACING = True
# Gap the leash holds between the bot and its UAV, metres. About 20 m of it is
# used up by a 1 s telemetry delay, so 75 flies as roughly 55 m.
UAV_BOT_GAP_M = 40.0
# Waypoint distance ahead of the BOT, metres. None -> each UAV's live
# WP_LOITER_RAD + UAV_LOOKAHEAD_RADIUS_MARGIN_M. A target only just outside the
# loiter circle makes ArduPlane fly alongside it, so keep the margin generous.
UAV_LOOKAHEAD_M = None
UAV_LOOKAHEAD_RADIUS_MARGIN_M = 200.0
# Gap error (m) over which the factor goes from 1.0 to its clamp.
LEASH_RAMP_M = 60.0
LEASH_MIN_FACTOR = 0.15  # never 0: a frozen bot freezes the waypoint
LEASH_MAX_FACTOR = 1.5

# --- Bot <-> bot avoidance (uav/guidance.py smooth_bot_avoidance) -----------
#
# Replaces disp_field(neighbourhood_radius=100) in advance_bot_with_uav_pacing,
# whose radial 150/r push cancelled the goal pull head-on and parked two bots
# against each other. This one also slides each bot sideways past the other.
# False -> the old disp_field behaviour.
BOT_SMOOTH_AVOIDANCE = True
# Sim units (half-scale): 50 -> avoidance starts 100 m apart.
BOT_AVOID_RADIUS = 60.0
# Push straight away at contact; the goal pull is ~15 for comparison.
BOT_AVOID_GAIN = 20.0
# Sideways slide at contact -- what actually gets the bots past each other.
BOT_AVOID_TANGENT_GAIN = 25.0

# --- Bots give way early (uav/guidance.py give_way_heading) -----------------
#
# smooth_bot_avoidance only reacts inside BOT_AVOID_RADIUS (120 m), less than
# the 150 m arc a bot needs just to turn: on 25 Dec UAV 1 and UAV 2 crossed
# 2.3 m apart (10 m height between them). Here each bot looks HORIZON_S
# ahead; if two would pass closer than SEPARATION_M, the higher UAV id gives
# way -- it takes the heading nearest its goal whose arc-then-straight track
# keeps SEPARATION_M (passing behind or in front, whichever is shorter); the
# lower id holds its course. Only the bot's heading changes: arc turns,
# pacing and leash are as before. False -> today's behaviour exactly.
BOT_GIVE_WAY = True
BOT_GIVE_WAY_SEPARATION_M = 75.0
BOT_GIVE_WAY_HORIZON_S = 30.0
# Back to the goal once its direct heading misses by this x SEPARATION_M.
BOT_GIVE_WAY_CLEAR_FACTOR = 1.3
# Candidate headings are tried in these steps, nearest the goal first.
BOT_GIVE_WAY_STEP_DEG = 10.0
# Upper clamp on the measured dt, so one stalled tick (GUI redraw, mission
# preempt, a blocking telemetry read) advances the bot by at most this much
# time's worth of travel instead of teleporting it forward.
BOT_STEP_MAX_DT_S = 0.5

# --- Bot turns like its aircraft (uav/guidance.py arc_limited_turn) ---------
#
# Bot.move turns through almost any angle in one tick, while the aircraft
# swings round a wide turn. On every new goal or direction change the bot
# snapped round, so the two separated by 120-450 m for 4-30 s (18 Dec logs)
# and bot-to-bot avoidance protected the wrong positions. The bot now flies
# circular arcs: turning by step/R while moving `step` keeps the path radius
# exactly R at any speed (leash-slowed or not).
#   R = the UAV's own |WP_LOITER_RAD| (read-only, live; usually 300 m), never
#       tighter than the bank radius V^2/(g*tan(UAV_MAX_BANK_DEG)) -- 85 m at
#       22 m/s for 30 deg. The bank radius alone while WP_LOITER_RAD is not
#       known yet, or with BOT_TURN_RADIUS_FROM_LOITER = False.
# A waypoint inside the bot's turn circle counts as passed (no orbiting it).
# Goal loiter circle: joined on a bank-radius arc, then flown in the
# aircraft's loiter direction. Set UAV_MAX_BANK_DEG to the aircraft's
# ROLL_LIMIT_DEG. BOT_TURN_LIMIT = False -> the old instant turn everywhere.
BOT_TURN_LIMIT = True
BOT_TURN_RADIUS_FROM_LOITER = True
# Bot turn radius = WP_LOITER_RAD x this (only with BOT_TURN_RADIUS_FROM_LOITER).
# 1.0 -> 300 m for a 300 m loiter radius, 0.5 -> 150 m, 0.3 -> 90 m. Search /
# split lanes are ~100 m apart with ~180 m lane-end loops: a turn wider than
# the loop skips the Bezier path, so keep it <= ~0.6 there. Each bot prints
# "[bot-turn]" with the radius it uses whenever that changes.
BOT_TURN_LOITER_SCALE = 0.5
UAV_MAX_BANK_DEG = 60.0
# Bank-radius speed floor, m/s.
BOT_TURN_MIN_SPEED_MPS = 20.0

# --- Lane missions: entry end and lane following ---------------------------
#
# Search / split / specific split lanes all start at the WEST end of a UAV's
# strip. Which UAVs start from the east end instead is decided by the SERVER
# (Xag-Server lane_entry.py, switch NEARER_END there) -- the same decision is
# used for its GCS preview and sent with the command (";flip=[ids]"), so the
# flown path always matches the GCS. This side only applies that list
# (tasks/lane_entry.py); there is deliberately no switch here.
# On straight lane legs the bot steers at a point on the lane line this far
# ahead of itself (x its turn radius) instead of at the far lane end, so a bot
# that is off the lane rejoins it rather than cutting a diagonal across other
# lanes (guidance.lane_follow_target). False -> steer at the lane end (old).
LANE_FOLLOW = True
# 1.5 settled bots onto the lane soonest in a replay of the 25 Dec search
# (1.0 overshoots after a wide turn, 2.0 converges slower).
LANE_FOLLOW_LOOKAHEAD_SCALE = 1.5
# Look-ahead, sim units, while the bot's turn radius is not known.
LANE_FOLLOW_MIN_LOOKAHEAD_SIM = 50.0

# --- Final-goal -> guided-circle handoff (tasks/runner.py) -----------------
#
# The handoff fires when the real UAV is within its live WP_LOITER_RAD of the
# final goal. That alone depends on a tick sampling the aircraft while it is
# inside the radius, which a mid-flight radius reduction can defeat. So the
# closest approach is also latched: once the aircraft has come within
# (radius * GOAL_CLOSEST_APPROACH_FACTOR) and then started receding by more
# than GOAL_RECEDE_MARGIN_M, it has made its pass and the circle starts.
GOAL_CLOSEST_APPROACH_FACTOR = 2.0
GOAL_RECEDE_MARGIN_M = 100.0

# The guided-circle ring is generated once at handoff, but the aircraft's own
# orbit follows WP_LOITER_RAD live (the autopilot flies it). Rebuild the ring
# when the live radius has moved more than this from the one it was drawn at,
# so a mid-flight radius change is reflected on the plot instead of leaving a
# stale circle at the old size. Metres.
CIRCLE_RADIUS_REDRAW_TOLERANCE_M = 5.0
# Goal loiter: the bot rides the real UAV's orbit on the WP_LOITER_RAD circle
# (guidance.advance_bot_on_loiter_circle). Per-tick bot travel is capped at
# this many times the UAV's ground speed, so it glides onto the circle.
GUIDED_CIRCLE_BOT_CATCHUP = 3.0
# Ground speed used for that cap when telemetry reports 0, m/s.
GUIDED_CIRCLE_BOT_FALLBACK_SPEED_MS = 20.0
# Loiter rings (tasks/runner.py _assign_loiter_ring/_pick_ring): each UAV
# circling a goal gets its own WP_LOITER_RAD, written back to the original
# when it stops circling. False -> no parameter writes.
#
# Normal mode: RING_COUNT rings spread over (lowest radius in the group) ..
# + RING_BAND_M; a UAV takes the first ring with nobody on it within
# RING_MIN_VERTICAL_M of its height. With the 10 m different_height step:
# rings 600/650/700, drones on one ring 30 m apart in height, 10 drones fit
# in the band. Only if all are blocked: rings outside it every RING_STEP_M.
# Same-altitude mode: base + k * RING_STEP_M (height can't separate them).
# Simulated closest approach, same height, 18/25 m/s: 50 m apart ~47 m,
# 60 m ~57 m without avoidance (about 90-100 m with it); 10 m apart ~9 m.
GUIDED_CIRCLE_RINGS = False
GUIDED_CIRCLE_RING_COUNT = 3
GUIDED_CIRCLE_RING_BAND_M = 100.0
GUIDED_CIRCLE_RING_MIN_VERTICAL_M = 25.0
GUIDED_CIRCLE_RING_STEP_M = 60.0
# Final goals closer than this (metres) count as the same goal for rings.
GUIDED_CIRCLE_SAME_GOAL_M = 50.0

# This is only a maximum for original grid waypoints. It is capped by the
# next leg length, and is never used for dense Bezier interpolation points.
SEARCH_UAV_FLYBY_RADIUS_M = 100.0
# Final-waypoint fly-by radius is the UAV's live loiter radius (WP_LOITER_RAD,
# read per control tick by guidance._uav_loiter_radius_m) plus this margin, so
# it tracks any in-flight loiter-radius change instead of being pinned to one
# number. There is no default radius: when the aircraft's value is not known,
# nothing that needs it is guessed (see uav/loiter.py).
UAV_FINAL_WAYPOINT_RADIUS_MARGIN_M = 150.0
# A goal whose loiter circle (live WP_LOITER_RAD plus this margin) would leave
# the fence is refused. The server uses the same value (fence_guard.LOITER_MARGIN_M).
GEOFENCE_LOITER_MARGIN_M = 50.0
UAV_CURVE_POINT_SWITCH_RADIUS = 3.0  # sim units, bot-only progression

# Forward guidance distance for fixed-wing aircraft on a Bezier turn, in
# real (unscaled) metres. The bot still follows each sample for CVG safety.
UAV_CURVE_LOOKAHEAD_M = 0.0

# Print real UAV-to-bot separation for every moving command, once per bot
# control tick, but only while the real UAV is AHEAD of its bot (signed lead
# > 0); set False for a quiet console.
#
# Off by default: at ~10 ticks a second per bot this buried every line that
# answers a post-flight question ([cmd], [connect], [link], [airborne],
# [fence]) under thousands of per-tick lines. The same numbers are in the
# periodic [trace] block below and, per 0.5 s, in uav*_distance_*.csv. Turn it
# on to debug the pacing/leash itself.
BOT_SYNC_DEBUG = False

# --- Flight trace (uav/trace.py) -------------------------------------------
#
# Event-driven, so the console stays readable:
#   [trace]        a snapshot after every command is applied: per UAV its
#                  mode, armed state, altitude, commanded height, UAV-to-bot
#                  distance and task, then the height map.
#   [bot-distance] a UAV whose bot is over UAV_BOT_WARN_M away.
#   [mode]         a UAV's flight mode changed (AUTO -> GUIDED).
#   [proximity]    two aircraft within UAV_PROXIMITY_WARN_M, measured from live
#                  GPS (never from the bots, which can drift away from their
#                  aircraft), and one "clear" line when that pair opens up.
# Read-only: nothing here can move a bot or an aircraft.
TRACE_ENABLED = True
# Also print the [trace] block every this many seconds. 0 = only on commands.
TRACE_INTERVAL_S = 0.0
# While any UAV has an active task, print one compact [gap] line every this
# many seconds with the UAV-to-bot distance of each UAV that has one, so the
# gap can be followed through a flight without the per-tick [bot-sync] flood.
# Nothing prints while every bot is idle. 0 turns it off.
BOT_GAP_LOG_INTERVAL_S = 10.0
# --- Bot/aircraft synchronisation ------------------------------------------
#
# When a command arrives, a bot further than this from its aircraft is moved
# onto it (uav/telemetry.py:sync_swarm_with_telemetry), so the command starts
# from where the aircraft actually is and smooth_bot_avoidance -- which reads
# only the simulated bots -- separates real positions again. A bot still
# holding the healthy UAV_BOT_GAP_M lead is already in sync and is left alone,
# which keeps mission progress for UAVs the command does not select.
# 0 = move every bot on every command.
COMMAND_RESYNC_TOLERANCE_M = 100.0

# Hold a bot's task while its aircraft is not in GUIDED (uav/mode_gate.py).
# ArduPlane refuses a guided target in any other mode, so the task would
# otherwise drive the bot away from an aircraft that is ignoring it. False
# restores the old behaviour: the task runs and every target is rejected.
MODE_GATE_ENABLED = True

# Gap watchdog (uav/mode_gate.py:ready, so every command loop that drives a
# bot): while its aircraft is in GUIDED, a bot further than this from it is
# moved back onto it (telemetry.reanchor -- position, heading and the state
# derived from both). Healthy flight keeps the gap at about 5-65 m, so this
# only catches real divergence: after RTL/AUTO -> GUIDED, a bot that ran off
# on the loiter ring, a telemetry hiccup. The aircraft is not commanded by
# the resync itself; its next guided target is simply built from the
# aircraft's own position (see the notes in uav/mode_gate.py). 0 disables it.
BOT_RESYNC_GAP_M = 100.0
# At most one watchdog resync per UAV in this many seconds, so a bot that
# drifts off again (on the ring, while the aircraft is still turning back
# onto its circle) is pulled back every few seconds, not on every tick.
BOT_RESYNC_INTERVAL_S = 2.0
# How often the gap is measured per UAV, in seconds (a lat/lon conversion
# and a distance each time; the loops tick ~10 times a second).
BOT_RESYNC_CHECK_S = 1.0
# Resync only while the aircraft is nearly wings-level, |roll| at most this
# many degrees. The new guided target goes along the aircraft's nose, so a
# resync in the middle of a 30-degree turn would make it roll out of that
# turn and turn again (an extra S-turn). A gap over the limit is still caught
# once the aircraft rolls out. None = resync at any roll. Unknown roll (no
# attitude telemetry) never blocks the resync.
BOT_RESYNC_MAX_ROLL_DEG = 15.0

# Metres between a UAV and its bot above which it is reported. A healthy follow
# sits near UAV_BOT_GAP_M (50 m), so this flags a bot that has been left behind
# or has drifted away. 0 disables it.
UAV_BOT_WARN_M = 150.0
# 0 disables the close-approach warning.
UAV_PROXIMITY_WARN_M = 70.0
# How often pairs are checked, and the least time between two warnings about
# the SAME pair -- a pair that stays close warns at this interval, not on
# every check.
PROXIMITY_INTERVAL_S = 0.5
PROXIMITY_WARN_INTERVAL_S = 5.0

# CSV log of each listed UAV's distance to its bot and its look-ahead point
# (read-only, see uav/distance_log.py). DISTANCE_LOG_UAV_IDS are UAV numbers in
# pos_array; one file per UAV per program start. A UAV not connected writes
# only the header. False turns it off.
DISTANCE_LOG_ENABLED = True
DISTANCE_LOG_UAV_IDS = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]
DISTANCE_LOG_INTERVAL_S = 0.5
DISTANCE_LOG_DIR = os.path.join(
    os.path.expanduser("~"), "Documents", "swarm_env", "distance_logs"
)

# File copy of everything the swarm prints (see console_log.py) -- the swarm's
# equivalent of the server's skybrushd.log. One file per program start,
# rotated at MAX_BYTES with BACKUPS kept, so a long flight can't fill the
# disk: with BOT_SYNC_DEBUG on, five bots write roughly 5 KB/s (~18 MB/h).
# False turns it off and leaves stdout/stderr untouched.
CONSOLE_LOG_ENABLED = True
CONSOLE_LOG_DIR = os.path.join(
    os.path.expanduser("~"), "Documents", "swarm_env", "console_logs"
)
CONSOLE_LOG_MAX_BYTES = 20_000_000
CONSOLE_LOG_BACKUPS = 5

# Show the matplotlib reference plot window. False keeps every plot
# computation (the figure is still built and updated off-screen) but never
# opens or redraws a window.
SHOW_PLOT = True

# A fixed-wing can't turn on a dime, so a wide switch radius issues the next
# CSV point's command while still approaching the current one -- turn
# anticipation, the way a real AUTO mission's WP_RADIUS acceptance works.
# The last point of a run keeps the tighter tolerance since that is where
# mission completion is actually judged.
MISSION_POINT_SWITCH_RADIUS = 15  # sim units; tune to airframe turn radius
MISSION_FINAL_POINT_RADIUS = 10

# --- Real-UAV to real-UAV separation (collision avoidance) -----------------
#
# Computed from every connected vehicle's *live GPS*, independent of the
# simulated bots' own separation -- once each real aircraft is being paced
# individually (advance_bot_with_uav_pacing / compute_lookahead_target),
# the bots no longer necessarily track real separation closely enough for
# disp_field alone to be a meaningful safety margin between the real
# aircraft. See uav/guidance.py:real_uav_avoidance_vector.

# Real-world radius (metres) within which two real UAVs start pushing each
# other's guidance target apart.
UAV_COLLISION_AVOID_RADIUS_M = 150.0
# How strongly that push is applied to the final guidance target (0 = off).
# The push per neighbour is a UNIT vector scaled by weight (1 at zero
# separation, 0 at the radius) times this gain, in SIM units -- so the real
# displacement of the commanded point is 2 * weight * gain metres. At the
# old 0.6 that was 1.2 m at its absolute maximum, i.e. nothing at all next to
# a ~200 m fixed-wing turn radius; the term was wired up but could never
# actually move an aircraft. 50 gives it authority on the scale of the
# separations it is trying to defend:
#     10 m apart -> 93 m shift    50 m apart -> 67 m shift
#     25 m apart -> 83 m shift   100 m apart -> 33 m shift
UAV_COLLISION_AVOID_GAIN = 50.0

# --- Terrain data ---------------------------------------------------------

# Folder of SRTM .hgt tiles. terrain_gate reads from it and terrain_data
# downloads into it, so both must agree on this one path.
TERRAIN_DIR = os.environ.get(
    "XAG_TERRAIN_DIR",
    os.path.join(os.path.expanduser("~"), "Documents", "swarm_env", "terrain"),
)

# Ground fetched beyond the fence polygon on every side. The terrain gate
# samples past the polygon edge (1 km corridors, loiter radius + 1 km, 3 km on
# an altitude change), and a route check fails if a tile it touches is missing.
TERRAIN_FENCE_MARGIN_M = 5000.0
