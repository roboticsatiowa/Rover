#!/usr/bin/env python3
"""
UI Rover basestation HUD.

Live GStreamer feed from one of the rover cameras with a minimal overlay:
GPS position, heading, speed, roll/pitch, camera view direction, operation
mode (DRIVE / ARM, same meaning as control_mode in
uirover_simple_hardware/interface_node.py), active camera, link pings,
datalink throughput and a minimap from the local mapproxy tile server.

Runs as the ROS 2 node `rover_hud` (see RosTelemetry for the topics it reads).
Anything without fresh data (stale_timeout) is shown as N/A.

  position / fix   sensor_msgs/NavSatFix               fix_topic
  fix type / sats  ublox_msgs/NavPVT (optional)        navpvt_topic
  speed / heading  geometry_msgs/TwistWithCovStamped   velocity_topic
                   (heading = GPS course, only while moving)
  roll / pitch     sensor_msgs/Imu                      imu_topic
                   (orientation if filled in, otherwise from the accelerometer)
  mode             std_msgs/UInt8, 0 = DRIVE, 1 = ARM   control_mode_topic
  pings            `ping` from this machine
  link throughput  byte counters of link_interface (auto: route to rover modem)
  camera           /select_camera service + /active_camera topic (camera_selector
                   on the rover), so only the camera being watched uses bandwidth

Video is the RTP/H.264-over-UDP stream sent by uirover_video/camera_stream.cpp
(camera_0 -> udp:5000, camera_1 -> udp:5001). Both streams are received at
all times so switching camera is instant.

Run:   ros2 run uirover_basestation rover_hud
       ros2 run uirover_basestation rover_hud --ros-args -p fake_data:=true -p no_video:=true
Keys:  1/2 or C  switch camera      +/- or wheel  map zoom
       H         toggle overlay     F / F11       fullscreen
       Q         quit               Esc           leave fullscreen
"""

import math
import os
import random
import re
import signal
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from types import SimpleNamespace

import rclpy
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

from PyQt5.QtCore import QPointF, QRectF, Qt, QTimer, QUrl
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
TILT_WARN_DEG, TILT_DANGER_DEG = 15.0, 25.0

WHITE = QColor(235, 235, 235)
GREY = QColor(170, 170, 170)
GREEN = QColor(80, 220, 110)
AMBER = QColor(255, 190, 60)
RED = QColor(255, 80, 70)
CYAN = QColor(90, 210, 255)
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
            for ping, (mean, jitter, loss) in zip(s.pings, self.PING_PROFILES):
                if random.random() < loss:
                    ping.rtt_ms = PING_TIMEOUT
                else:
                    spike = 140.0 if random.random() < 0.04 else 0.0
                    ping.rtt_ms = max(0.3, random.gauss(mean, jitter)) + spike

        if t >= self._next_link:
            self._next_link = t + 0.5
            burst = 9.0 * max(0.0, math.sin(0.045 * t)) ** 8
            used = 9 + 3 * math.sin(0.2 * t) + burst + random.gauss(0, 0.6)
            s.link_mbps = max(used, 0.0)

        return s


# --------------------------------------------------------------------------
# Real telemetry
# --------------------------------------------------------------------------

class PingMonitor:
    """Pings each host from this machine once per interval, one thread per host."""

    def __init__(self, hosts, interval_s, logger):
        self.interval_s = interval_s
        self.logger = logger
        self._results = {h: (None, 0.0) for h in hosts}  # host -> (rtt, time measured)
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
            with self._lock:
                self._results[host] = (rtt, time.monotonic())
            time.sleep(max(0.0, self.interval_s - (time.monotonic() - start)))

    def rtt(self, host, max_age_s):
        with self._lock:
            rtt, stamp = self._results.get(host, (None, 0.0))
        return rtt if time.monotonic() - stamp <= max_age_s else None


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
        self.pings = PingMonitor([h for _, h in PING_TARGETS], node.param("ping_interval"), log)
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
        "link_interface": "",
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
# Helpers
# --------------------------------------------------------------------------

def compass_name(deg):
    names = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
             "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]
    return names[int((deg % 360) / 22.5 + 0.5) % 16]


NA = "N/A"


def ping_color(rtt):
    if rtt is None:
        return GREY
    if rtt >= 150:
        return RED
    return WHITE if rtt < 50 else AMBER


def tilt_color(deg):
    a = abs(deg)
    return WHITE if a < TILT_WARN_DEG else AMBER if a < TILT_DANGER_DEG else RED


# --------------------------------------------------------------------------
# Main widget
# --------------------------------------------------------------------------

class RoverHud(QWidget):

    MARGIN = 16
    FONT_PX = 20
    LINE_H = 27
    MAP_SIZE = 300

    def __init__(self, args, telemetry, camera_control):
        super().__init__()
        self.setWindowTitle("UI Rover HUD")
        self.resize(1280, 720)
        self.setMinimumSize(640, 360)
        self.setFocusPolicy(Qt.StrongFocus)

        self.telemetry = telemetry
        self.camera_control = camera_control
        self.receivers = [VideoReceiver(c, enabled=not args.no_video) for c in CAMERAS]
        self.cam_index = max(0, min(args.camera, len(CAMERAS) - 1))
        self.zoom = max(MIN_ZOOM, min(args.zoom, MAX_ZOOM))
        self.tiles = TileCache(args.tiles, self.update)
        self.show_overlay = True
        self._fonts = {}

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
        self.update()

    def select_camera(self, idx):
        self.cam_index = idx % len(CAMERAS)
        self.camera_control.request(self.cam.name)

    def set_zoom(self, z):
        self.zoom = max(MIN_ZOOM, min(z, MAX_ZOOM))

    # ---------------------------------------------------------------- input

    def keyPressEvent(self, e):
        k, txt = e.key(), e.text()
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
        else:
            super().keyPressEvent(e)

    def wheelEvent(self, e):
        self.set_zoom(self.zoom + (1 if e.angleDelta().y() > 0 else -1))

    def mouseDoubleClickEvent(self, e):
        self.showNormal() if self.isFullScreen() else self.showFullScreen()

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

    def _text_block(self, p, x, y, lines, anchor="tl"):
        """Lines of (text, colour) on a light backing. anchor: tl, tr or bl corner at (x, y)."""
        p.setFont(self._font(self.FONT_PX))
        fm = p.fontMetrics()
        pad = 8
        w = max(fm.horizontalAdvance(s) for s, _ in lines) + 2 * pad
        h = len(lines) * self.LINE_H + 2 * pad - 6
        left = x - w if anchor == "tr" else x
        top = y - h if anchor == "bl" else y
        p.fillRect(QRectF(left, top, w, h), BACKING)
        for i, (s, color) in enumerate(lines):
            self._text(p, left + pad, top + pad + self.LINE_H * i + self.LINE_H / 2 - 3, s, color, "l")

    def _stroke(self, p, path, color=WHITE, width=2.0):
        p.strokePath(path, QPen(SHADOW, width + 2))
        p.strokePath(path, QPen(color, width))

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
        u = min(self.width() / DESIGN_W, self.height() / DESIGN_H)
        p.translate((self.width() - DESIGN_W * u) / 2, (self.height() - DESIGN_H * u) / 2)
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
        """Compass ticks across the top with the heading below."""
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
            pos = (f"{abs(t.lat):.6f} {'N' if t.lat >= 0 else 'S'}  "
                   f"{abs(t.lon):.6f} {'E' if t.lon >= 0 else 'W'}", WHITE)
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
        lines = []
        for ping in t.pings:
            if ping.rtt_ms is None:
                rtt = NA
            elif ping.rtt_ms == PING_TIMEOUT:
                rtt = "TIMEOUT"
            else:
                rtt = f"{ping.rtt_ms:5.1f} ms"
            lines.append((f"{ping.label:<11} {ping.host:<13} {rtt:>8}", ping_color(ping.rtt_ms)))
        if t.link_mbps is None:
            lines.append((f"{'LINK':<11} {NA}", GREY))
        else:
            lines.append((f"{'LINK':<11} {t.link_mbps:.2f} Mbps", WHITE))
        self._text_block(p, self.MARGIN, DESIGN_H - self.MARGIN, lines, "bl")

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
        size = self.MAP_SIZE
        rect = QRectF(DESIGN_W - self.MARGIN - size, DESIGN_H - self.MARGIN - size, size, size)
        c = rect.center()
        z = self.zoom

        p.save()
        p.setClipRect(rect, Qt.IntersectClip)
        p.fillRect(rect, QColor(0, 0, 0, 200))
        has_pos = t.lat is not None and t.lon is not None
        lat, lon = (t.lat, t.lon) if has_pos else (HOME_LAT, HOME_LON)
        gx, gy = lonlat_to_px(lat, lon, z)
        half = size / 2
        for tx in range(math.floor((gx - half) / TILE_SIZE), math.floor((gx + half) / TILE_SIZE) + 1):
            for ty in range(math.floor((gy - half) / TILE_SIZE), math.floor((gy + half) / TILE_SIZE) + 1):
                target = QRectF(c.x() + tx * TILE_SIZE - gx, c.y() + ty * TILE_SIZE - gy,
                                TILE_SIZE, TILE_SIZE)
                self._draw_tile(p, z, tx, ty, target)

        if has_pos and t.heading_deg is not None:
            # viewcone: the cameras are fixed and face forward
            fov, cone_r = self.cam.hfov_deg, 100.0
            cone = QPainterPath()
            cone.moveTo(c)
            cone.arcTo(QRectF(c.x() - cone_r, c.y() - cone_r, 2 * cone_r, 2 * cone_r),
                       90 - t.heading_deg - fov / 2, fov)
            cone.closeSubpath()
            p.fillPath(cone, QColor(CYAN.red(), CYAN.green(), CYAN.blue(), 60))
            p.strokePath(cone, QPen(QColor(CYAN.red(), CYAN.green(), CYAN.blue(), 170), 1.0))
            # rover
            p.save()
            p.translate(c)
            p.rotate(t.heading_deg)
            arrow = QPainterPath()
            arrow.addPolygon(self._poly((0, -12), (8, 9), (0, 4), (-8, 9)))
            arrow.closeSubpath()
            p.fillPath(arrow, WHITE)
            p.strokePath(arrow, QPen(Qt.black, 1.5))
            p.restore()
        elif has_pos:
            # position but no heading: plain dot
            p.setPen(QPen(Qt.black, 1.5))
            p.setBrush(WHITE)
            p.drawEllipse(c, 6, 6)
            p.setBrush(Qt.NoBrush)
        else:
            self._text(p, c.x(), c.y(), "NO GPS", AMBER, size=16)

        self._text(p, rect.right() - 12, rect.top() + 14, "N", WHITE, "r", 14)
        if self.tiles.offline:
            self._text(p, c.x(), rect.top() + 14, "MAP OFFLINE", RED, size=14)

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
    telemetry = FakeTelemetry() if node.param("fake_data") else RosTelemetry(node)
    camera_control = CameraControl(node)
    executor = SingleThreadedExecutor()
    executor.add_node(node)
    threading.Thread(target=executor.spin, name="ros-executor", daemon=True).start()

    signal.signal(signal.SIGINT, signal.SIG_DFL)  # Ctrl+C / launch shutdown quits
    app = QApplication(sys.argv[:1])
    hud = RoverHud(args, telemetry, camera_control)
    hud.showFullScreen() if node.param("fullscreen") else hud.show()
    code = app.exec_()
    # The video threads may be blocked inside GStreamer waiting for packets;
    # skip interpreter teardown so they don't abort the process on exit.
    sys.stdout.flush()
    os._exit(code)


if __name__ == "__main__":
    main()
