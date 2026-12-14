#!/usr/bin/env python3
"""
UI Rover basestation HUD.

Live GStreamer feed from one of the rover cameras with a minimal overlay:
GPS position, heading, speed, roll/pitch, camera view direction, operation
mode (DRIVE / ARM, same meaning as control_mode in
uirover_simple_hardware/interface_node.py), active camera, link pings,
datalink throughput, link health, and a minimap from the local mapproxy tile
server with waypoints, base station, line of sight and travel history.

Runs as the ROS 2 node `rover_hud` (see RosTelemetry for the topics it reads).
Anything without fresh data (stale_timeout) is shown as N/A.

  position / fix   sensor_msgs/NavSatFix               fix_topic
  fix type / sats  ublox_msgs/NavPVT (optional)        navpvt_topic
  speed / heading  geometry_msgs/TwistWithCovStamped   velocity_topic
                   (heading = GPS course, only while moving)
  roll / pitch     sensor_msgs/Imu                      imu_topic
                   (orientation if filled in, otherwise from the accelerometer)
  mode             std_msgs/UInt8, 0 = DRIVE, 1 = ARM   control_mode_topic
  pings            `ping` from this machine, once per ping_interval per host
  packet loss      share of those pings with no reply within 1 s, over the last
                   loss_window seconds (per host)
  link throughput  byte counters of link_interface (auto: route to rover modem)
  camera           /select_camera service + /active_camera topic (camera_selector
                   on the rover), so only the camera being watched uses bandwidth

Base station position, waypoints and minimap size are saved in state_file
(default ~/.config/uirover/rover_hud.json). The basestation has no GPS of its
own: set it on the map (shift+click), at the rover (B) or with base_lat/base_lon.
Imagery around the rover, base station and waypoints is cached for offline use
by running mapproxy-seed in the background (see MapSeeder).

Video is the RTP/H.264-over-UDP stream sent by uirover_video/camera_stream.cpp
(camera_0 -> udp:5000, camera_1 -> udp:5001). Both streams are received at
all times so switching camera is instant.

Run:   ros2 run uirover_basestation rover_hud
       ros2 run uirover_basestation rover_hud --ros-args -p fake_data:=true -p no_video:=true
Keys:  1/2 or C  switch camera      +/- (or wheel over map)  map zoom
       H         toggle overlay     F / F11       fullscreen
       Q         quit               Esc           leave fullscreen
       F1 / ?    help: all map, waypoint and base station controls
"""

import json
import math
import os
import random
import re
import shutil
import signal
import subprocess
import tempfile
import sys
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from types import SimpleNamespace

import rclpy
from ament_index_python.packages import PackageNotFoundError, get_package_share_directory
from geometry_msgs.msg import TwistWithCovarianceStamped
from rclpy.executors import SingleThreadedExecutor
from rclpy.node import Node
from rclpy.qos import DurabilityPolicy, QoSProfile, ReliabilityPolicy, qos_profile_sensor_data
from sensor_msgs.msg import Imu, NavSatFix, NavSatStatus
from std_msgs.msg import String, UInt8
from uirover_msgs.srv import SelectCamera

try:
    from ublox_msgs.msg import NavPVT
except ImportError:  # NavPVT just adds RTK float/fixed and satellite count
    NavPVT = None

try:
    import cv2
except ImportError:  # the overlay still runs, just without video
    cv2 = None

from PyQt5.QtCore import QPointF, QProcess, QRectF, Qt, QTimer, QUrl
from PyQt5.QtGui import QColor, QFont, QImage, QPainter, QPainterPath, QPen, QPixmap, QPolygonF
from PyQt5.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest
from PyQt5.QtWidgets import QApplication, QWidget


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

TILE_URL = "http://localhost:8080/tiles/satellite/webmercator/{z}/{x}/{y}.png"
TILE_SIZE = 256
DEFAULT_ZOOM = 18
MIN_ZOOM, MAX_ZOOM = 3, 20

# Middle of the Drumheller area that mapproxy/seed.yaml pre-caches.
HOME_LAT, HOME_LON = 51.4536, -112.7162


@dataclass
class CameraConfig:
    name: str
    device: str
    port: int
    width: int
    height: int
    hfov_deg: float  # horizontal FOV, used for the map viewcone


# Matches uirover_bringup/launch/rover.launch.py
CAMERAS = [
    CameraConfig("camera_0", "/dev/video0", 5000, 1920, 1080, 120.0),
    CameraConfig("camera_1", "/dev/video1", 5001, 1280, 720, 120.0),
]

PING_TARGETS = [
    ("BASE MODEM", "192.168.1.20"),
    ("ROVER MODEM", "192.168.1.21"),
    ("ROVER CPU", "192.168.55.1"),
]

# Same meaning as InterfaceNode.control_mode
CONTROL_MODES = {0: "DRIVE", 1: "ARM"}

VIDEO_STALE_S = 1.0
LOSS_WARN_PCT, LOSS_DANGER_PCT = 1.0, 10.0
LINK_HEALTH_TARGET = "ROVER CPU"  # end-to-end ping that decides overall link health

MAP_DEFAULT_SIZE, MAP_MIN_SIZE = 300, 160
TRAIL_MIN_STEP_M = 1.0
TRAIL_MAX_POINTS = 5000

# Background imagery caching with mapproxy-seed: (radius m, zoom levels) seeded
# around the rover (again after it moves PREFETCH_MOVE_M), the base station and
# waypoints. Cache and grid names from mapproxy/mapproxy.yaml.
SEED_CACHE, SEED_GRID = "satellite_cache", "webmercator"
PREFETCH_RINGS = [(1500, range(12, 17)), (600, range(17, 19)), (300, range(19, 20))]
WAYPOINT_RINGS = [(300, range(16, 20))]
PREFETCH_MOVE_M = 150.0
PREFETCH_MAX_ZOOM = 19
PREFETCH_MAX_TILES = 3000  # cap for one "cache this view" (P) request
TILT_WARN_DEG, TILT_DANGER_DEG = 15.0, 25.0

WHITE = QColor(235, 235, 235)
GREY = QColor(170, 170, 170)
GREEN = QColor(80, 220, 110)
AMBER = QColor(255, 190, 60)
RED = QColor(255, 80, 70)
CYAN = QColor(90, 210, 255)
WAYPOINT_C = QColor(255, 120, 230)
BASE_C = QColor(120, 170, 255)
TRAIL_C = QColor(255, 225, 90, 200)
SHADOW = QColor(0, 0, 0, 200)
BACKING = QColor(0, 0, 0, 160)

DESIGN_W, DESIGN_H = 1920.0, 1080.0  # overlay is laid out on this canvas
CX, CY = DESIGN_W / 2, DESIGN_H / 2


# --------------------------------------------------------------------------
# Telemetry
# --------------------------------------------------------------------------

PING_TIMEOUT = math.inf


@dataclass
class PingResult:
    label: str
    host: str
    rtt_ms: float | None = None  # None = no data, PING_TIMEOUT = no reply
    loss_pct: float | None = None  # % of pings unanswered over the loss window, None = no data


# Every field is None until a real source reports it; the overlay shows N/A.
@dataclass
class Telemetry:
    lat: float | None = None
    lon: float | None = None
    fix_type: str | None = None
    satellites: int | None = None
    heading_deg: float | None = None    # rover body, true north, clockwise
    speed_mps: float | None = None      # signed, negative = reversing
    roll_deg: float | None = None       # + = right side down
    pitch_deg: float | None = None      # + = nose up
    control_mode: int | None = None
    pings: list = field(default_factory=lambda: [PingResult(l, h) for l, h in PING_TARGETS])
    link_mbps: float | None = None      # datalink throughput, rx + tx


class FakeTelemetry:
    """Test data (--fake-data): the rover drives a slow figure-eight around HOME."""

    is_fake = True

    PERIOD_S = 600.0
    RADIUS_E_M = 80.0
    RADIUS_N_M = 40.0
    # (mean ms, jitter ms, loss probability)
    PING_PROFILES = [(2.0, 0.5, 0.0), (12.0, 6.0, 0.01), (28.0, 12.0, 0.02)]

    def __init__(self):
        self.t0 = time.monotonic()
        self.state = Telemetry()
        self._next_ping = 0.0
        self._next_link = 0.0
        self._loss_hist = [LossWindow(30.0) for _ in PING_TARGETS]

    def _pos(self, t):
        th = 2 * math.pi * t / self.PERIOD_S
        return self.RADIUS_E_M * math.sin(th), self.RADIUS_N_M * math.sin(th) * math.cos(th)

    def update(self):
        t = time.monotonic() - self.t0
        s = self.state

        e, n = self._pos(t)
        e2, n2 = self._pos(t + 0.5)
        de, dn = (e2 - e) / 0.5, (n2 - n) / 0.5
        s.speed_mps = math.hypot(de, dn) * (1 + 0.08 * math.sin(1.3 * t))
        s.heading_deg = math.degrees(math.atan2(de, dn)) % 360
        s.lat = HOME_LAT + n / 111_320.0
        s.lon = HOME_LON + e / (111_320.0 * math.cos(math.radians(HOME_LAT)))

        s.roll_deg = 6 * math.sin(0.31 * t) + 2.5 * math.sin(1.7 * t) + random.gauss(0, 0.2)
        s.pitch_deg = 4 * math.sin(0.23 * t + 1) + 1.5 * math.sin(2.1 * t) + random.gauss(0, 0.2)

        s.control_mode = int(t // 20) % 2
        s.fix_type = "RTK FLOAT" if int(t // 45) % 3 == 2 else "RTK FIXED"
        s.satellites = 15 + int(round(2 * math.sin(0.05 * t)))

        if t >= self._next_ping:
            self._next_ping = t + 1.0
            now = time.monotonic()
            for ping, hist, (mean, jitter, loss) in zip(s.pings, self._loss_hist, self.PING_PROFILES):
                if random.random() < loss:
                    ping.rtt_ms = PING_TIMEOUT
                else:
                    spike = 140.0 if random.random() < 0.04 else 0.0
                    ping.rtt_ms = max(0.3, random.gauss(mean, jitter)) + spike
                hist.add(ping.rtt_ms != PING_TIMEOUT, now)
                ping.loss_pct = hist.loss_pct(now)

        if t >= self._next_link:
            self._next_link = t + 0.5
            burst = 9.0 * max(0.0, math.sin(0.045 * t)) ** 8
            used = 9 + 3 * math.sin(0.2 * t) + burst + random.gauss(0, 0.6)
            s.link_mbps = max(used, 0.0)

        return s


# --------------------------------------------------------------------------
# Real telemetry
# --------------------------------------------------------------------------

class LossWindow:
    """Packet loss over the last window_s seconds of ping results."""

    def __init__(self, window_s):
        self.window_s = window_s
        self._results = deque()  # (monotonic time, replied)

    def add(self, replied, now):
        self._results.append((now, replied))
        self._trim(now)

    def _trim(self, now):
        while self._results and now - self._results[0][0] > self.window_s:
            self._results.popleft()

    def loss_pct(self, now):
        """% of pings in the window without a reply, or None if there are none."""
        self._trim(now)
        if not self._results:
            return None
        lost = sum(1 for _, replied in self._results if not replied)
        return 100.0 * lost / len(self._results)


class PingMonitor:
    """Pings each host from this machine once per interval, one thread per host.

    Every ping is one probe for packet loss: a ping that gets no reply within
    1 s (or cannot be sent, e.g. no route) counts as lost.
    """

    def __init__(self, hosts, interval_s, loss_window_s, logger):
        self.interval_s = interval_s
        self.logger = logger
        self._results = {h: (None, 0.0) for h in hosts}  # host -> (rtt, time measured)
        self._loss = {h: LossWindow(loss_window_s) for h in hosts}
        self._lock = threading.Lock()
        for h in hosts:
            threading.Thread(target=self._run, args=(h,), name=f"ping-{h}", daemon=True).start()

    def _run(self, host):
        while True:
            start = time.monotonic()
            try:
                out = subprocess.run(["ping", "-n", "-c", "1", "-W", "1", host],
                                     capture_output=True, text=True, timeout=3).stdout
                m = re.search(r"time[=<]([\d.]+)", out)
                rtt = float(m.group(1)) if m else PING_TIMEOUT
            except FileNotFoundError:
                self.logger.error("`ping` not found; ping status will stay N/A")
                return
            except subprocess.TimeoutExpired:
                rtt = PING_TIMEOUT
            now = time.monotonic()
            with self._lock:
                self._results[host] = (rtt, now)
                self._loss[host].add(rtt != PING_TIMEOUT, now)
            time.sleep(max(0.0, self.interval_s - (time.monotonic() - start)))

    def rtt(self, host, max_age_s):
        with self._lock:
            rtt, stamp = self._results.get(host, (None, 0.0))
        return rtt if time.monotonic() - stamp <= max_age_s else None

    def loss_pct(self, host):
        with self._lock:
            return self._loss[host].loss_pct(time.monotonic())


class LinkMonitor:
    """Throughput (rx + tx) of the network interface that carries the datalink."""

    def __init__(self, interface, probe_host, logger):
        self.interface = interface or self._route_interface(probe_host)
        self._mbps = None
        self._stamp = 0.0
        if self.interface:
            logger.info(f"datalink throughput measured on interface '{self.interface}'")
            threading.Thread(target=self._run, name="link-monitor", daemon=True).start()
        else:
            logger.warn(f"no route to {probe_host}; set link_interface to measure throughput")

    @staticmethod
    def _route_interface(host):
        try:
            out = subprocess.run(["ip", "route", "get", host], capture_output=True, text=True,
                                 timeout=2).stdout
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return None
        m = re.search(r"\bdev (\S+)", out)
        return m.group(1) if m else None

    def _bytes(self):
        with open("/proc/net/dev") as f:
            for line in f:
                name, _, rest = line.partition(":")
                if name.strip() == self.interface:
                    cols = rest.split()
                    return int(cols[0]) + int(cols[8])  # rx bytes + tx bytes
        return None

    def _run(self):
        prev, prev_t = self._bytes(), time.monotonic()
        while True:
            time.sleep(1.0)
            cur, now = self._bytes(), time.monotonic()
            if cur is not None and prev is not None:
                self._mbps = (cur - prev) * 8 / (now - prev_t) / 1e6
                self._stamp = now
            prev, prev_t = cur, now

    def mbps(self, max_age_s):
        return self._mbps if time.monotonic() - self._stamp <= max_age_s else None


def _navpvt_fix_name(msg):
    carrier = msg.flags & NavPVT.FLAGS_CARRIER_PHASE_MASK
    if carrier == NavPVT.CARRIER_PHASE_FIXED:
        return "RTK FIXED"
    if carrier == NavPVT.CARRIER_PHASE_FLOAT:
        return "RTK FLOAT"
    return {0: "NO FIX", 1: "DR ONLY", 2: "2D", 3: "3D", 4: "3D+DR", 5: "TIME ONLY"}.get(msg.fix_type, "?")


class RosTelemetry:
    """Fills Telemetry from ROS topics, pings and interface counters."""

    is_fake = False

    def __init__(self, node):
        self.node = node
        self.stale_s = node.param("stale_timeout")
        self.min_course_speed = node.param("min_course_speed")
        self.state = Telemetry()
        self._raw = {}  # name -> (value, monotonic time received)
        self._lock = threading.Lock()
        self._roll_pitch_lp = None

        node.create_subscription(NavSatFix, node.param("fix_topic"), self._on_fix, qos_profile_sensor_data)
        node.create_subscription(TwistWithCovarianceStamped, node.param("velocity_topic"),
                                 self._on_velocity, qos_profile_sensor_data)
        node.create_subscription(Imu, node.param("imu_topic"), self._on_imu, qos_profile_sensor_data)
        node.create_subscription(UInt8, node.param("control_mode_topic"), self._on_mode, 10)
        if NavPVT is not None:
            node.create_subscription(NavPVT, node.param("navpvt_topic"), self._on_navpvt,
                                     qos_profile_sensor_data)
        else:
            node.get_logger().warn("ublox_msgs not found; fix type will come from NavSatFix only")

        log = node.get_logger()
        self.pings = PingMonitor([h for _, h in PING_TARGETS], node.param("ping_interval"),
                                 node.param("loss_window"), log)
        self.link = LinkMonitor(node.param("link_interface"), PING_TARGETS[1][1], log)

    def _put(self, **values):
        now = time.monotonic()
        with self._lock:
            for k, v in values.items():
                self._raw[k] = (v, now)

    # ROS callbacks run on the executor thread

    def _on_fix(self, msg):
        if msg.status.status == NavSatStatus.STATUS_NO_FIX:
            self._put(fix_name="NO FIX", lat=None, lon=None)
            return
        name = {NavSatStatus.STATUS_FIX: "GPS", NavSatStatus.STATUS_SBAS_FIX: "SBAS",
                NavSatStatus.STATUS_GBAS_FIX: "RTK"}.get(msg.status.status, "GPS")
        self._put(fix_name=name, lat=msg.latitude, lon=msg.longitude)

    def _on_navpvt(self, msg):
        self._put(pvt_fix_name=_navpvt_fix_name(msg), satellites=int(msg.num_sv))

    def _on_velocity(self, msg):
        ve, vn = msg.twist.twist.linear.x, msg.twist.twist.linear.y  # ENU
        speed = math.hypot(ve, vn)
        self._put(speed=speed)
        # Single-antenna GPS only knows the direction of travel, so heading is
        # the course over ground and is only valid while moving.
        if speed >= self.min_course_speed:
            self._put(heading=math.degrees(math.atan2(ve, vn)) % 360)

    def _on_imu(self, msg):
        if msg.orientation_covariance[0] != -1.0:
            # REP 103 body frame: roll about x (fwd, + = right side down), pitch about y (left, + = nose down)
            q = msg.orientation
            roll = math.atan2(2 * (q.w * q.x + q.y * q.z), 1 - 2 * (q.x * q.x + q.y * q.y))
            pitch = -math.asin(max(-1.0, min(1.0, 2 * (q.w * q.y - q.z * q.x))))
            self._put(roll=math.degrees(roll), pitch=math.degrees(pitch))
            return
        # No orientation (e.g. RealSense): use gravity from the accelerometer.
        a = msg.linear_acceleration
        if not 7.0 < math.sqrt(a.x * a.x + a.y * a.y + a.z * a.z) < 12.6:
            return  # accelerating too hard for gravity to be meaningful
        if msg.header.frame_id.endswith("optical_frame"):
            # camera optical frame: x right, y down, z forward
            roll, pitch = math.atan2(a.x, -a.y), math.atan2(-a.z, math.hypot(a.x, a.y))
        else:
            # REP 103 body frame: x forward, y left, z up
            roll, pitch = math.atan2(-a.y, a.z), math.atan2(-a.x, math.hypot(a.y, a.z))
        roll, pitch = math.degrees(roll), math.degrees(pitch)
        if self._roll_pitch_lp is None:
            self._roll_pitch_lp = (roll, pitch)
        else:
            k = 0.1  # low-pass to remove vibration
            lr, lp = self._roll_pitch_lp
            self._roll_pitch_lp = (lr + k * (roll - lr), lp + k * (pitch - lp))
        self._put(roll=self._roll_pitch_lp[0], pitch=self._roll_pitch_lp[1])

    def _on_mode(self, msg):
        self._put(control_mode=int(msg.data))

    # Qt thread

    def update(self):
        now = time.monotonic()
        with self._lock:
            raw = {k: v for k, (v, t) in self._raw.items() if now - t <= self.stale_s}
        s = self.state
        s.lat, s.lon = raw.get("lat"), raw.get("lon")
        s.fix_type = raw.get("pvt_fix_name", raw.get("fix_name"))
        s.satellites = raw.get("satellites")
        s.speed_mps = raw.get("speed")
        s.heading_deg = raw.get("heading")
        s.roll_deg, s.pitch_deg = raw.get("roll"), raw.get("pitch")
        s.control_mode = raw.get("control_mode")
        for ping in s.pings:
            ping.rtt_ms = self.pings.rtt(ping.host, 3 * self.pings.interval_s + 1)
            ping.loss_pct = self.pings.loss_pct(ping.host) if ping.rtt_ms is not None else None
        s.link_mbps = self.link.mbps(3.0)
        return s


class CameraControl:
    """Asks the rover's camera_selector to stream one camera and tracks which one it streams."""

    TIMEOUT_S = 3.0
    ERROR_SHOW_S = 5.0

    def __init__(self, node):
        self.client = node.create_client(SelectCamera, "/select_camera")
        self.active = None    # camera the rover reports as streaming
        self.pending = None   # camera requested, no answer yet
        self._pending_since = 0.0
        self._error = None    # (message, time)
        latched = QoSProfile(depth=1, reliability=ReliabilityPolicy.RELIABLE,
                             durability=DurabilityPolicy.TRANSIENT_LOCAL)
        node.create_subscription(String, "/active_camera", self._on_active, latched)

    def _on_active(self, msg):
        self.active = msg.data

    def request(self, name):
        if not self.client.service_is_ready():
            self._fail("camera_selector not reachable")
            return
        self.pending, self._pending_since = name, time.monotonic()
        self.client.call_async(SelectCamera.Request(camera=name)).add_done_callback(self._done)

    def _done(self, future):
        self.pending = None
        try:
            response = future.result()
        except Exception as e:  # noqa: BLE001 - shown to the operator
            self._fail(str(e))
            return
        if response.success:
            self.active, self._error = response.active_camera, None
        else:
            self._fail(response.message)

    def check_timeout(self):
        if self.pending is not None and time.monotonic() - self._pending_since > self.TIMEOUT_S:
            self.pending = None
            self._fail("no response")

    def _fail(self, message):
        self._error = (message, time.monotonic())

    def recent_error(self):
        if self._error and time.monotonic() - self._error[1] < self.ERROR_SHOW_S:
            return self._error[0]
        return None


class HudNode(Node):
    PARAMS = {
        "camera": 0,
        "zoom": DEFAULT_ZOOM,
        "tiles_url": TILE_URL,
        "fullscreen": False,
        "no_video": False,
        "fake_data": False,
        "fix_topic": "/fix",
        "navpvt_topic": "/navpvt",
        "velocity_topic": "/fix_velocity",
        "imu_topic": "/uirover/D435i_realsense_camera/imu",
        "control_mode_topic": "/control_mode",
        "stale_timeout": 2.0,
        "min_course_speed": 0.3,
        "ping_interval": 1.0,
        "loss_window": 30.0,
        "link_interface": "",
        "state_file": "",
        "mapproxy_config": "",   # default: share/uirover_basestation/mapproxy/mapproxy.yaml
        "seed_concurrency": 2,
        "base_lat": float("nan"),
        "base_lon": float("nan"),
    }

    def __init__(self):
        super().__init__("rover_hud")
        for name, default in self.PARAMS.items():
            self.declare_parameter(name, default)

    def param(self, name):
        return self.get_parameter(name).value


# --------------------------------------------------------------------------
# Video
# --------------------------------------------------------------------------

def _opencv_has_gstreamer():
    if cv2 is None:
        return False
    return re.search(r"GStreamer:\s+YES", cv2.getBuildInformation()) is not None


class VideoReceiver:
    """Receives one RTP/H.264 UDP stream on a background thread."""

    def __init__(self, cam: CameraConfig, enabled=True):
        self.cam = cam
        self._lock = threading.Lock()
        self._frame = None
        self._last_frame = 0.0
        self.fps = 0.0
        if not enabled:
            self.status = "DISABLED"
        elif cv2 is None:
            self.status = "NO OPENCV"
        elif not _opencv_has_gstreamer():
            self.status = "NO GSTREAMER"
        else:
            self.status = "STARTING"
            threading.Thread(target=self._run, name=f"video-{cam.name}", daemon=True).start()

    def pipeline(self):
        return (
            f"udpsrc port={self.cam.port} "
            "! application/x-rtp,media=video,clock-rate=90000,encoding-name=H264,payload=96 "
            "! rtph264depay ! h264parse ! avdec_h264 ! videoconvert "
            "! video/x-raw,format=BGR ! appsink drop=1 max-buffers=1 sync=false"
        )

    def _run(self):
        while True:
            # open() blocks until the first packet arrives on the port
            self.status = "WAITING"
            cap = cv2.VideoCapture(self.pipeline(), cv2.CAP_GSTREAMER)
            if not cap.isOpened():
                self.status = "PIPELINE ERROR"
                time.sleep(2.0)
                continue
            frames, window_start = 0, time.monotonic()
            while True:
                ok, frame = cap.read()
                if not ok:
                    break
                h, w = frame.shape[:2]
                img = QImage(frame.data, w, h, frame.strides[0], QImage.Format_BGR888).copy()
                now = time.monotonic()
                with self._lock:
                    self._frame = img
                    self._last_frame = now
                self.status = "LIVE"
                frames += 1
                if now - window_start >= 1.0:
                    self.fps = frames / (now - window_start)
                    frames, window_start = 0, now
            cap.release()
            self.status = "STREAM ENDED"
            time.sleep(1.0)

    def latest(self):
        """Returns (QImage or None, seconds since last frame or None)."""
        with self._lock:
            if self._frame is None:
                return None, None
            return self._frame, time.monotonic() - self._last_frame

    def is_live(self):
        _, age = self.latest()
        return age is not None and age < VIDEO_STALE_S


# --------------------------------------------------------------------------
# Map tiles
# --------------------------------------------------------------------------

def lonlat_to_px(lat, lon, z):
    """Global web-mercator pixel coordinates at zoom z."""
    n = TILE_SIZE * (1 << z)
    x = (lon + 180.0) / 360.0 * n
    s = math.sin(math.radians(lat))
    y = (0.5 - math.log((1 + s) / (1 - s)) / (4 * math.pi)) * n
    return x, y


def metres_per_px(lat, z):
    return 156543.03392 * math.cos(math.radians(lat)) / (1 << z)


class TileCache:
    """Async slippy-map tile loader with a small LRU cache."""

    RETRY_S = 10.0

    def __init__(self, url_template, on_update, max_tiles=800):
        self.url_template = url_template
        self.on_update = on_update
        self.max_tiles = max_tiles
        self.nam = QNetworkAccessManager()
        self._tiles = OrderedDict()
        self._pending = set()
        self._failed = {}
        self._last_ok = 0.0
        self._last_err = 0.0

    @property
    def offline(self):
        return self._last_err > self._last_ok

    def peek(self, z, x, y):
        return self._tiles.get((z, x, y))

    def get(self, z, x, y):
        n = 1 << z
        if not 0 <= y < n:
            return None
        key = (z, x % n, y)
        pm = self._tiles.get(key)
        if pm is not None:
            self._tiles.move_to_end(key)
            return pm
        if key in self._pending or self._failed.get(key, 0.0) > time.monotonic():
            return None
        req = QNetworkRequest(QUrl(self.url_template.format(z=key[0], x=key[1], y=key[2])))
        req.setTransferTimeout(4000)
        reply = self.nam.get(req)
        reply.finished.connect(lambda r=reply, k=key: self._done(r, k))
        self._pending.add(key)
        return None

    def _done(self, reply, key):
        self._pending.discard(key)
        pm = QPixmap()
        if reply.error() == QNetworkReply.NoError and pm.loadFromData(reply.readAll()):
            self._tiles[key] = pm
            self._last_ok = time.monotonic()
            while len(self._tiles) > self.max_tiles:
                self._tiles.popitem(last=False)
        else:
            self._failed[key] = time.monotonic() + self.RETRY_S
            self._last_err = time.monotonic()
        reply.deleteLater()
        self.on_update()


# --------------------------------------------------------------------------
# Geo helpers
# --------------------------------------------------------------------------

EARTH_R_M = 6_371_000.0


def px_to_lonlat(x, y, z):
    """Inverse of lonlat_to_px: returns (lat, lon)."""
    n = TILE_SIZE * (1 << z)
    lon = x / n * 360.0 - 180.0
    lat = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / n))))
    return lat, lon


def distance_m(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_R_M * math.asin(min(1.0, math.sqrt(a)))


def bearing_deg(lat1, lon1, lat2, lon2):
    """Initial bearing from point 1 to point 2, true north, clockwise."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return math.degrees(math.atan2(y, x)) % 360


def offset_latlon(lat, lon, east_m, north_m):
    return (lat + north_m / 111_320.0,
            lon + east_m / (111_320.0 * math.cos(math.radians(lat))))


def estimate_tiles(lat, radius_m, z):
    side = 2 * radius_m / metres_per_px(lat, z) / TILE_SIZE + 1
    return side * side


def bbox_around(lat, lon, radius_m):
    """[min lon, min lat, max lon, max lat] of the square of half-width radius_m."""
    dlat = radius_m / 111_320.0
    dlon = radius_m / (111_320.0 * math.cos(math.radians(lat)))
    return [lon - dlon, lat - dlat, lon + dlon, lat + dlat]


@dataclass
class SeedJob:
    lat: float
    lon: float
    radius_m: float
    z_from: int
    z_to: int

    @property
    def key(self):
        return (round(self.lat, 4), round(self.lon, 4), round(self.radius_m), self.z_from, self.z_to)


class MapSeeder:
    """Caches imagery with no operator input (R4.1) by running mapproxy-seed.

    Each requested area becomes a seed job: a small seed config (a bbox
    coverage and a zoom range) handed to `mapproxy-seed -f <mapproxy.yaml>`.
    mapproxy-seed writes straight into the cache that the HUD's tile server
    (mapproxy.launch.py) serves from and only fetches tiles that are missing.
    It does not go through the tile server, so the map's own tile requests are
    not held up. Jobs run one at a time; progress is read from mapproxy-seed's
    output. mapproxy-seed retries upstream errors for a very long time, so a
    job that keeps hitting errors is stopped, and it and the rest of the queue
    are retried RETRY_S later.

    mapproxy-seed runs its workers as separate processes, so it is started
    in its own process group (setsid) and stopped by signalling the group.
    """

    MAX_UPSTREAM_ERRORS = 3
    RETRY_S = 60.0

    def __init__(self, mapproxy_conf, concurrency, logger):
        self.conf = mapproxy_conf
        self.concurrency = max(1, int(concurrency))
        self.logger = logger
        self.workdir = tempfile.mkdtemp(prefix="rover_hud_seed_")
        self._queue = deque()
        self._retry = []
        self._requested = set()  # keys of jobs queued, running or finished this session
        self._proc = None
        self._job = None
        self._out = ""
        self._errors = 0
        self._abort = None
        self._failed_at = 0.0
        self.progress = 0.0      # of the running job, 0..1
        self.jobs_total = 0      # since the queue was last empty
        self.jobs_done = 0
        self.error = None        # last failure, shown until a job succeeds
        self.unavailable = None
        if not shutil.which("mapproxy-seed"):
            self.unavailable = "mapproxy-seed not installed"
        elif not shutil.which("setsid"):
            self.unavailable = "setsid not found"
        elif not conf_ok(mapproxy_conf):
            self.unavailable = f"no mapproxy config at '{mapproxy_conf}'"
        if self.unavailable:
            logger.warn(f"imagery caching disabled: {self.unavailable}")

    @property
    def busy(self):
        return self._proc is not None or bool(self._queue)

    def request_area(self, lat, lon, rings=PREFETCH_RINGS):
        """rings: [(radius m, zoom levels)]. Returns the number of jobs queued."""
        if self.unavailable:
            return 0
        if not self.busy:
            self.jobs_total = self.jobs_done = 0
        added = 0
        for radius, zooms in rings:
            zooms = list(zooms)
            if not zooms:
                continue
            job = SeedJob(lat, lon, radius, zooms[0], zooms[-1])
            if job.key in self._requested:
                continue
            self._requested.add(job.key)
            self._queue.append(job)
            added += 1
        self.jobs_total += added
        self._start_next()
        return added

    def tick(self):
        """Called regularly from the Qt thread: re-queues failed jobs after RETRY_S."""
        if self._retry and not self.busy and time.monotonic() - self._failed_at > self.RETRY_S:
            jobs, self._retry = self._retry, []
            self.jobs_total, self.jobs_done = len(jobs), 0
            self._queue.extend(jobs)
            self._start_next()

    def _start_next(self):
        if self._proc is not None or not self._queue:
            return
        job = self._queue.popleft()
        path = os.path.join(self.workdir, "seed.yaml")
        with open(path, "w") as f:  # JSON is valid YAML
            json.dump({
                "seeds": {"rover_hud": {
                    "caches": [SEED_CACHE], "grids": [SEED_GRID], "coverages": ["area"],
                    "levels": {"from": job.z_from, "to": job.z_to},
                }},
                "coverages": {"area": {
                    "bbox": bbox_around(job.lat, job.lon, job.radius_m), "srs": "EPSG:4326",
                }},
            }, f)
        self._job, self._out, self._errors, self._abort, self.progress = job, "", 0, None, 0.0
        proc = QProcess()
        proc.setProcessChannelMode(QProcess.MergedChannels)
        proc.readyReadStandardOutput.connect(self._on_output)
        proc.finished.connect(self._on_finished)
        proc.errorOccurred.connect(self._on_error)
        self._proc = proc
        self.logger.info(f"seeding z{job.z_from}-{job.z_to} within {job.radius_m:.0f} m of "
                         f"{job.lat:.5f}, {job.lon:.5f}")
        proc.start("setsid", ["mapproxy-seed", "-f", self.conf, "-s", path,
                              "-c", str(self.concurrency)])

    def _on_output(self):
        if self._proc is None:
            return
        text = bytes(self._proc.readAllStandardOutput()).decode(errors="replace")
        self._out = (self._out + text)[-4000:]
        pct = re.findall(r"(\d+(?:\.\d+)?)%", text)
        if pct:
            self.progress = min(1.0, float(pct[-1]) / 100.0)
        self._errors += text.count("An error occured")
        if self._errors >= self.MAX_UPSTREAM_ERRORS and self._abort is None:
            self._abort = "UPSTREAM UNREACHABLE"
            self.logger.warn("mapproxy-seed keeps failing to fetch tiles; retrying later:\n"
                             + self._tail())
            self._kill()

    def _on_error(self, err):
        if err == QProcess.FailedToStart:  # finished() is not emitted in this case
            self._abort = "SEED FAILED TO START"
            self._job_failed()

    def _on_finished(self, code, status):
        if self._proc is None:
            return
        if self._abort is None and status == QProcess.NormalExit and code == 0:
            self.jobs_done += 1
            self.error = None
            self._proc = None
            self._start_next()
            return
        if self._abort is None:
            self._abort = f"SEED FAILED (exit {code})"
            self.logger.warn(f"mapproxy-seed failed (exit {code}):\n{self._tail()}")
        self._job_failed()

    def _job_failed(self):
        # The rest of the queue would most likely fail the same way: retry it all later.
        self.error = self._abort
        self._retry.append(self._job)
        self._retry.extend(self._queue)
        self._queue.clear()
        self._failed_at = time.monotonic()
        self._proc = None

    def _tail(self):
        lines = [ln.strip() for ln in re.split(r"[\r\n]+", self._out) if ln.strip()]
        return "\n".join(lines[-5:])

    def _kill(self):
        proc = self._proc
        if proc is None or proc.state() == QProcess.NotRunning:
            return
        try:
            os.killpg(int(proc.processId()), signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass

    def stop(self):
        """Stops a running seed (and its worker processes) for shutdown."""
        proc = self._proc
        self._queue.clear()
        if proc is None or proc.state() == QProcess.NotRunning:
            return
        pgid = int(proc.processId())
        self._proc = None
        try:
            os.killpg(pgid, signal.SIGTERM)
            if proc.waitForFinished(2000):
                return
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            proc.kill()  # just started: setsid has not made the process group yet
        proc.waitForFinished(1000)


def conf_ok(path):
    return bool(path) and os.path.isfile(path)


class HudState:
    """Base station, waypoints and minimap size, kept in a JSON file between runs."""

    def __init__(self, path, logger):
        self.path = os.path.expanduser(path)
        self.logger = logger
        self.base = None        # (lat, lon)
        self.waypoints = []     # [(lat, lon)], in route order
        self.map_size = (float(MAP_DEFAULT_SIZE), float(MAP_DEFAULT_SIZE))
        try:
            with open(self.path) as f:
                d = json.load(f)
            if d.get("base"):
                self.base = tuple(float(v) for v in d["base"][:2])
            self.waypoints = [tuple(float(v) for v in wp[:2]) for wp in d.get("waypoints", [])]
            if d.get("map_size"):
                self.map_size = tuple(float(v) for v in d["map_size"][:2])
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, KeyError) as e:
            logger.warn(f"could not read {self.path}: {e}")

    def save(self):
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                json.dump({"base": self.base, "waypoints": self.waypoints,
                           "map_size": self.map_size}, f, indent=1)
            os.replace(tmp, self.path)
        except OSError as e:
            self.logger.warn(f"could not save {self.path}: {e}")


class Trail:
    """Travel history (R4.5): rover positions at least TRAIL_MIN_STEP_M apart."""

    def __init__(self):
        self.points = deque(maxlen=TRAIL_MAX_POINTS)
        self._z = None
        self._poly = QPolygonF()  # global pixel coordinates at zoom _z

    def add(self, lat, lon):
        if self.points and distance_m(*self.points[-1], lat, lon) < TRAIL_MIN_STEP_M:
            return
        if len(self.points) == self.points.maxlen:
            self.points.popleft()
            if self._z is not None and self._poly.size():
                self._poly.remove(0)
        self.points.append((lat, lon))
        if self._z is not None:
            self._poly.append(QPointF(*lonlat_to_px(lat, lon, self._z)))

    def clear(self):
        self.points.clear()
        self._poly = QPolygonF()

    def polygon(self, z):
        if z != self._z:
            self._z = z
            self._poly = QPolygonF([QPointF(*lonlat_to_px(a, b, z)) for a, b in self.points])
        return self._poly


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def compass_name(deg):
    names = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
             "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]
    return names[int((deg % 360) / 22.5 + 0.5) % 16]


NA = "N/A"


def fmt_latlon(lat, lon):
    return f"{abs(lat):.6f} {'N' if lat >= 0 else 'S'}  {abs(lon):.6f} {'E' if lon >= 0 else 'W'}"


def fmt_dist(m):
    return f"{m:.0f} m" if m < 1000 else f"{m / 1000:.2f} km"


def ping_color(rtt):
    if rtt is None:
        return GREY
    if rtt >= 150:
        return RED
    return WHITE if rtt < 50 else AMBER


def loss_color(pct):
    if pct is None:
        return GREY
    return WHITE if pct < LOSS_WARN_PCT else AMBER if pct < LOSS_DANGER_PCT else RED


def worst_color(*colors):
    for c in (RED, AMBER, WHITE):
        if c in colors:
            return c
    return GREY


def link_health(t):
    """Overall basestation <-> rover link (R3), from the rover computer's ping and loss."""
    ping = next((p for p in t.pings if p.label == LINK_HEALTH_TARGET), None)
    if ping is None or ping.rtt_ms is None:
        return NA, GREY
    if ping.rtt_ms == PING_TIMEOUT:
        return "LOST", RED
    loss = ping.loss_pct or 0.0
    if loss >= LOSS_DANGER_PCT or ping.rtt_ms >= 150:
        return "POOR", RED
    if loss >= LOSS_WARN_PCT or ping.rtt_ms >= 50:
        return "FAIR", AMBER
    return "GOOD", GREEN


def tilt_color(deg):
    a = abs(deg)
    return WHITE if a < TILT_WARN_DEG else AMBER if a < TILT_DANGER_DEG else RED


def _pt_dist(a, b):
    return math.hypot(a.x() - b.x(), a.y() - b.y())


def _exit_point(c, pt, rect):
    """Where the segment from c (inside rect) towards pt leaves rect."""
    dx, dy = pt.x() - c.x(), pt.y() - c.y()
    s = 1.0
    if dx > 0:
        s = min(s, (rect.right() - c.x()) / dx)
    elif dx < 0:
        s = min(s, (rect.left() - c.x()) / dx)
    if dy > 0:
        s = min(s, (rect.bottom() - c.y()) / dy)
    elif dy < 0:
        s = min(s, (rect.top() - c.y()) / dy)
    return QPointF(c.x() + dx * s, c.y() + dy * s)


HELP_LINES = [
    ("CAMERA / VIEW", CYAN),
    ("1 / 2 / C         switch camera", WHITE),
    ("H                 hide / show overlay", WHITE),
    ("F, F11, dbl-click fullscreen (Esc leaves)", WHITE),
    ("Q                 quit", WHITE),
    ("MAP  (cursor over the map)", CYAN),
    ("wheel, + / -      zoom", WHITE),
    ("drag              pan     R / Space  follow rover", WHITE),
    ("click             add waypoint at that spot", WHITE),
    ("drag a waypoint   move it", WHITE),
    ("right-click       delete waypoint / base", WHITE),
    ("shift+click       set base station there", WHITE),
    ("drag top-left     resize map    [ / ]  too", WHITE),
    ("NAVIGATION", CYAN),
    ("W                 waypoint at rover position", WHITE),
    ("B                 base station at rover position", WHITE),
    ("Backspace         delete last waypoint", WHITE),
    ("X                 clear travel history", WHITE),
    ("P                 cache imagery around map view", WHITE),
    ("F1 / ?            close this help", GREY),
]


# --------------------------------------------------------------------------
# Main widget
# --------------------------------------------------------------------------

class RoverHud(QWidget):

    MARGIN = 16
    FONT_PX = 20
    LINE_H = 27
    GRIP = 18             # minimap resize grip (top-left corner), design px
    HIT_R = 12            # grab radius of a map marker, design px
    NAV_MAX_WAYPOINTS = 6
    TOAST_S = 3.0

    def __init__(self, args, telemetry, camera_control, state, seeder):
        super().__init__()
        self.setWindowTitle("UI Rover HUD")
        self.resize(1280, 720)
        self.setMinimumSize(640, 360)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setMouseTracking(True)

        self.telemetry = telemetry
        self.camera_control = camera_control
        self.state = state
        self.receivers = [VideoReceiver(c, enabled=not args.no_video) for c in CAMERAS]
        self.cam_index = max(0, min(args.camera, len(CAMERAS) - 1))
        self.zoom = max(MIN_ZOOM, min(args.zoom, MAX_ZOOM))
        self.tiles = TileCache(args.tiles, self.update)
        self.seeder = seeder
        self.trail = Trail()
        self.follow = True        # minimap centred on the rover
        self.map_center = None    # (lat, lon) once the operator pans
        self.show_overlay = True
        self.show_help = False
        self._drag = None
        self._toast = None
        self._last_prefetch = None
        self._prefetched_base = None
        self._fonts = {}
        self.set_map_size(*self.state.map_size)
        for wp in self.state.waypoints:
            self.seeder.request_area(*wp, WAYPOINT_RINGS)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.timer.start(33)

    @property
    def cam(self):
        return CAMERAS[self.cam_index]

    def _tick(self):
        self.telemetry.update()
        # The rover's selection wins whenever it is known and no request is in flight.
        cc = self.camera_control
        cc.check_timeout()
        if cc.active is not None and cc.pending is None:
            for i, cam in enumerate(CAMERAS):
                if cam.name == cc.active:
                    self.cam_index = i
        rover = self._rover_pos()
        if rover:
            self.trail.add(*rover)
        self._auto_prefetch(rover)
        self.seeder.tick()
        self.update()

    def _auto_prefetch(self, rover):
        """Cache imagery around the rover as it drives, and around the base station."""
        if rover and (self._last_prefetch is None
                      or distance_m(*self._last_prefetch, *rover) > PREFETCH_MOVE_M):
            self._last_prefetch = rover
            self.seeder.request_area(*rover)
        base = self.state.base
        if base is not None and base != self._prefetched_base:
            self._prefetched_base = base
            self.seeder.request_area(*base)

    # ------------------------------------------------------------- actions

    def select_camera(self, idx):
        self.cam_index = idx % len(CAMERAS)
        self.camera_control.request(self.cam.name)

    def set_zoom(self, z):
        self.zoom = max(MIN_ZOOM, min(z, MAX_ZOOM))

    def set_map_size(self, w, h):
        self.state.map_size = (max(MAP_MIN_SIZE, min(w, DESIGN_W - 2 * self.MARGIN)),
                               max(MAP_MIN_SIZE, min(h, DESIGN_H - 2 * self.MARGIN)))

    def notify(self, text, color=WHITE):
        self._toast = (text, color, time.monotonic())

    def add_waypoint(self, lat, lon):
        self.state.waypoints.append((lat, lon))
        self.state.save()
        self.seeder.request_area(lat, lon, WAYPOINT_RINGS)
        self.notify(f"WAYPOINT {len(self.state.waypoints)} ADDED", WAYPOINT_C)

    def delete_waypoint(self, idx):
        del self.state.waypoints[idx]
        self.state.save()
        self.notify(f"WAYPOINT {idx + 1} DELETED", WAYPOINT_C)

    def set_base(self, pos):
        self.state.base = pos
        self.state.save()
        self.notify("BASE STATION SET" if pos else "BASE STATION CLEARED", BASE_C)

    def recenter(self):
        self.follow, self.map_center = True, None

    def prefetch_view(self):
        """Cache the area shown on the map at this zoom and a few levels closer."""
        lat, lon = self._map_center()
        rect = self._map_rect()
        radius = math.hypot(rect.width(), rect.height()) / 2 * metres_per_px(lat, self.zoom)
        zooms, total = [], 0.0
        for z in range(min(self.zoom, PREFETCH_MAX_ZOOM), PREFETCH_MAX_ZOOM + 1):
            total += estimate_tiles(lat, radius, z)
            if zooms and total > PREFETCH_MAX_TILES:
                break
            zooms.append(z)
        if self.seeder.unavailable:
            self.notify(f"CACHING UNAVAILABLE: {self.seeder.unavailable}", AMBER)
        elif self.seeder.request_area(lat, lon, [(radius, zooms)]):
            self.notify(f"CACHING VIEW z{zooms[0]}-{zooms[-1]}", CYAN)
        else:
            self.notify("VIEW ALREADY REQUESTED", CYAN)

    # ------------------------------------------------------- map geometry

    def _view(self):
        """Scale and offset of the 1920x1080 design canvas in the window."""
        u = min(self.width() / DESIGN_W, self.height() / DESIGN_H)
        return u, (self.width() - DESIGN_W * u) / 2, (self.height() - DESIGN_H * u) / 2

    def _to_design(self, pos):
        u, ox, oy = self._view()
        return QPointF((pos.x() - ox) / u, (pos.y() - oy) / u)

    def _map_rect(self):
        w, h = self.state.map_size
        return QRectF(DESIGN_W - self.MARGIN - w, DESIGN_H - self.MARGIN - h, w, h)

    def _rover_pos(self):
        t = self.telemetry.state
        return (t.lat, t.lon) if t.lat is not None and t.lon is not None else None

    def _map_center(self):
        rover = self._rover_pos()
        if self.follow and rover:
            return rover
        return self.map_center or self.state.base or (HOME_LAT, HOME_LON)

    def _geo_to_map(self, lat, lon):
        c = self._map_rect().center()
        cx, cy = lonlat_to_px(*self._map_center(), self.zoom)
        gx, gy = lonlat_to_px(lat, lon, self.zoom)
        return QPointF(c.x() + gx - cx, c.y() + gy - cy)

    def _map_to_geo(self, pt):
        c = self._map_rect().center()
        cx, cy = lonlat_to_px(*self._map_center(), self.zoom)
        return px_to_lonlat(cx + pt.x() - c.x(), cy + pt.y() - c.y(), self.zoom)

    def _on_grip(self, pt):
        r = self._map_rect()
        return QRectF(r.left() - 6, r.top() - 6, self.GRIP + 6, self.GRIP + 6).contains(pt)

    def _marker_at(self, pt):
        """('waypoint', index), ('base', None) or None: the map marker under pt."""
        best = None
        for i, wp in enumerate(self.state.waypoints):
            d = _pt_dist(self._geo_to_map(*wp), pt)
            if d <= self.HIT_R and (best is None or d < best[0]):
                best = (d, ("waypoint", i))
        if self.state.base:
            d = _pt_dist(self._geo_to_map(*self.state.base), pt)
            if d <= self.HIT_R and (best is None or d < best[0]):
                best = (d, ("base", None))
        return best[1] if best else None

    # ---------------------------------------------------------------- input

    def keyPressEvent(self, e):
        k, txt = e.key(), e.text()
        rover = self._rover_pos()
        if k == Qt.Key_Q:
            self.close()
        elif k == Qt.Key_Escape and self.isFullScreen():
            self.showNormal()
        elif txt.isdigit() and 1 <= int(txt) <= len(CAMERAS):
            self.select_camera(int(txt) - 1)
        elif k == Qt.Key_C:
            self.select_camera(self.cam_index + 1)
        elif txt in ("+", "="):
            self.set_zoom(self.zoom + 1)
        elif txt in ("-", "_"):
            self.set_zoom(self.zoom - 1)
        elif k == Qt.Key_H:
            self.show_overlay = not self.show_overlay
        elif k in (Qt.Key_F, Qt.Key_F11):
            self.showNormal() if self.isFullScreen() else self.showFullScreen()
        elif k == Qt.Key_F1 or txt == "?":
            self.show_help = not self.show_help
        elif k == Qt.Key_W:
            self.add_waypoint(*rover) if rover else self.notify("NO GPS POSITION", AMBER)
        elif k == Qt.Key_B:
            self.set_base(rover) if rover else self.notify("NO GPS POSITION", AMBER)
        elif k == Qt.Key_Backspace:
            if self.state.waypoints:
                self.delete_waypoint(len(self.state.waypoints) - 1)
        elif k == Qt.Key_X:
            self.trail.clear()
            self.notify("TRAVEL HISTORY CLEARED")
        elif k in (Qt.Key_R, Qt.Key_Space):
            self.recenter()
        elif k == Qt.Key_P:
            self.prefetch_view()
        elif txt in ("[", "]"):
            step = 40 if txt == "]" else -40
            self.set_map_size(self.state.map_size[0] + step, self.state.map_size[1] + step)
            self.state.save()
        else:
            super().keyPressEvent(e)

    def wheelEvent(self, e):
        # Zoom only with the cursor over the map.
        if self.show_overlay and self._map_rect().contains(self._to_design(e.position())):
            self.set_zoom(self.zoom + (1 if e.angleDelta().y() > 0 else -1))
            e.accept()
        else:
            e.ignore()

    def mousePressEvent(self, e):
        pt = self._to_design(e.pos())
        rect = self._map_rect()
        if not self.show_overlay or not (rect.contains(pt) or self._on_grip(pt)):
            super().mousePressEvent(e)
            return
        if self._on_grip(pt) and e.button() == Qt.LeftButton:
            self._drag = {"mode": "resize", "start": pt, "size": self.state.map_size}
            return
        marker = self._marker_at(pt)
        if e.button() == Qt.RightButton:
            if marker and marker[0] == "waypoint":
                self.delete_waypoint(marker[1])
            elif marker:
                self.set_base(None)
        elif e.button() == Qt.LeftButton:
            if marker and marker[0] == "waypoint" and not e.modifiers() & Qt.ShiftModifier:
                self._drag = {"mode": "waypoint", "index": marker[1]}
                self.setCursor(Qt.ClosedHandCursor)
            else:
                self._drag = {"mode": "click", "start": pt, "last": pt,
                              "shift": bool(e.modifiers() & Qt.ShiftModifier)}

    def mouseMoveEvent(self, e):
        pt = self._to_design(e.pos())
        d = self._drag
        if d is None:
            self._update_cursor(pt)
            return
        if d["mode"] == "resize":
            w0, h0 = d["size"]
            self.set_map_size(w0 + d["start"].x() - pt.x(), h0 + d["start"].y() - pt.y())
        elif d["mode"] == "waypoint":
            self.state.waypoints[d["index"]] = self._map_to_geo(pt)
        else:
            if d["mode"] == "click" and _pt_dist(pt, d["start"]) > 5:
                d["mode"] = "pan"
                self.setCursor(Qt.ClosedHandCursor)
            if d["mode"] == "pan":
                cx, cy = lonlat_to_px(*self._map_center(), self.zoom)
                self.map_center = px_to_lonlat(cx - (pt.x() - d["last"].x()),
                                               cy - (pt.y() - d["last"].y()), self.zoom)
                self.follow = False
                d["last"] = pt

    def mouseReleaseEvent(self, e):
        d, self._drag = self._drag, None
        if d is None:
            super().mouseReleaseEvent(e)
            return
        if d["mode"] == "click":
            lat, lon = self._map_to_geo(d["start"])
            if d["shift"]:
                self.set_base((lat, lon))
            else:
                self.add_waypoint(lat, lon)
        elif d["mode"] == "waypoint":
            self.state.save()
            self.seeder.request_area(*self.state.waypoints[d["index"]], WAYPOINT_RINGS)
        elif d["mode"] == "resize":
            self.state.save()
        self._update_cursor(self._to_design(e.pos()))

    def mouseDoubleClickEvent(self, e):
        # On the map the first click already placed a waypoint; ignore the second.
        if self.show_overlay and self._map_rect().contains(self._to_design(e.pos())):
            return
        self.showNormal() if self.isFullScreen() else self.showFullScreen()

    def _update_cursor(self, pt):
        if not self.show_overlay:
            self.setCursor(Qt.ArrowCursor)
        elif self._on_grip(pt):
            self.setCursor(Qt.SizeFDiagCursor)
        elif self._map_rect().contains(pt):
            self.setCursor(Qt.OpenHandCursor if self._marker_at(pt) else Qt.CrossCursor)
        else:
            self.setCursor(Qt.ArrowCursor)

    # -------------------------------------------------------- draw helpers

    def _font(self, size):
        f = self._fonts.get(size)
        if f is None:
            f = QFont("DejaVu Sans Mono")
            f.setStyleHint(QFont.TypeWriter)
            f.setBold(True)
            f.setPixelSize(int(size))
            self._fonts[size] = f
        return f

    def _text(self, p, x, y, s, color=WHITE, align="c", size=None):
        """Text vertically centred on y; align is 'l', 'c' or 'r' about x."""
        size = size or self.FONT_PX
        p.setFont(self._font(size))
        h = size * 2
        if align == "l":
            r, flags = QRectF(x, y - h / 2, 2000, h), Qt.AlignLeft
        elif align == "r":
            r, flags = QRectF(x - 2000, y - h / 2, 2000, h), Qt.AlignRight
        else:
            r, flags = QRectF(x - 1000, y - h / 2, 2000, h), Qt.AlignHCenter
        flags = int(flags | Qt.AlignVCenter)
        p.setPen(SHADOW)
        p.drawText(r.translated(1.5, 1.5), flags, s)
        p.setPen(color)
        p.drawText(r, flags, s)

    _PAD = 8

    def _block_size(self, p, lines):
        p.setFont(self._font(self.FONT_PX))
        fm = p.fontMetrics()
        return (max(fm.horizontalAdvance(s) for s, _ in lines) + 2 * self._PAD,
                len(lines) * self.LINE_H + 2 * self._PAD - 6)

    def _text_block(self, p, x, y, lines, anchor="tl"):
        """Lines of (text, colour) on a light backing. anchor: tl, tr, bl or br corner at (x, y)."""
        w, h = self._block_size(p, lines)
        left = x - w if anchor[1] == "r" else x
        top = y - h if anchor[0] == "b" else y
        p.fillRect(QRectF(left, top, w, h), BACKING)
        pad = self._PAD
        for i, (s, color) in enumerate(lines):
            self._text(p, left + pad, top + pad + self.LINE_H * i + self.LINE_H / 2 - 3, s, color, "l")

    def _stroke(self, p, path, color=WHITE, width=2.0, style=Qt.SolidLine):
        p.strokePath(path, QPen(SHADOW, width + 2))
        p.strokePath(path, QPen(color, width, style))

    @staticmethod
    def _poly(*pts):
        return QPolygonF([QPointF(x, y) for x, y in pts])

    # ----------------------------------------------------------- painting

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHints(QPainter.Antialiasing | QPainter.TextAntialiasing
                         | QPainter.SmoothPixmapTransform)
        p.fillRect(self.rect(), Qt.black)

        # Laid out on a 1920x1080 canvas, letterboxed into the window.
        u, ox, oy = self._view()
        p.translate(ox, oy)
        p.scale(u, u)
        p.setClipRect(QRectF(0, 0, DESIGN_W, DESIGN_H))

        t = self.telemetry.state
        self._draw_video(p)
        if self.show_overlay:
            self._draw_heading_tape(p, t)
            self._draw_attitude(p, t)
            self._draw_position(p, t)
            self._draw_status(p, t)
            self._draw_link(p, t)
            self._draw_minimap(p, t)
            self._draw_nav(p, t)
            self._draw_toast(p)
            if self.show_help:
                self._draw_help(p)
        p.end()

    def _draw_video(self, p):
        rx = self.receivers[self.cam_index]
        img, age = rx.latest()
        if img is not None:
            s = min(DESIGN_W / img.width(), DESIGN_H / img.height())
            w, h = img.width() * s, img.height() * s
            p.drawImage(QRectF((DESIGN_W - w) / 2, (DESIGN_H - h) / 2, w, h), img)
        if age is None or age > VIDEO_STALE_S:
            if img is not None:
                p.fillRect(QRectF(0, 0, DESIGN_W, DESIGN_H), QColor(0, 0, 0, 150))
            what = "NO SIGNAL" if age is None else f"SIGNAL LOST {age:.0f}s"
            self._text(p, CX, CY + 140,
                       f"{what} - {self.cam.name} udp:{self.cam.port} ({rx.status})", AMBER)

    def _draw_heading_tape(self, p, t):
        """Compass ticks across the top with the heading below, base and waypoint bearings above."""
        tick_y, half_w, ppd = 52.0, 300.0, 4.0
        hdg = t.heading_deg
        if hdg is None:
            self._text(p, CX, tick_y + 46, f"HDG {NA}", GREY)
            return
        ticks = QPainterPath()
        for d in range(int(math.floor((hdg - 75) / 10) * 10), int(hdg + 85), 10):
            x = CX + (d - hdg) * ppd
            if abs(x - CX) > half_w:
                continue
            dn = d % 360
            major = dn % 30 == 0
            ticks.moveTo(x, tick_y)
            ticks.lineTo(x, tick_y + (12 if major else 6))
            if major:
                label = {0: "N", 90: "E", 180: "S", 270: "W"}.get(dn, f"{dn:03d}")
                self._text(p, x, tick_y - 14, label, WHITE, size=16)
        ticks.addPolygon(self._poly((CX, tick_y + 16), (CX - 6, tick_y + 26), (CX + 6, tick_y + 26)))
        ticks.closeSubpath()
        self._stroke(p, ticks, WHITE, 1.5)
        self._text(p, CX, tick_y + 46, f"{hdg:03.0f}°")

        # R5.1.1: bearing from the rover to the base station and each waypoint
        rover = self._rover_pos()
        if not rover:
            return
        marks = []
        if self.state.base:
            marks.append((bearing_deg(*rover, *self.state.base), "B", BASE_C))
        for i, wp in enumerate(self.state.waypoints):
            marks.append((bearing_deg(*rover, *wp), str(i + 1), WAYPOINT_C))
        left, right = [], []
        for brg, label, color in marks:
            rel = (brg - hdg + 180) % 360 - 180
            if abs(rel) * ppd <= half_w:
                x = CX + rel * ppd
                bar = QPainterPath()
                bar.moveTo(x, tick_y - 4)
                bar.lineTo(x, tick_y + 14)
                self._stroke(p, bar, color, 3.0)
                self._text(p, x, tick_y - 34, label, color, size=16)
            else:
                (left if rel < 0 else right).append((rel, label, color))
        # off the tape: listed at the end it is closest to, nearest first
        x = CX - half_w - 14
        for _, label, color in sorted(left, key=lambda m: -m[0]):
            s = f"◀{label}"
            self._text(p, x, tick_y + 6, s, color, "r", 16)
            x -= (len(s) + 1) * 10
        x = CX + half_w + 14
        for _, label, color in sorted(right, key=lambda m: m[0]):
            s = f"{label}▶"
            self._text(p, x, tick_y + 6, s, color, "l", 16)
            x += (len(s) + 1) * 10

    def _draw_attitude(self, p, t):
        """Fixed rover reference, horizon line moving with roll/pitch, speed and angles beside it."""
        ref = QPainterPath()
        ref.moveTo(CX - 55, CY)
        ref.lineTo(CX - 18, CY)
        ref.moveTo(CX + 18, CY)
        ref.lineTo(CX + 55, CY)
        ref.addEllipse(QPointF(CX, CY), 2, 2)
        self._stroke(p, ref, WHITE, 2.0)

        if t.roll_deg is not None and t.pitch_deg is not None:
            p.save()
            p.translate(CX, CY)
            p.rotate(-t.roll_deg)
            p.translate(0, max(-25.0, min(25.0, t.pitch_deg)) * 6.0)
            horizon = QPainterPath()
            horizon.moveTo(-190, 0)
            horizon.lineTo(-75, 0)
            horizon.moveTo(75, 0)
            horizon.lineTo(190, 0)
            worst = t.roll_deg if abs(t.roll_deg) > abs(t.pitch_deg) else t.pitch_deg
            self._stroke(p, horizon, tilt_color(worst) if abs(worst) >= TILT_WARN_DEG else GREY, 1.5)
            p.restore()

        if t.speed_mps is None:
            self._text(p, CX - 220, CY, f"SPD {NA}", GREY, "r")
        else:
            self._text(p, CX - 220, CY, f"{t.speed_mps:5.2f} m/s", WHITE, "r")
        if t.roll_deg is None:
            self._text(p, CX + 220, CY - 14, f"ROLL  {NA}", GREY, "l")
        else:
            side = "R" if t.roll_deg >= 0 else "L"
            self._text(p, CX + 220, CY - 14, f"ROLL  {side}{abs(t.roll_deg):4.1f}°",
                       tilt_color(t.roll_deg), "l")
        if t.pitch_deg is None:
            self._text(p, CX + 220, CY + 14, f"PITCH {NA}", GREY, "l")
        else:
            self._text(p, CX + 220, CY + 14, f"PITCH {t.pitch_deg:+5.1f}°", tilt_color(t.pitch_deg), "l")

    def _draw_position(self, p, t):
        if t.lat is None or t.lon is None:
            pos = (f"LAT/LON {NA}", GREY)
        else:
            pos = (fmt_latlon(t.lat, t.lon), WHITE)
        if t.fix_type is None:
            fix = (f"FIX {NA}", GREY)
        else:
            fix_c = WHITE if t.fix_type.startswith("RTK") or t.fix_type == "3D" else AMBER
            if t.fix_type == "NO FIX":
                fix_c = RED
            sats = "" if t.satellites is None else f"  {t.satellites} sat"
            fix = (f"{t.fix_type}{sats}", fix_c)
        if t.heading_deg is None:
            hdg = (f"HDG {NA}", GREY)
        else:
            hdg = (f"HDG {t.heading_deg:05.1f}° {compass_name(t.heading_deg)}", WHITE)
        self._text_block(p, self.MARGIN, self.MARGIN, [pos, fix, hdg], "tl")

    def _draw_status(self, p, t):
        rx = self.receivers[self.cam_index]
        if rx.is_live():
            video, video_c = f"{rx.fps:4.1f} fps", WHITE
        else:
            video, video_c = rx.status, RED
        if t.control_mode is None:
            mode = (f"MODE {NA}", GREY)
        else:
            mode = (f"MODE {CONTROL_MODES.get(t.control_mode, t.control_mode)}",
                    WHITE if t.control_mode == 0 else AMBER)
        cc = self.camera_control
        if cc.pending is not None:
            video, video_c = f"SWITCHING TO {cc.pending}", AMBER
        lines = [mode,
                 (f"CAM {self.cam_index + 1}/{len(CAMERAS)} {self.cam.name}  {video}", video_c)]
        error = cc.recent_error()
        if error:
            lines.append((f"CAM SWITCH FAILED: {error}", RED))
        if self.telemetry.is_fake:
            lines.append(("FAKE DATA", AMBER))
        self._text_block(p, DESIGN_W - self.MARGIN, self.MARGIN, lines, "tr")

    def _draw_link(self, p, t):
        health, health_c = link_health(t)
        lines = [(f"{'LINK HEALTH':<11} {health}", health_c)]
        for ping in t.pings:
            if ping.rtt_ms is None:
                rtt = NA
            elif ping.rtt_ms == PING_TIMEOUT:
                rtt = "TIMEOUT"
            else:
                rtt = f"{ping.rtt_ms:5.1f} ms"
            loss = NA if ping.loss_pct is None else f"{ping.loss_pct:.0f}%"
            color = worst_color(ping_color(ping.rtt_ms), loss_color(ping.loss_pct))
            lines.append((f"{ping.label:<11} {ping.host:<13} {rtt:>8}  LOSS {loss:>4}", color))
        if t.link_mbps is None:
            lines.append((f"{'LINK USE':<11} {NA}", GREY))
        else:
            lines.append((f"{'LINK USE':<11} {t.link_mbps:.2f} Mbps", WHITE))
        self._text_block(p, self.MARGIN, DESIGN_H - self.MARGIN, lines, "bl")

    def _draw_nav(self, p, t):
        """Base station position/distance and the waypoint list, next to the map (R4.2, R4.3)."""
        rover = self._rover_pos()
        lines = []
        base = self.state.base
        if base is None:
            lines.append(("BASE  not set: shift+click map or B", GREY))
        else:
            lines.append((f"BASE  {fmt_latlon(*base)}", BASE_C))
            if rover:
                b = bearing_deg(*rover, *base)
                lines.append((f"      {fmt_dist(distance_m(*rover, *base)):>8}  {b:03.0f}° "
                              f"{compass_name(b):<3}", BASE_C))
        wps = self.state.waypoints
        if not wps:
            lines.append(("WP    none: click map or W", GREY))
        for i, wp in enumerate(wps[:self.NAV_MAX_WAYPOINTS]):
            if rover:
                b = bearing_deg(*rover, *wp)
                lines.append((f"WP{i + 1:<4}{fmt_dist(distance_m(*rover, *wp)):>8}  {b:03.0f}° "
                              f"{compass_name(b):<3}", WAYPOINT_C))
            else:
                lines.append((f"WP{i + 1:<4}{fmt_latlon(*wp)}", WAYPOINT_C))
        if len(wps) > self.NAV_MAX_WAYPOINTS:
            lines.append((f"      +{len(wps) - self.NAV_MAX_WAYPOINTS} more", GREY))
        lines.append(("F1: map & waypoint help", GREY))

        rect = self._map_rect()
        _, h = self._block_size(p, lines)
        if rect.top() - 8 - h >= 130:  # room above the map, below the status block
            self._text_block(p, rect.right(), rect.top() - 8, lines, "br")
        else:
            self._text_block(p, rect.left() - 8, rect.bottom(), lines, "br")

    def _draw_toast(self, p):
        if not self._toast:
            return
        text, color, since = self._toast
        if time.monotonic() - since > self.TOAST_S:
            self._toast = None
            return
        w, _ = self._block_size(p, [(text, color)])
        self._text_block(p, CX - w / 2, DESIGN_H - 40, [(text, color)], "bl")

    def _draw_help(self, p):
        w, h = self._block_size(p, HELP_LINES)
        self._text_block(p, CX - w / 2, CY - h / 2, HELP_LINES, "tl")

    # ------------------------------------------------------------ minimap

    def _draw_tile(self, p, z, tx, ty, target):
        n = 1 << z
        if not 0 <= ty < n:
            return
        target = target.adjusted(0, 0, 0.6, 0.6)  # hide seams between tiles
        pm = self.tiles.get(z, tx, ty)
        if pm is not None:
            p.drawPixmap(target, pm, QRectF(pm.rect()))
            return
        # not loaded yet: stretch a cached lower-zoom tile into place
        wtx = tx % n
        for dz in range(1, 6):
            if z - dz < 0:
                break
            ptx, pty = wtx >> dz, ty >> dz
            ppm = self.tiles.peek(z - dz, ptx, pty)
            if ppm is not None:
                sw, sh = ppm.width() / (1 << dz), ppm.height() / (1 << dz)
                src = QRectF((wtx - (ptx << dz)) * sw, (ty - (pty << dz)) * sh, sw, sh)
                p.drawPixmap(target, ppm, src)
                return

    def _draw_minimap(self, p, t):
        rect = self._map_rect()
        c = rect.center()
        z = self.zoom

        p.save()
        p.setClipRect(rect, Qt.IntersectClip)
        p.fillRect(rect, QColor(0, 0, 0, 200))
        lat, lon = self._map_center()
        gx, gy = lonlat_to_px(lat, lon, z)
        hw, hh = rect.width() / 2, rect.height() / 2
        for tx in range(math.floor((gx - hw) / TILE_SIZE), math.floor((gx + hw) / TILE_SIZE) + 1):
            for ty in range(math.floor((gy - hh) / TILE_SIZE), math.floor((gy + hh) / TILE_SIZE) + 1):
                target = QRectF(c.x() + tx * TILE_SIZE - gx, c.y() + ty * TILE_SIZE - gy,
                                TILE_SIZE, TILE_SIZE)
                self._draw_tile(p, z, tx, ty, target)

        # R4.5 travel history
        trail = self.trail.polygon(z)
        if trail.size() > 1:
            p.setPen(QPen(TRAIL_C, 2.0))
            p.drawPolyline(trail.translated(c.x() - gx, c.y() - gy))

        rover = self._rover_pos()
        rp = self._geo_to_map(*rover) if rover else None
        inner = rect.adjusted(12, 12, -12, -12)

        # R4.4 line of sight to the base station, coloured by link health
        base = self.state.base
        if base:
            bp = self._geo_to_map(*base)
            if rp is not None:
                _, hc = link_health(t)
                los = QPainterPath()
                los.moveTo(rp)
                los.lineTo(bp)
                self._stroke(p, los, hc, 2.0, Qt.DashLine)
                mid = QPointF((rp.x() + bp.x()) / 2, (rp.y() + bp.y()) / 2)
                if inner.contains(mid):
                    self._text(p, mid.x(), mid.y() - 12, f"LOS {fmt_dist(distance_m(*rover, *base))}",
                               hc, size=14)
            # R4.3 base station marker, pinned to the edge when off the map
            on_map = inner.contains(bp)
            mp = bp if on_map else _exit_point(c, bp, inner)
            p.setPen(QPen(Qt.black, 1.5))
            p.setBrush(BASE_C)
            p.drawRect(QRectF(mp.x() - 7, mp.y() - 7, 14, 14))
            p.setBrush(Qt.NoBrush)
            self._text(p, mp.x() + (11 if mp.x() < rect.right() - 60 else -11), mp.y(),
                       "BASE" if on_map else "B", BASE_C, "l" if mp.x() < rect.right() - 60 else "r", 14)

        # R4.2 waypoints and the route through them
        wps = [self._geo_to_map(*wp) for wp in self.state.waypoints]
        if len(wps) > 1:
            route = QPainterPath()
            route.moveTo(wps[0])
            for q in wps[1:]:
                route.lineTo(q)
            self._stroke(p, route, WAYPOINT_C, 1.5, Qt.DashLine)
        for i, q in enumerate(wps):
            p.setPen(QPen(Qt.black, 1.5))
            p.setBrush(WAYPOINT_C)
            p.drawEllipse(q, 7, 7)
            p.setBrush(Qt.NoBrush)
            self._text(p, q.x() + 11, q.y(), str(i + 1), WAYPOINT_C, "l", 14)

        # R4.5 rover position and camera viewcone
        if rp is not None and t.heading_deg is not None:
            # the cameras are fixed and face forward
            fov, cone_r = self.cam.hfov_deg, 100.0
            cone = QPainterPath()
            cone.moveTo(rp)
            cone.arcTo(QRectF(rp.x() - cone_r, rp.y() - cone_r, 2 * cone_r, 2 * cone_r),
                       90 - t.heading_deg - fov / 2, fov)
            cone.closeSubpath()
            p.fillPath(cone, QColor(CYAN.red(), CYAN.green(), CYAN.blue(), 60))
            p.strokePath(cone, QPen(QColor(CYAN.red(), CYAN.green(), CYAN.blue(), 170), 1.0))
            p.save()
            p.translate(rp)
            p.rotate(t.heading_deg)
            arrow = QPainterPath()
            arrow.addPolygon(self._poly((0, -12), (8, 9), (0, 4), (-8, 9)))
            arrow.closeSubpath()
            p.fillPath(arrow, WHITE)
            p.strokePath(arrow, QPen(Qt.black, 1.5))
            p.restore()
        elif rp is not None:
            # position but no heading: plain dot
            p.setPen(QPen(Qt.black, 1.5))
            p.setBrush(WHITE)
            p.drawEllipse(rp, 6, 6)
            p.setBrush(Qt.NoBrush)
        else:
            self._text(p, c.x(), c.y(), "NO GPS", AMBER, size=16)

        # labels
        self._text(p, rect.right() - 12, rect.top() + 14, "N", WHITE, "r", 14)
        header_y = rect.top() + 14
        if self.tiles.offline:
            self._text(p, c.x(), header_y, "MAP OFFLINE", RED, size=14)
            header_y += 20
        sd = self.seeder
        if sd.busy:
            self._text(p, c.x(), header_y, f"CACHING {sd.jobs_done + 1}/{sd.jobs_total}  "
                       f"{sd.progress * 100:.0f}%", CYAN, size=14)
        elif sd.error:
            self._text(p, c.x(), header_y, f"CACHE: {sd.error}", AMBER, size=14)
        if not self.follow:
            self._text(p, rect.left() + self.GRIP + 6, rect.top() + 14, "R: FOLLOW", GREY, "l", 14)

        mpp = metres_per_px(lat, z)
        target_m = mpp * 80
        mag = 10 ** math.floor(math.log10(target_m))
        nice = max(m for m in (1 * mag, 2 * mag, 5 * mag) if m <= target_m)
        bar_px = nice / mpp
        sx, sy = rect.left() + 10, rect.bottom() - 10
        bar = QPainterPath()
        bar.moveTo(sx, sy - 5)
        bar.lineTo(sx, sy)
        bar.lineTo(sx + bar_px, sy)
        bar.lineTo(sx + bar_px, sy - 5)
        self._stroke(p, bar, WHITE, 1.5)
        self._text(p, sx + bar_px + 6, sy - 4, f"{nice:g} m", WHITE, "l", 14)
        self._text(p, rect.right() - 10, sy - 4, f"z{z}", GREY, "r", 14)

        # resize grip
        grip = QPainterPath()
        for k in (6, 11, 16):
            grip.moveTo(rect.left() + 2, rect.top() + k)
            grip.lineTo(rect.left() + k, rect.top() + 2)
        self._stroke(p, grip, WHITE, 1.2)
        p.restore()
        p.setPen(QPen(GREY, 1))
        p.drawRect(rect)

# --------------------------------------------------------------------------

def main():
    rclpy.init(args=sys.argv)
    node = HudNode()
    args = SimpleNamespace(
        no_video=node.param("no_video"),
        camera=node.param("camera"),
        tiles=node.param("tiles_url"),
        zoom=node.param("zoom"),
    )
    fake = node.param("fake_data")
    telemetry = FakeTelemetry() if fake else RosTelemetry(node)
    state = HudState(node.param("state_file") or os.path.join(
        "~/.config/uirover", "rover_hud_fake.json" if fake else "rover_hud.json"), node.get_logger())
    base_lat, base_lon = node.param("base_lat"), node.param("base_lon")
    if not (math.isnan(base_lat) or math.isnan(base_lon)):
        state.base = (base_lat, base_lon)
    elif fake and state.base is None:
        state.base = offset_latlon(HOME_LAT, HOME_LON, -150.0, -90.0)
    camera_control = CameraControl(node)
    conf = node.param("mapproxy_config")
    if not conf:
        try:
            conf = os.path.join(get_package_share_directory("uirover_basestation"),
                                "mapproxy", "mapproxy.yaml")
        except PackageNotFoundError:
            conf = ""
    executor = SingleThreadedExecutor()
    executor.add_node(node)
    threading.Thread(target=executor.spin, name="ros-executor", daemon=True).start()

    app = QApplication(sys.argv[:1])
    # Ctrl+C / launch shutdown: leave the Qt loop so a running mapproxy-seed is
    # stopped below. (Handled within one 33 ms HUD tick, when Python runs.)
    signal.signal(signal.SIGINT, lambda *_: app.quit())
    signal.signal(signal.SIGTERM, lambda *_: app.quit())
    seeder = MapSeeder(conf, node.param("seed_concurrency"), node.get_logger())
    hud = RoverHud(args, telemetry, camera_control, state, seeder)
    hud.showFullScreen() if node.param("fullscreen") else hud.show()
    code = app.exec_()
    seeder.stop()
    # The video threads may be blocked inside GStreamer waiting for packets;
    # skip interpreter teardown so they don't abort the process on exit.
    sys.stdout.flush()
    os._exit(code)


if __name__ == "__main__":
    main()
