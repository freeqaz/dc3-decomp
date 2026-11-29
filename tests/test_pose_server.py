"""Camera mode of native/scripts/pose_server.py, without a camera (PLAN P-2).

No webcam, no v4l2loopback and no /dev/video* on the box this was written on,
so the camera half of the server is exercised through a fake capture object
that behaves like cv2.VideoCapture on a V4L2 device: it records what the server
asks for, serves frames on a fake clock, stamps them through CAP_PROP_POS_MSEC
the way the V4L2 backend does, and can stop delivering.

What is pinned:
  * the capture request: 640x480, 30 fps, two driver buffers (one halves the
    rate a UVC camera delivers: np-gpd-camfps), and the capture thread that
    goes with them (NewestFrameCapture): newest frame wins, a frame's stamp
    stays its own, a failed device read is a failed read, release is the
    thread's;
  * "no camera" (will not open / opens but never delivers) is EXIT_NO_CAMERA,
    decided before the model loads, and the real script exits with it fast;
  * timestamps: the packet carries the frame's capture time (device clock when
    plausible, else read time), MediaPipe gets the same instant as strictly
    increasing integer ms (it raises on a repeat);
  * a camera that stops delivering mid-run is EXIT_CAMERA_LOST, not a silent
    socket;
  * HFOV: --hfov reaches the backend, and the default focal length is the
    Kinect's own (285.63 px at 320 wide);
  * the wire packet's frame size is the frame actually delivered, not the size
    requested.

Plain unittest (no pytest needed); registered with ctest as PoseServer.Python.
Run: python3 tests/test_pose_server.py
"""

import json
import contextlib
import os
import queue
import re
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SERVER = os.path.join(REPO, "native", "scripts", "pose_server.py")
sys.path.insert(0, os.path.join(REPO, "native", "scripts"))

import pose_server as ps  # noqa: E402  (imports nothing heavy at module level)


class MacSchedulingTest(unittest.TestCase):
    def test_other_platforms_keep_their_scheduling(self):
        from unittest import mock
        with mock.patch.object(ps.sys, "platform", "linux"), \
                mock.patch.object(ps.os, "setpriority", create=True) as setter:
            self.assertFalse(ps.clear_background_scheduling())
            setter.assert_not_called()

    def test_mac_sensor_clears_only_its_own_background_policy(self):
        from unittest import mock
        with mock.patch.object(ps.sys, "platform", "darwin"), \
                mock.patch.object(ps.os, "PRIO_DARWIN_PROCESS", 4, create=True), \
                mock.patch.object(ps.os, "setpriority", create=True) as setter:
            self.assertTrue(ps.clear_background_scheduling())
            setter.assert_called_once_with(4, 0, 0)

    def test_a_python_without_the_constant_still_clears_it(self):
        # os.PRIO_DARWIN_PROCESS arrived in Python 3.12; before that the patch
        # this came from raised AttributeError and left the server throttled.
        import types
        from unittest import mock
        calls = []
        bare_os = types.SimpleNamespace(setpriority=lambda *a: calls.append(a))
        with mock.patch.object(ps.sys, "platform", "darwin"), mock.patch.object(ps, "os", bare_os):
            self.assertTrue(ps.clear_background_scheduling())
        self.assertEqual(calls, [(4, 0, 0)])

    def test_the_server_clears_it_before_it_runs(self):
        from unittest import mock
        order = []
        with mock.patch.object(ps, "parse_args", return_value=object()), \
                mock.patch.object(ps, "clear_background_scheduling",
                                  side_effect=lambda: order.append("clear")), \
                mock.patch.object(ps, "run", side_effect=lambda args: order.append("run")):
            ps.main([])
        self.assertEqual(order, ["clear", "run"])

    def test_an_unavailable_policy_does_not_disable_tracking(self):
        from unittest import mock
        with mock.patch.object(ps.sys, "platform", "darwin"), \
                mock.patch.object(ps.os, "PRIO_DARWIN_PROCESS", 4, create=True), \
                mock.patch.object(ps.os, "setpriority", side_effect=PermissionError("denied"),
                                  create=True):
            self.assertFalse(ps.clear_background_scheduling())


class FakeClock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += max(s, 0.0)


class FakeFrame:
    def __init__(self, w, h):
        self.shape = (h, w, 3)


class FakeCv2:
    """The slice of the cv2 API pose_server.py uses, around FakeCapture."""
    CAP_PROP_FRAME_WIDTH = 3
    CAP_PROP_FRAME_HEIGHT = 4
    CAP_PROP_FPS = 5
    CAP_PROP_POS_MSEC = 0
    CAP_PROP_POS_FRAMES = 1
    CAP_PROP_BUFFERSIZE = 38

    def __init__(self, capture):
        self.capture = capture
        self.opened_with = []

    def VideoCapture(self, source, *api):
        self.opened_with.append(source)
        return self.capture


class FakeDevices:
    """V4L2Devices' interface over a dict {node: (is_capture, card)} plus
    by-id symlinks {name: node}; `replace` swaps the set, as a USB camera
    re-enumerating under new node numbers does."""
    by_id_dir = "/dev/v4l/by-id"

    def __init__(self, nodes=None, by_id=None, available=True):
        self.replace(nodes or {}, by_id or {})
        self._available = available

    def replace(self, nodes, by_id=None):
        self._nodes = dict(nodes)
        self._by_id = dict(by_id or {})

    def available(self):
        return self._available

    def nodes(self):
        return sorted(self._nodes, key=lambda n: int(n[len("/dev/video"):]))

    def query(self, path):
        if path not in self._nodes:
            return False, "cannot open (No such device)"
        ok, card = self._nodes[path]
        return (True, card) if ok else (False, f"{card}: no video capture")

    def realpath(self, path):
        name = os.path.basename(path)
        if path.startswith(self.by_id_dir + "/") and name in self._by_id:
            return self._by_id[name]
        return path

    def exists(self, path):
        if path.startswith(self.by_id_dir + "/"):
            return os.path.basename(path) in self._by_id
        return path in self._nodes

    def by_id_names(self):
        return dict(self._by_id)


GPD_BEFORE = {"/dev/video0": (True, "Integrated Camera"), "/dev/video1": (False, "Integrated Camera")}
GPD_AFTER = {"/dev/video1": (True, "Integrated Camera"), "/dev/video2": (False, "Integrated Camera")}
BY_ID = "usb-SunplusIT_Inc_Integrated_Camera_JX20250923V2-video-index0"


class FakeCapture:
    """A V4L2-like camera. `frames` frames are delivered (None = forever), each
    `period` s apart on `clock`, captured `latency` s before read() returns and
    stamped on the same clock through CAP_PROP_POS_MSEC (`device_ts`)."""

    def __init__(self, clock, opens=True, frames=None, size=(640, 480), period=1 / 30.0,
                 latency=0.02, device_ts=True, real_delay=0.0):
        self.clock, self.opens, self.frames = clock, opens, frames
        self.size, self.period, self.latency = size, period, latency
        self.device_ts, self.real_delay = device_ts, real_delay
        self.sets = []
        self.reads = 0
        self.last_capture = 0.0
        self.captures = []
        self.released = False

    def isOpened(self):
        return self.opens

    def set(self, prop, value):
        self.sets.append((prop, value))
        return True

    def get(self, prop):
        if prop == FakeCv2.CAP_PROP_POS_MSEC:
            return self.last_capture * 1000.0 if self.device_ts else 0.0
        if prop == FakeCv2.CAP_PROP_FPS:
            return 30.0
        return 0.0

    def read(self):
        if self.real_delay:
            time.sleep(self.real_delay)
        self.clock.sleep(self.period)
        if self.frames is not None and self.reads >= self.frames:
            return False, None
        self.reads += 1
        self.last_capture = self.clock() - self.latency
        self.captures.append(self.last_capture)
        return True, FakeFrame(*self.size)

    def release(self):
        self.released = True


class FakeBackend:
    def __init__(self):
        self.timestamps = []

    def process(self, frame, ts_ms):
        self.timestamps.append(ts_ms)
        joints = [(0.01 * j, 1.0, 2.5, 0.9) for j in range(20)]
        return [(7, joints)]


def args_for(**kw):
    a = ps.parse_args(["--socket", kw.pop("socket", "/nonexistent.sock")])
    # The fake-clock tests script the camera read by read; the capture thread
    # has its own tests (NewestFrameCaptureTest, CaptureThreadLoopTest).
    kw.setdefault("capture_thread", False)
    for k, v in kw.items():
        setattr(a, k, v)
    return a


class CameraRequestTest(unittest.TestCase):
    def test_requests_640x480_at_30fps_with_two_driver_buffers(self):
        clock = FakeClock()
        cap = FakeCapture(clock)
        cv2 = FakeCv2(cap)
        got_cap, frame = ps.open_camera(cv2, 2, 640, 480, clock=clock, sleep=clock.sleep)
        self.assertIs(got_cap, cap)
        self.assertEqual(cv2.opened_with, [2])
        self.assertEqual(frame.shape[:2], (480, 640))
        sets = dict(cap.sets)
        self.assertEqual(sets[FakeCv2.CAP_PROP_FRAME_WIDTH], 640)
        self.assertEqual(sets[FakeCv2.CAP_PROP_FRAME_HEIGHT], 480)
        self.assertEqual(sets[FakeCv2.CAP_PROP_FPS], 30.0)
        # Two, not one: with one buffer uvcvideo has nowhere to put every
        # other frame (measured on the GPD camera: 15 fps from a 30 fps sensor).
        self.assertEqual(sets[FakeCv2.CAP_PROP_BUFFERSIZE], 2)
        self.assertEqual(ps.CAMERA_BUFFERS, 2)

    def test_a_camera_that_will_not_open_is_no_camera(self):
        clock = FakeClock()
        with self.assertRaises(ps.ServerExit) as cm:
            ps.open_camera(FakeCv2(FakeCapture(clock, opens=False)), 0, 640, 480,
                           clock=clock, sleep=clock.sleep)
        self.assertEqual(cm.exception.code, ps.EXIT_NO_CAMERA)

    def test_a_camera_that_opens_but_never_delivers_is_no_camera(self):
        clock = FakeClock()
        cap = FakeCapture(clock, frames=0)
        t0 = clock()
        with self.assertRaises(ps.ServerExit) as cm:
            ps.open_camera(FakeCv2(cap), 0, 640, 480, clock=clock, sleep=clock.sleep)
        self.assertEqual(cm.exception.code, ps.EXIT_NO_CAMERA)
        self.assertTrue(cap.released)
        self.assertGreaterEqual(clock() - t0, ps.FIRST_FRAME_TIMEOUT_S)
        self.assertLess(clock() - t0, ps.FIRST_FRAME_TIMEOUT_S + 1.0)


class ScriptedCapture:
    """A capture whose read() blocks until the test feeds it: ("frame", name,
    stamp_ms) or ("fail",). get(CAP_PROP_POS_MSEC) is the stamp of the frame
    read() returned last, as on a real device."""

    def __init__(self, first_stamp_ms=0.0):
        self.feed = queue.Queue()
        self.pos_msec = first_stamp_ms
        self.released = 0
        self.released_by = None
        self.reads_started = 0

    def frame(self, name, stamp_ms):
        self.feed.put(("frame", name, stamp_ms))

    def fail(self):
        self.feed.put(("fail",))

    def read(self):
        self.reads_started += 1
        item = self.feed.get()
        if item[0] == "fail":
            return False, None
        self.pos_msec = item[2]
        return True, item[1]

    def get(self, prop):
        return self.pos_msec if prop == FakeCv2.CAP_PROP_POS_MSEC else 30.0

    def release(self):
        self.released += 1
        self.released_by = threading.current_thread().name


def wait_until(cond, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.002)
    return cond()


class NewestFrameCaptureTest(unittest.TestCase):
    """The capture thread: what the loop reads is the newest frame the camera
    delivered, with that frame's own stamp."""

    def make(self, cap, **kw):
        nf = ps.NewestFrameCapture(cap, FakeCv2(cap), **kw)
        self.addCleanup(lambda: (nf.release(0.0), cap.fail()))
        return nf

    def test_the_newest_frame_wins_and_is_handed_out_once(self):
        cap = ScriptedCapture()
        nf = self.make(cap, wait_s=0.05)
        for i, name in enumerate(("a", "b", "c")):
            cap.frame(name, 100.0 + i)
        self.assertTrue(wait_until(lambda: nf.frames_read == 3))
        self.assertEqual(nf.read(), (True, "c"))
        self.assertEqual(nf.get(FakeCv2.CAP_PROP_POS_MSEC), 102.0)
        self.assertEqual(nf.replaced, 2)
        # Nothing new: a failed read after wait_s, not the same frame again.
        t0 = time.monotonic()
        self.assertEqual(nf.read(), (False, None))
        self.assertGreaterEqual(time.monotonic() - t0, 0.04)
        self.assertIsNone(nf.read_time)
        cap.frame("d", 103.0)
        self.assertEqual(nf.read(), (True, "d"))
        self.assertEqual(nf.replaced, 2)

    def test_a_frames_stamp_stays_its_own_while_the_thread_reads_on(self):
        clock = FakeClock(50.0)
        cap = ScriptedCapture()
        nf = self.make(cap, clock=clock)
        cap.frame("a", 1000.0)
        self.assertEqual(nf.read(), (True, "a"))
        self.assertEqual(nf.read_time, 50.0)
        clock.t = 51.0
        cap.frame("b", 1033.0)          # the device's own stamp moves on
        self.assertTrue(wait_until(lambda: nf.frames_read == 2))
        self.assertEqual(cap.pos_msec, 1033.0)
        self.assertEqual(nf.get(FakeCv2.CAP_PROP_POS_MSEC), 1000.0)   # still a's
        self.assertEqual(nf.read_time, 50.0)
        clock.t = 52.0                  # the loop gets to b a while after it arrived
        self.assertEqual(nf.read(), (True, "b"))
        self.assertEqual(nf.get(FakeCv2.CAP_PROP_POS_MSEC), 1033.0)
        self.assertEqual(nf.read_time, 51.0)   # when it came off the device, not when it was taken

    def test_before_the_first_read_the_stamp_is_open_cameras_first_frame(self):
        cap = ScriptedCapture(first_stamp_ms=777.0)
        nf = self.make(cap)
        self.assertEqual(nf.get(FakeCv2.CAP_PROP_POS_MSEC), 777.0)

    def test_a_failed_device_read_is_a_failed_read_at_once_and_a_frame_ends_it(self):
        cap = ScriptedCapture()
        nf = self.make(cap, wait_s=30.0, pause=lambda s: None)
        cap.fail()
        t0 = time.monotonic()
        self.assertEqual(nf.read(), (False, None))
        self.assertEqual(nf.read(), (False, None))      # and stays failed, without waiting
        self.assertLess(time.monotonic() - t0, 5.0)
        cap.frame("back", 5.0)
        self.assertTrue(wait_until(lambda: nf.frames_read == 1))
        self.assertEqual(nf.read(), (True, "back"))

    def test_release_returns_under_a_blocked_read_and_the_thread_releases_the_device(self):
        cap = ScriptedCapture()
        nf = ps.NewestFrameCapture(cap, FakeCv2(cap))
        self.assertTrue(wait_until(lambda: cap.reads_started == 1))
        t0 = time.monotonic()
        nf.release(0.05)                 # the thread is inside read()
        self.assertLess(time.monotonic() - t0, 2.0)
        self.assertEqual(cap.released, 0, "released under a read in flight")
        cap.frame("late", 1.0)           # the read comes back
        self.assertTrue(wait_until(lambda: cap.released == 1))
        self.assertEqual(cap.released_by, "pose-capture")
        self.assertEqual(nf.read(), (False, None))      # nothing after release
        nf.release(0.05)
        time.sleep(0.02)
        self.assertEqual(cap.released, 1)


class SlowBackend(FakeBackend):
    def __init__(self, seconds):
        super().__init__()
        self.seconds = seconds

    def process(self, frame, ts_ms):
        time.sleep(self.seconds)
        return super().process(frame, ts_ms)


class CaptureThreadLoopTest(unittest.TestCase):
    """The server loop on the capture thread, on the real clock: a camera
    faster than inference."""

    PERIOD = 0.01
    INFER = 0.045

    def serve(self, capture_thread):
        clock = time.monotonic
        devices = FakeDevices({"/dev/video0": (True, "Fake")})

        class RealTimeCamera(FakeCapture):
            """Delivers a frame every PERIOD of real time whether or not anyone
            reads (a read returns the newest undelivered one, like a driver
            with a free buffer), then goes away."""

            def __init__(self, n):
                super().__init__(clock, frames=n, latency=0.0)
                self.t0 = None

            def read(self):
                if self.t0 is None:
                    self.t0 = clock()
                k = max(self.reads + 1, int((clock() - self.t0) / CaptureThreadLoopTest.PERIOD) + 1)
                if k > self.frames:
                    devices.replace({})
                    return False, None
                wait = self.t0 + k * CaptureThreadLoopTest.PERIOD - clock()
                if wait > 0:
                    time.sleep(wait)
                self.reads = k
                self.last_capture = self.t0 + k * CaptureThreadLoopTest.PERIOD
                self.captures.append(self.last_capture)
                return True, FakeFrame(*self.size)

        cap = RealTimeCamera(150)
        backend = SlowBackend(self.INFER)
        result = {}
        from unittest import mock
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(ps, "CAMERA_LOST_AFTER_S", 0.2), \
                mock.patch.object(ps, "CAMERA_REOPEN_BUDGET_S", 0.3), \
                mock.patch.object(ps, "CAMERA_REOPEN_DELAYS_S", (0.1, 0.1)):
            model = os.path.join(d, "m.task")
            open(model, "w").close()
            sock_path = os.path.join(d, "s.sock")
            a = args_for(socket=sock_path, model=model, capture_thread=capture_thread)

            def run():
                try:
                    ps.run(a, cv2=FakeCv2(cap), make_backend=lambda _a: (backend, 20, 1),
                           devices=devices)
                    result["exit"] = None
                except ps.ServerExit as e:
                    result["exit"] = e.code

            th = threading.Thread(target=run, daemon=True)
            th.start()
            self.assertTrue(wait_until(lambda: os.path.exists(sock_path), 10))
            c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            c.connect(sock_path)
            packets = read_packets(c, 10 ** 6, timeout=20)
            th.join(30)
            c.close()
        self.assertFalse(th.is_alive(), "server still running")
        self.assertEqual(result.get("exit"), ps.EXIT_CAMERA_LOST)
        frames = [p for p in packets if p[2] == 1]
        return cap, frames

    def test_inference_gets_the_newest_frame_not_the_next_one(self):
        cap, frames = self.serve(capture_thread=True)
        ts = [p[3] for p in frames]
        self.assertGreater(len(ts), 15)
        self.assertTrue(all(b > a for a, b in zip(ts, ts[1:])))
        # Capture times (to a microsecond: the stamp went through CAP_PROP_POS_MSEC's
        # milliseconds and back, which is not exact on the real clock's values).
        import bisect
        captures = sorted(cap.captures)

        def is_capture_time(t):
            i = bisect.bisect_left(captures, t)
            return any(abs(t - c) < 1e-6 for c in captures[max(i - 1, 0):i + 1])
        self.assertTrue(all(is_capture_time(t) for t in ts), "packet stamps are not capture times")
        # The camera was read all the way through at its own rate ...
        self.assertGreaterEqual(len(cap.captures), 140)
        # ... and inference (4.5 camera periods) skipped to the newest frame
        # each time: far fewer packets than frames, a step of ~INFER between
        # them, and each one fresh when inference started.
        self.assertLess(len(ts), len(cap.captures) / 2)
        steps = sorted(b - a for a, b in zip(ts, ts[1:]))
        self.assertGreater(steps[len(steps) // 2], 3 * self.PERIOD)

    def test_without_the_thread_the_loop_reads_in_line(self):
        # The control: the same camera read in the loop is only read once per
        # inference, so the capture thread above is what read all 150.
        cap, frames = self.serve(capture_thread=False)
        self.assertGreater(len(frames), 15)
        self.assertLessEqual(len(cap.captures), len(frames) + 2)


class StatsCameraRateTest(unittest.TestCase):
    def test_the_stats_line_carries_the_cameras_own_rate_when_it_is_counted(self):
        import contextlib
        import io

        class Counting:
            frames_read = 0

        cap = Counting()
        st = ps.Stats()
        lines = []
        for delivered, processed in ((100, 40), (100, 40)):
            cap.frames_read += delivered
            for _ in range(processed):
                st.frame(0.05, 2)
            st.t0 -= 5.0
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                st.maybe_print(None, cap)
            lines.append(err.getvalue())
        # The first window has no earlier count to difference against.
        self.assertNotIn("camera_fps", lines[0])
        m = re.search(r"POSE_STATS: fps=([\d.]+) .* window_s=[\d.]+ camera_fps=([\d.]+)$", lines[1].strip())
        self.assertTrue(m, lines[1])
        self.assertAlmostEqual(float(m.group(1)), 8.0, delta=0.1)
        self.assertAlmostEqual(float(m.group(2)), 20.0, delta=0.2)
        # A capture that does not count (no thread, a video file): the line as before.
        st.frame(0.05, 2)
        st.t0 -= 5.0
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            st.maybe_print(None, object())
        self.assertRegex(err.getvalue().strip(), r"window_s=[\d.]+$")


class CaptureClockTest(unittest.TestCase):
    def test_device_timestamp_is_used_when_it_is_on_our_clock(self):
        clock = FakeClock()
        cap = FakeCapture(clock, latency=0.045)
        cap.read()
        stamps = ps.CaptureClock(FakeCv2(cap))
        t, ms, source = stamps.stamp(cap, clock())
        self.assertEqual(source, "device")
        self.assertAlmostEqual(t, clock() - 0.045, places=6)
        self.assertEqual(ms, 0)

    def test_read_time_when_the_device_stamp_is_absent_or_foreign(self):
        clock = FakeClock()
        for kwargs in ({"device_ts": False}, {"latency": 30.0}, {"latency": -1.0}):
            cap = FakeCapture(clock, **kwargs)
            cap.read()
            stamps = ps.CaptureClock(FakeCv2(cap))
            t, _, source = stamps.stamp(cap, clock())
            self.assertEqual(source, "read", kwargs)
            self.assertEqual(t, clock(), kwargs)

    def test_mediapipe_timestamps_strictly_increase_even_when_the_clock_does_not(self):
        clock = FakeClock()
        cap = FakeCapture(clock, device_ts=False)
        stamps = ps.CaptureClock(FakeCv2(cap))
        seen = [stamps.stamp(cap, 5.0)[1] for _ in range(4)]   # same instant x4
        seen.append(stamps.stamp(cap, 5.0004)[1])               # < 1 ms later
        seen.append(stamps.stamp(cap, 5.1)[1])
        self.assertEqual(seen, [0, 1, 2, 3, 4, 100])


class HfovTest(unittest.TestCase):
    def test_hfov_reaches_the_backend_only_when_given(self):
        self.assertNotIn("hfov_deg", ps.backend_kwargs(args_for()))
        self.assertEqual(ps.backend_kwargs(args_for(hfov=70.0))["hfov_deg"], 70.0)

    def test_default_focal_length_is_the_kinects(self):
        try:
            import numpy  # noqa: F401  (pose_mediapipe imports it)
        except ImportError:
            self.skipTest("numpy not installed")
        import math
        from pose_mediapipe import MediaPipeBackend
        b = MediaPipeBackend.__new__(MediaPipeBackend)   # no model load
        b._hfov = math.radians(MediaPipeBackend.DEFAULT_HFOV_DEG)
        # JointUtl.s: u = 160 + 285.63 * x/z over 320 px -> 571.26 px at 640.
        self.assertAlmostEqual(b._focal_px(640), 2 * 285.63, delta=0.05)
        self.assertAlmostEqual(b._focal_px(1280), 4 * 285.63, delta=0.1)
        b._hfov = math.radians(70.0)
        self.assertAlmostEqual(b._focal_px(640), 320 / math.tan(math.radians(35.0)), places=6)


def read_packets(sock, n, timeout=10.0):
    sock.settimeout(timeout)
    buf = b""
    out = []
    while len(out) < n:
        chunk = sock.recv(65536)
        if not chunk:
            break
        buf += chunk
        while len(buf) >= 4:
            (length,) = struct.unpack_from("<I", buf)
            if len(buf) < 4 + length:
                break
            body, buf = buf[4:4 + length], buf[4 + length:]
            hdr = struct.unpack_from("<IIIdHHBBH", body)
            out.append(hdr)
    return out


class ServerLoopTest(unittest.TestCase):
    def test_client_can_connect_before_camera_opens(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "pose.sock")
            args = args_for(socket=path, model=__file__)

            def open_camera(*args, **kwargs):
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                    client.connect(path)
                raise ps.ServerExit(ps.EXIT_NO_CAMERA, "camera unavailable")

            devices = FakeDevices({"/dev/video0": (True, "Fake")})
            with mock.patch.object(ps, "open_camera", side_effect=open_camera):
                with self.assertRaises(ps.ServerExit) as error:
                    ps.run(args, cv2=FakeCv2(None), devices=devices)
            self.assertEqual(error.exception.code, ps.EXIT_NO_CAMERA)
            self.assertFalse(os.path.exists(path))

    def test_stream_carries_capture_times_and_actual_size_then_reports_a_lost_camera(self):
        clock = FakeClock()
        # A 16:9 camera that ignored the 640x480 request; delivers 120 frames
        # (a little real delay so the test's client can connect), then stops.
        cap = FakeCapture(clock, frames=120, size=(1280, 720), latency=0.03, real_delay=0.004)
        backend = FakeBackend()
        with tempfile.TemporaryDirectory() as d:
            model = os.path.join(d, "m.task")
            open(model, "w").close()
            sock_path = os.path.join(d, "s.sock")
            a = args_for(socket=sock_path, model=model)
            result = {}

            def serve():
                try:
                    ps.run(a, cv2=FakeCv2(cap), make_backend=lambda _a: (backend, 20, 1),
                           clock=clock, sleep=clock.sleep,
                           devices=FakeDevices({"/dev/video0": (True, "Fake")}))
                    result["exit"] = None
                except ps.ServerExit as e:
                    result["exit"] = e.code

            th = threading.Thread(target=serve, daemon=True)
            th.start()
            deadline = time.monotonic() + 10
            while not os.path.exists(sock_path) and time.monotonic() < deadline:
                time.sleep(0.005)
            c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            c.connect(sock_path)
            packets = read_packets(c, 40)
            th.join(20)
            c.close()

        self.assertFalse(th.is_alive(), "server did not exit after the camera stopped")
        self.assertEqual(result.get("exit"), ps.EXIT_CAMERA_LOST)
        self.assertGreaterEqual(len(packets), 40)
        for magic, _fid, persons, _ts, w, h, nl, layout, _pad in packets:
            self.assertEqual(magic, ps.PROTOCOL_MAGIC)
            self.assertEqual((w, h), (1280, 720))
            self.assertEqual((nl, layout, persons), (20, 1, 1))
        ids = [p[1] for p in packets]
        self.assertEqual(ids, list(range(ids[0], ids[0] + len(ids))))
        ts = [p[3] for p in packets]
        self.assertTrue(all(b > a for a, b in zip(ts, ts[1:])))
        # Capture time, not read time: each stamp is exactly a capture instant
        # (read() returned 30 ms later), and frames are a camera period apart.
        captures = set(cap.captures)
        self.assertTrue(all(t in captures for t in ts), "packet stamps are not capture times")
        steps = [b - a for a, b in zip(ts, ts[1:])]
        self.assertAlmostEqual(min(steps), 1 / 30.0, delta=1e-6)
        self.assertAlmostEqual(max(steps), 1 / 30.0, delta=1e-6)
        mp_ts = backend.timestamps
        self.assertTrue(all(isinstance(t, int) for t in mp_ts))
        self.assertTrue(all(b > a for a, b in zip(mp_ts, mp_ts[1:])))


class ResolveCameraTest(unittest.TestCase):
    """--camera -> device, on the GPD's two layouts (its integrated camera
    re-enumerates: video0 + metadata video1, then video1 + metadata video2)."""

    def resolve(self, spec, devices):
        logs = []
        source, desc = ps.resolve_camera(spec, devices, log=logs.append)
        return source, desc, logs

    def test_auto_takes_the_first_capture_node_and_skips_metadata(self):
        src, desc, _ = self.resolve("auto", FakeDevices(GPD_BEFORE))
        self.assertEqual(src, "/dev/video0")
        meta_first = {"/dev/video1": (False, "Integrated Camera"),
                      "/dev/video2": (True, "Integrated Camera")}
        src, desc, _ = self.resolve("auto", FakeDevices(meta_first))
        self.assertEqual(src, "/dev/video2")
        self.assertIn("skipped /dev/video1", desc)
        self.assertEqual(self.resolve(None, FakeDevices(GPD_AFTER))[0], "/dev/video1")

    def test_the_default_is_auto(self):
        self.assertEqual(ps.parse_args([]).camera, "auto")

    def test_a_missing_index_falls_back_to_the_scan_and_says_so(self):
        src, desc, logs = self.resolve("0", FakeDevices(GPD_AFTER))
        self.assertEqual(src, "/dev/video1")
        self.assertTrue(any("/dev/video0 does not exist" in l for l in logs), logs)

    def test_an_index_that_is_not_a_camera_falls_back_to_the_scan(self):
        src, _, logs = self.resolve("2", FakeDevices(GPD_AFTER))
        self.assertEqual(src, "/dev/video1")
        self.assertTrue(any("not a camera" in l for l in logs), logs)

    def test_a_present_index_is_used(self):
        self.assertEqual(self.resolve("1", FakeDevices(GPD_AFTER))[0], "/dev/video1")

    def test_by_id_names_and_paths_follow_the_device(self):
        for nodes, node in ((GPD_BEFORE, "/dev/video0"), (GPD_AFTER, "/dev/video1")):
            devs = FakeDevices(nodes, {BY_ID: node})
            self.assertEqual(self.resolve(BY_ID, devs)[0], node)
            self.assertEqual(self.resolve("/dev/v4l/by-id/" + BY_ID, devs)[0], node)
        self.assertEqual(self.resolve("/dev/video1", FakeDevices(GPD_AFTER))[0], "/dev/video1")

    def test_nothing_to_open_is_no_camera(self):
        for spec, devs in (("auto", FakeDevices({})),
                           ("auto", FakeDevices({"/dev/video3": (False, "meta")})),
                           ("/dev/video7", FakeDevices(GPD_AFTER)),
                           (BY_ID, FakeDevices(GPD_AFTER)),
                           ("/dev/video2", FakeDevices(GPD_AFTER))):
            with self.assertRaises(ps.ServerExit, msg=spec) as cm:
                ps.resolve_camera(spec, devs, log=lambda _m: None)
            self.assertEqual(cm.exception.code, ps.EXIT_NO_CAMERA)

    def test_without_v4l2_an_index_goes_to_opencv(self):
        devs = FakeDevices(available=False)
        self.assertEqual(ps.resolve_camera("auto", devs)[0], 0)
        self.assertEqual(ps.resolve_camera("2", devs)[0], 2)

    def test_a_path_opens_through_v4l2(self):
        clock = FakeClock()
        cv2 = FakeCv2(FakeCapture(clock))
        cv2.CAP_V4L2 = 200
        calls = []
        orig = cv2.VideoCapture
        cv2.VideoCapture = lambda *a: (calls.append(a), orig(*a))[1]
        ps.open_camera(cv2, "/dev/video1", 640, 480, clock=clock, sleep=clock.sleep)
        ps.open_camera(cv2, 3, 640, 480, clock=clock, sleep=clock.sleep)
        self.assertEqual(calls, [("/dev/video1", 200), (3,)])

    @unittest.skipUnless(sys.platform.startswith("linux"), "V4L2 is Linux")
    def test_the_real_query_reads_this_boxs_nodes(self):
        devs = ps.V4L2Devices()
        nodes = devs.nodes()
        for n in nodes:
            ok, desc = devs.query(n)
            self.assertIsInstance(ok, bool)
            self.assertTrue(desc)
        if not nodes:
            with self.assertRaises(ps.ServerExit):
                ps.resolve_camera("auto", devs, log=lambda _m: None)


# `system_profiler SPCameraDataType -json` as the playtest Mac printed it
# (2026-11-21) with an MX Brio plugged in beside the built-in camera. MEASURED
# there with frames, OpenCV 5.0.0: index 0 = MX Brio, index 1 = FaceTime HD.
MAC_PROFILER_JSON = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data",
                                 "pose_cameras", "mac-system_profiler-SPCameraDataType.json")
BRIO_ID = "0x220000046d0944"
FACETIME_ID = "3642F2CD-E322-42E7-9360-19815B003AA6"
TWO_USB = {"/dev/video0": (True, "Integrated Camera"), "/dev/video1": (False, "Integrated Camera"),
           "/dev/video2": (True, "MX Brio"), "/dev/video3": (False, "MX Brio")}
TWO_USB_BY_ID = {BY_ID: "/dev/video0",
                 BY_ID.replace("index0", "index1"): "/dev/video1",
                 "usb-Logitech_MX_Brio_2332AP04KR28-video-index0": "/dev/video2",
                 "usb-Logitech_MX_Brio_2332AP04KR28-video-index1": "/dev/video3"}
BRIO_BY_ID = "usb-Logitech_MX_Brio_2332AP04KR28-video-index0"


class CameraListTest(unittest.TestCase):
    """--list-cameras and the identities --camera takes (the game's camera
    setting). No test here reads this box's devices."""

    def mac(self):
        with open(MAC_PROFILER_JSON) as f:
            return ps.parse_system_profiler_cameras(f.read())

    def test_mac_cameras_are_numbered_by_unique_id_as_opencv_numbers_them(self):
        cams = self.mac()
        self.assertEqual([(c["index"], c["name"], c["id"]) for c in cams],
                         [(0, "MX Brio", BRIO_ID), (1, "FaceTime HD Camera", FACETIME_ID)])
        self.assertEqual([c["spec"] for c in cams], ["id:" + BRIO_ID, "id:" + FACETIME_ID])
        # The order is the ids', not the file's.
        with open(MAC_PROFILER_JSON) as f:
            data = json.load(f)
        data["SPCameraDataType"].reverse()
        again = ps.parse_system_profiler_cameras(json.dumps(data))
        self.assertEqual([c["id"] for c in again], [BRIO_ID, FACETIME_ID])

    def test_unplugging_the_first_mac_camera_renumbers_the_other_and_its_identity_follows(self):
        with open(MAC_PROFILER_JSON) as f:
            data = json.load(f)
        data["SPCameraDataType"] = [c for c in data["SPCameraDataType"]
                                    if c["spcamera_unique-id"] != BRIO_ID]
        alone = ps.parse_system_profiler_cameras(json.dumps(data))
        devs = FakeDevices(available=False)
        both = self.mac()
        for cams, want in ((both, 1), (alone, 0)):
            src, desc = ps.resolve_camera("id:" + FACETIME_ID, devs, lister=lambda c=cams: c)
            self.assertEqual(src, want)
            self.assertIn("FaceTime HD Camera", desc)
        # By name too, any case; a camera that is not there is EXIT_NO_CAMERA.
        self.assertEqual(ps.resolve_camera("mx brio", devs, lister=lambda: both)[0], 0)
        with self.assertRaises(ps.ServerExit) as cm:
            ps.resolve_camera("id:" + BRIO_ID, devs, lister=lambda: alone)
        self.assertEqual(cm.exception.code, ps.EXIT_NO_CAMERA)
        self.assertIn("FaceTime HD Camera", str(cm.exception))   # says what IS there

    def test_mac_auto_and_an_index_never_run_the_lister(self):
        def boom():
            raise AssertionError("listed")
        devs = FakeDevices(available=False)
        self.assertEqual(ps.resolve_camera("auto", devs, lister=boom)[0], 0)
        self.assertEqual(ps.resolve_camera("1", devs, lister=boom)[0], 1)
        self.assertEqual(ps.resolve_camera("/tmp/clip.mp4", devs, lister=boom)[0], "/tmp/clip.mp4")

    def test_a_mac_that_cannot_be_asked_is_no_camera_not_a_crash(self):
        def broken():
            raise OSError("system_profiler exited 1")
        with self.assertRaises(ps.ServerExit) as cm:
            ps.resolve_camera("id:" + BRIO_ID, FakeDevices(available=False), lister=broken)
        self.assertEqual(cm.exception.code, ps.EXIT_NO_CAMERA)
        for junk in ("", "not json", "[1, 2]"):
            try:
                self.assertEqual(ps.parse_system_profiler_cameras(junk), [])
            except ValueError:
                pass

    def test_linux_lists_capture_devices_with_their_by_id_identity(self):
        cams = ps.linux_camera_list(FakeDevices(TWO_USB, TWO_USB_BY_ID))
        self.assertEqual([(c["node"], c["name"], c["id"]) for c in cams],
                         [("/dev/video0", "Integrated Camera", BY_ID),
                          ("/dev/video2", "MX Brio", BRIO_BY_ID)])
        self.assertEqual(cams[1]["spec"], "id:" + BRIO_BY_ID)
        # No by-id link (a platform camera): the node is all there is.
        bare = ps.linux_camera_list(FakeDevices(GPD_BEFORE))
        self.assertEqual([(c["id"], c["spec"]) for c in bare], [("/dev/video0", "/dev/video0")])
        self.assertEqual(ps.linux_camera_list(FakeDevices({})), [])

    def test_a_linux_identity_follows_the_device_to_its_new_node(self):
        devs = FakeDevices(TWO_USB, TWO_USB_BY_ID)
        self.assertEqual(ps.resolve_camera("id:" + BRIO_BY_ID, devs)[0], "/dev/video2")
        self.assertEqual(ps.resolve_camera("MX Brio", devs)[0], "/dev/video2")   # by name
        devs.replace({"/dev/video4": (True, "MX Brio"), "/dev/video5": (False, "MX Brio")},
                     {BRIO_BY_ID: "/dev/video4"})
        self.assertEqual(ps.resolve_camera("id:" + BRIO_BY_ID, devs)[0], "/dev/video4")
        with self.assertRaises(ps.ServerExit) as cm:
            ps.resolve_camera("id:" + BY_ID, devs, log=lambda _m: None)
        self.assertEqual(cm.exception.code, ps.EXIT_NO_CAMERA)

    def test_two_cameras_of_one_model_get_different_names(self):
        same = {"/dev/video0": (True, "HD Webcam"), "/dev/video2": (True, "HD Webcam")}
        self.assertEqual([c["name"] for c in ps.linux_camera_list(FakeDevices(same))],
                         ["HD Webcam", "HD Webcam (2)"])

    def test_the_list_the_game_reads_is_one_line_per_camera(self):
        text = ps.format_camera_list(self.mac(), "tsv")
        self.assertEqual(text.splitlines(), [
            ps.CAMERA_LIST_HEADER,
            f"camera\tid:{BRIO_ID}\t{BRIO_ID}\tMX Brio",
            f"camera\tid:{FACETIME_ID}\t{FACETIME_ID}\tFaceTime HD Camera"])
        odd = [{"id": "a\tb", "name": "Two\nLines", "spec": "id:a\tb", "index": 0}]
        self.assertEqual(ps.format_camera_list(odd, "tsv").splitlines()[1],
                         "camera\tid:a b\ta b\tTwo Lines")
        listed = json.loads(ps.format_camera_list(self.mac(), "json", platform="darwin"))
        self.assertEqual(listed["platform"], "darwin")
        self.assertEqual([c["name"] for c in listed["cameras"]], ["MX Brio", "FaceTime HD Camera"])

    def test_list_cameras_opens_no_camera_and_imports_nothing_heavy(self):
        code = ("import sys; sys.argv=['pose_server.py','--list-cameras','tsv']; "
                "import pose_server as ps; ps.main(); "
                "heavy=[m for m in ('cv2','mediapipe','numpy') if m in sys.modules]; "
                "sys.exit(9 if heavy else 0)")
        done = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True,
                              cwd=os.path.dirname(os.path.abspath(ps.__file__)), timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.splitlines()[0], ps.CAMERA_LIST_HEADER)

    def test_a_box_that_cannot_be_listed_prints_no_cameras_and_says_why(self):
        import io

        def broken():
            raise OSError("nope")
        out = io.StringIO()
        with contextlib.redirect_stderr(io.StringIO()):
            ps.print_camera_list("tsv", out=out, lister=broken)
        self.assertEqual(out.getvalue().splitlines(),
                         [ps.CAMERA_LIST_HEADER, "error\tcould not list the cameras: nope"])


class SwitchingCv2(FakeCv2):
    """A cv2 whose VideoCapture hands out a capture per device path; any other
    path opens nothing (the node is gone)."""

    def __init__(self, captures):
        super().__init__(None)
        self.captures = captures

    def VideoCapture(self, source, *api):
        self.opened_with.append(source)
        cap = self.captures.get(source)
        return cap if cap is not None else FakeCapture(FakeClock(), opens=False)


class CameraLossTest(unittest.TestCase):
    """A camera that vanishes mid-stream and comes back under a new node (the
    GPD's re-enumeration): the server keeps the socket, flags FLAG_NO_CAMERA
    packets while it is gone, finds the camera again, and only exits 7 when it
    stays gone past the budget."""

    def serve(self, cv2, devices, clock, n_packets, camera="auto"):
        backend = FakeBackend()
        result = {}
        with tempfile.TemporaryDirectory() as d:
            model = os.path.join(d, "m.task")
            open(model, "w").close()
            sock_path = os.path.join(d, "s.sock")
            a = args_for(socket=sock_path, model=model, camera=camera)

            def run():
                try:
                    ps.run(a, cv2=cv2, make_backend=lambda _a: (backend, 20, 1),
                           clock=clock, sleep=clock.sleep, devices=devices)
                    result["exit"] = None
                except ps.ServerExit as e:
                    result["exit"] = e.code
                    result["msg"] = str(e)

            th = threading.Thread(target=run, daemon=True)
            th.start()
            deadline = time.monotonic() + 10
            while not os.path.exists(sock_path) and time.monotonic() < deadline:
                time.sleep(0.005)
            c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            c.connect(sock_path)
            packets = read_packets(c, n_packets, timeout=20)
            th.join(30)
            c.close()
        self.assertFalse(th.is_alive(), "server still running")
        return packets, result

    def test_a_re_enumerated_camera_is_found_again_under_its_new_node(self):
        clock = FakeClock()
        devices = FakeDevices(GPD_BEFORE)

        class Vanishing(FakeCapture):
            def read(self):
                ok, frame = super().read()
                if not ok:
                    # Mid-stream: the device goes away and comes back renumbered.
                    devices.replace(GPD_AFTER)
                return ok, frame

        first = Vanishing(clock, frames=60, real_delay=0.004)
        second = FakeCapture(clock, frames=60, real_delay=0.004)
        cv2 = SwitchingCv2({"/dev/video0": first, "/dev/video1": second})
        packets, result = self.serve(cv2, devices, clock, 10 ** 6)

        flags = [p[8] for p in packets]
        persons = [p[2] for p in packets]
        lost = [i for i, f in enumerate(flags) if f & ps.FLAG_NO_CAMERA]
        self.assertTrue(lost, "no FLAG_NO_CAMERA packet while the camera was gone")
        self.assertTrue(all(persons[i] == 0 for i in lost))
        self.assertTrue(all(f & ps.FLAG_UNLEVELLED for f in flags))
        # Frames before the loss, flagged packets during it, frames after it
        # (then a second loss: the renumbered camera runs out too).
        self.assertGreater(lost[0], 0)
        end = lost[0]
        while end < len(packets) and flags[end] & ps.FLAG_NO_CAMERA:
            end += 1
        resumed = [i for i in range(end, len(packets)) if persons[i] == 1]
        self.assertGreaterEqual(len(resumed), 50, "tracking did not resume after the camera came back")
        self.assertEqual(second.reads, 60, "the renumbered camera was not read")
        self.assertEqual(cv2.opened_with[0], "/dev/video0")
        self.assertIn("/dev/video1", cv2.opened_with)
        # No packet lost up to the end of the resumed stream. (Not past it:
        # the second loss sends its 0.1 s heartbeats with no real delay under
        # the fake clock -- 600 in a burst -- and a starved client lets the
        # server's Outbox drop some, which a real 0.1 s cadence never does.)
        upto = resumed[-1] + 1
        ids = [p[1] for p in packets[:upto]]
        self.assertEqual(ids, list(range(ids[0], ids[0] + len(ids))))
        # The second camera then stops too and stays gone: bounded, exit 7.
        self.assertEqual(result.get("exit"), ps.EXIT_CAMERA_LOST, result)

    def test_a_camera_that_never_comes_back_is_exit_7_after_the_budget(self):
        class HeartbeatClock(FakeClock):
            heartbeats = 0

            def sleep(self, s):
                if s == ps.NO_CAMERA_PACKET_S:
                    HeartbeatClock.heartbeats += 1
                super().sleep(s)
        clock = HeartbeatClock()

        class Counting(FakeDevices):
            scans = 0

            def nodes(self):
                Counting.scans += 1
                return super().nodes()
        devices = Counting(GPD_BEFORE)
        cap = FakeCapture(clock, frames=30, real_delay=0.004)
        cv2 = SwitchingCv2({"/dev/video0": cap})

        def vanish():
            devices.replace({})
        orig_read = cap.read

        def read():
            ok, f = orig_read()
            if not ok:
                vanish()
            return ok, f
        cap.read = read
        packets, result = self.serve(cv2, devices, clock, 10 ** 6)
        self.assertEqual(result.get("exit"), ps.EXIT_CAMERA_LOST, result)
        lost = [p for p in packets if p[8] & ps.FLAG_NO_CAMERA]
        self.assertTrue(lost)
        # The budget is measured on the SERVER's clock: from the first
        # FLAG_NO_CAMERA packet (the first ones always arrive -- the socket
        # buffer is empty when the loss starts) to the exit. Not from the
        # last packet the client saw: under the fake clock the heartbeats go
        # out in a burst, and a client starved of CPU lets the server drop
        # the tail (Outbox drops rather than queues), which a real 0.1 s
        # cadence never does.
        gone_for = clock() - lost[0][3]
        self.assertGreaterEqual(gone_for, ps.CAMERA_REOPEN_BUDGET_S)
        # It gives up at the first retry past the budget: at most one backoff late.
        self.assertLess(gone_for, ps.CAMERA_REOPEN_BUDGET_S + max(ps.CAMERA_REOPEN_DELAYS_S) + 0.5)
        m = re.search(r"not back after (\d+) s", result.get("msg", ""))
        self.assertTrue(m, result)
        self.assertGreaterEqual(int(m.group(1)), ps.CAMERA_REOPEN_BUDGET_S)
        # Retries back off: a rescan per try, far fewer than heartbeats
        # (0.5, 1, 2, then every 4 s over a 60 s budget is ~17).
        self.assertLess(Counting.scans, 25)
        self.assertGreater(Counting.scans, 10)
        self.assertGreater(HeartbeatClock.heartbeats, 500)


def serve_and_read(a, cap, n, backend=None, cv2_for=None, bodies=False):
    """Run the server on `cap` in a thread and return the first `n` headers
    (`bodies`: the whole packet bodies instead)."""
    clock = FakeClock()
    cap.clock = clock
    backend = backend or FakeBackend()
    cv2_for = cv2_for or FakeCv2
    a.capture_thread = False   # a fake clock: read by read (see args_for)
    with tempfile.TemporaryDirectory() as d:
        model = os.path.join(d, "m.task")
        open(model, "w").close()
        sock_path = os.path.join(d, "s.sock")
        a.socket, a.model = sock_path, model

        def serve():
            try:
                ps.run(a, cv2=cv2_for(cap), make_backend=lambda _a: (backend, 20, 1),
                       clock=clock, sleep=clock.sleep,
                       devices=FakeDevices({"/dev/video0": (True, "Fake")}))
            except ps.ServerExit:
                pass

        th = threading.Thread(target=serve, daemon=True)
        th.start()
        deadline = time.monotonic() + 10
        while not os.path.exists(sock_path) and time.monotonic() < deadline:
            time.sleep(0.005)
        c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        c.connect(sock_path)
        packets = (read_raw_packets if bodies else read_packets)(c, n)
        # Keep reading until the server ends on its own (the capture runs out),
        # so it never waits on accept() for a client that has gone.
        c.settimeout(0.2)
        while th.is_alive():
            try:
                if not c.recv(1 << 16):
                    break
            except socket.timeout:
                pass
        th.join(20)
        c.close()
    return packets


def declared_ms(flags):
    """The scoring latency a header's flags declare, or None."""
    if not flags & ps.FLAG_LATENCY_DECLARED:
        return None
    return ((flags >> 8) & 0xFF) * ps.LATENCY_UNIT_MS


class SourceLatencyTest(unittest.TestCase):
    """A recorded file declares a 0 ms scoring latency to the game; a camera
    declares nothing, so the game keeps scoring.dta's 100 ms (PLAN L-4;
    Skeleton_Native.cpp "Sensor latency")."""

    def test_a_recorded_file_declares_zero_and_a_camera_nothing(self):
        self.assertEqual(ps.source_latency_ms(ps.parse_args(["--video", "x.mp4"])), 0)
        self.assertIsNone(ps.source_latency_ms(ps.parse_args([])))
        self.assertIsNone(ps.source_latency_ms(ps.parse_args(["--camera", "2"])))

    def test_an_explicit_declaration_wins_for_either_source(self):
        self.assertEqual(ps.source_latency_ms(ps.parse_args(["--source-latency-ms", "150"])), 150)
        self.assertEqual(
            ps.source_latency_ms(ps.parse_args(["--video", "x.mp4", "--source-latency-ms", "40"])), 40)
        for bad in ("-5", "1001", "abc"):
            with self.assertRaises(SystemExit):
                ps.parse_args(["--source-latency-ms", bad])

    def test_the_flags_word_carries_it_in_5ms_units(self):
        self.assertEqual(ps.header_flags(None), ps.FLAG_UNLEVELLED)
        self.assertEqual(declared_ms(ps.header_flags(None)), None)
        self.assertEqual(declared_ms(ps.header_flags(0)), 0)
        self.assertEqual(declared_ms(ps.header_flags(150)), 150)
        self.assertEqual(declared_ms(ps.header_flags(1000)), 1000)
        self.assertEqual(declared_ms(ps.header_flags(62)), 60)   # rounded to 5 ms
        for ms in (None, 0, 150):
            self.assertTrue(ps.header_flags(ms) & ps.FLAG_UNLEVELLED)
        # Its own bit: not FLAG_NO_CAMERA's, and clear of the value byte.
        bits = [ps.FLAG_UNLEVELLED, ps.FLAG_NO_CAMERA, ps.FLAG_LATENCY_DECLARED]
        self.assertEqual(len(set(bits)), len(bits))
        self.assertFalse(sum(bits) & 0xFF00)
        self.assertFalse(ps.header_flags(1000) & ps.FLAG_NO_CAMERA)

    def test_every_packet_of_a_video_run_declares_zero(self):
        a = ps.parse_args(["--video", "clip.mp4"])
        packets = serve_and_read(a, FakeCapture(FakeClock(), frames=30, real_delay=0.002), 10)
        self.assertGreaterEqual(len(packets), 10)
        self.assertEqual({declared_ms(p[-1]) for p in packets}, {0})

    def test_no_packet_of_a_camera_run_declares_anything(self):
        a = ps.parse_args([])
        packets = serve_and_read(a, FakeCapture(FakeClock(), frames=30, real_delay=0.002), 10)
        self.assertGreaterEqual(len(packets), 10)
        self.assertEqual({declared_ms(p[-1]) for p in packets}, {None})


def _have_cv2_numpy():
    try:
        import cv2  # noqa: F401
        import numpy  # noqa: F401
        return True
    except ImportError:
        return False


def read_raw_packets(sock, n, timeout=10.0):
    """Whole packet bodies (after the length prefix)."""
    sock.settimeout(timeout)
    buf, out = b"", []
    while len(out) < n:
        chunk = sock.recv(1 << 20)
        if not chunk:
            break
        buf += chunk
        while len(buf) >= 4:
            (length,) = struct.unpack_from("<I", buf)
            if len(buf) < 4 + length:
                break
            out.append(buf[4:4 + length])
            buf = buf[4 + length:]
    return out


def split_v3(body):
    """(header, persons, camera block) of a v3 body."""
    hdr = struct.unpack_from("<IIIdHHBBH", body)
    off = struct.calcsize("<IIIdHHBBH")
    persons = []
    for _ in range(hdr[2]):
        (tid,) = struct.unpack_from("<i", body, off)
        off += 4 + hdr[6] * 16
        persons.append(tid)
    w, h, rf, mf, _pad = struct.unpack_from("<HHBBH", body, off)
    off += 8
    rgb = body[off:off + w * h * 3]
    mask = body[off + w * h * 3:off + w * h * 4]
    return hdr, persons, (w, h, rf, mf, rgb, mask, len(body) - off - w * h * 4)


class CameraFramesTest(unittest.TestCase):
    """Protocol v3 (--frames, PLAN P-4): the camera picture + person mask."""

    def test_frames_flag_parses_and_rejects_nonsense(self):
        self.assertEqual(ps.parse_args(["--frames", "320x240"]).frames_size, (320, 240))
        self.assertIsNone(ps.parse_args([]).frames_size)
        with self.assertRaises(SystemExit):
            ps.parse_args(["--frames", "big"])

    def test_without_frames_the_packet_is_v2_byte_for_byte(self):
        persons = [(7, [(0.1, 0.2, 2.5, 0.9)] * 20)]
        v2 = ps.pack_frame(3, 1.5, 640, 480, 20, 1, persons)
        self.assertEqual(struct.unpack_from("<I", v2, 4)[0], ps.PROTOCOL_MAGIC)
        self.assertEqual(len(v2), 4 + 28 + 4 + 20 * 16)

    def test_every_packet_says_the_camera_does_not_know_its_gravity(self):
        # Header flags bit 0: the game estimates a webcam's tilt and levels
        # it (PoseLevel_Native.h); a 0 there reads as a level Kinect.
        persons = [(7, [(0.1, 0.2, 2.5, 0.9)] * 20)]
        for image in (None, (), (bytes(12), bytes(4), 2, 2)):
            body = ps.pack_frame(3, 1.5, 640, 480, 20, 1, persons, image)[4:]
            flags = struct.unpack_from("<IIIdHHBBH", body)[-1]
            self.assertEqual(flags & ps.FLAG_UNLEVELLED, 1)

    def test_v3_appends_the_block_and_an_empty_block_means_no_picture(self):
        persons = [(7, [(0.1, 0.2, 2.5, 0.9)] * 20)]
        rgb, mask = bytes(range(6)) * 2, bytes([0, 1, 1, 0])
        body = ps.pack_frame(3, 1.5, 640, 480, 20, 1, persons, (rgb, mask, 2, 2))[4:]
        hdr, tids, (w, h, rf, mf, prgb, pmask, rest) = split_v3(body)
        self.assertEqual(hdr[0], ps.PROTOCOL_MAGIC_V3)
        self.assertEqual(tids, [7])
        self.assertEqual((w, h, rf, mf, prgb, pmask, rest), (2, 2, 1, 1, rgb, mask, 0))
        empty = ps.pack_frame(3, 1.5, 640, 480, 20, 1, [], ())[4:]
        _, _, (w, h, _, _, _, _, rest) = split_v3(empty)
        self.assertEqual((w, h, rest), (0, 0, 0))

    @unittest.skipUnless(_have_cv2_numpy(), "needs cv2 + numpy")
    def test_mask_names_the_most_confident_person_above_threshold(self):
        import cv2
        import numpy as np
        frame = np.zeros((480, 640, 3), dtype=np.uint8)
        frame[:, :, 2] = 200                       # BGR red
        a = np.zeros((480, 640), np.float32)
        b = np.zeros((480, 640), np.float32)
        a[:, :320] = 0.9                            # person 1: left half
        b[:, 200:] = 0.7                            # person 2: right part
        b[:, 200:320] = 0.95                        # ... and wins the overlap
        a[:240, 500:] = 0.4                         # below threshold: ignored
        rgb, mask, w, h = ps.camera_block(frame, [a, b], (320, 240), cv2, np)
        self.assertEqual((w, h, len(rgb), len(mask)), (320, 240, 320 * 240 * 3, 320 * 240))
        m = np.frombuffer(mask, np.uint8).reshape(240, 320)
        self.assertEqual(m[120, 10], 1)
        self.assertEqual(m[120, 130], 2)            # overlap -> higher confidence
        self.assertEqual(m[120, 300], 2)
        self.assertEqual(m[60, 290], 2)             # 0.4 never beats threshold or b
        px = np.frombuffer(rgb, np.uint8).reshape(240, 320, 3)
        self.assertEqual(tuple(px[10, 10]), (200, 0, 0))   # RGB order on the wire
        # A missing mask (None) is nobody, not a crash.
        _, mask2, _, _ = ps.camera_block(frame, [None, b], (320, 240), cv2, np)
        self.assertNotIn(1, set(mask2))

    def test_outbox_never_interleaves_a_partial_packet(self):
        class Trickle:
            """A socket that takes 1000 bytes per send, then would block."""
            def __init__(self):
                self.data = b""
                self.budget = 0

            def send(self, b):
                if self.budget <= 0:
                    raise BlockingIOError()
                n = min(len(b), self.budget, 1000)
                self.budget -= n
                self.data += b[:n]
                return n

        sock = Trickle()
        box = ps.Outbox(sock)
        p1 = struct.pack("<I", 2500) + b"a" * 2500
        p2 = struct.pack("<I", 10) + b"b" * 10
        sock.budget = 1000
        self.assertTrue(box.offer(p1))          # queued, 1000 bytes out
        self.assertFalse(box.offer(p2))         # still in flight: dropped whole
        sock.budget = 10**6
        self.assertTrue(box.offer(p2))          # rest of p1, then all of p2
        self.assertEqual(sock.data, p1 + p2)
        self.assertEqual((box.sent_packets, box.dropped_packets), (2, 1))

    @unittest.skipUnless(_have_cv2_numpy(), "needs cv2 + numpy")
    def test_stream_carries_picture_and_mask_for_the_packets_persons(self):
        import numpy as np
        clock = FakeClock()

        class RealFrameCapture(FakeCapture):
            def read(self):
                ok, _ = super().read()
                if not ok:
                    return False, None
                f = np.zeros((480, 640, 3), np.uint8)
                f[:, :, 1] = 150                       # green
                return True, f

        class MaskBackend(FakeBackend):
            def process(self, frame, ts_ms):
                out = super().process(frame, ts_ms)
                m = np.zeros(frame.shape[:2], np.float32)
                m[100:400, 200:440] = 1.0
                self.last_masks = [m]
                return out

        cap = RealFrameCapture(clock, frames=20, real_delay=0.004)
        with tempfile.TemporaryDirectory() as d:
            model = os.path.join(d, "m.task")
            open(model, "w").close()
            sock_path = os.path.join(d, "s.sock")
            a = args_for(socket=sock_path, model=model)
            a.frames, a.frames_size = "160x120", (160, 120)
            th = threading.Thread(target=lambda: self._serve(a, cap, clock, MaskBackend()),
                                  daemon=True)
            th.start()
            deadline = time.monotonic() + 10
            while not os.path.exists(sock_path) and time.monotonic() < deadline:
                time.sleep(0.005)
            c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            c.connect(sock_path)
            bodies = read_raw_packets(c, 5)
            c.close()
            th.join(20)
        self.assertGreaterEqual(len(bodies), 5)
        for body in bodies:
            hdr, tids, (w, h, rf, mf, rgb, mask, rest) = split_v3(body)
            self.assertEqual((hdr[0], tids, w, h, rest), (ps.PROTOCOL_MAGIC_V3, [7], 160, 120, 0))
            m = np.frombuffer(mask, np.uint8).reshape(120, 160)
            self.assertEqual(m[60, 80], 1)          # inside the person
            self.assertEqual(m[5, 5], 0)            # background
            self.assertEqual(tuple(np.frombuffer(rgb, np.uint8)[:3]), (0, 150, 0))

    @staticmethod
    def _serve(a, cap, clock, backend):
        try:
            ps.run(a, cv2=_RealCv2WithCapture(cap), make_backend=lambda _a: (backend, 20, 1),
                   devices=FakeDevices({"/dev/video0": (True, "Fake")}),
                   clock=clock, sleep=clock.sleep)
        except ps.ServerExit:
            pass


def _landmarks(np, visible=(), size=(320, 240), **px):
    """BlazePose image landmarks as MediaPipeBackend.last_landmarks holds them:
    (33x2 normalized xy, 33 visibilities). `px` places landmark `iNN` at a
    pixel of `size`; the shoulders and hips default to a 60 px torso (the
    capsule scale)."""
    w, h = size
    xy = np.full((33, 2), 0.5, dtype=float)
    vis = np.zeros(33, dtype=float)
    base = {11: (176, 60), 12: (144, 60), 23: (170, 120), 24: (150, 120)}
    base.update({int(k[1:]): v for k, v in px.items()})
    for j, (x, y) in base.items():
        xy[j] = ((x + 0.5) / w, (y + 0.5) / h)
    for j in visible:
        vis[j] = 0.9
    return xy, vis


@unittest.skipUnless(_have_cv2_numpy(), "needs cv2 + numpy")
class MaskRefinerTest(unittest.TestCase):
    """PLAN P-20: the person mask steadied across frames (pose_server.MaskRefiner).
    Each part is tested alone (the others off), then the switch back."""

    W, H = 320, 240

    def setUp(self):
        import cv2
        import numpy as np
        self.cv2, self.np = cv2, np
        self.frame = np.zeros((self.H, self.W, 3), dtype=np.uint8)

    def soft(self, *boxes):
        """A soft mask: (x0, x1, y0, y1, value) boxes over 0."""
        m = self.np.zeros((self.H, self.W), self.np.float32)
        for x0, x1, y0, y1, v in boxes:
            m[y0:y1, x0:x1] = v
        return m

    def refiner(self, **on):
        opts = {"smooth": False, "hysteresis": False, "limbs": False, "tidy": False}
        opts.update(on)
        return ps.MaskRefiner(self.cv2, self.np, **opts)

    def raw(self, masks):
        _, mask, _, _ = ps.camera_block(self.frame, masks, (self.W, self.H), self.cv2, self.np)
        return self.np.frombuffer(mask, self.np.uint8).reshape(self.H, self.W)

    def test_hysteresis_a_pixel_enters_above_half_and_stays_down_to_the_stay_level(self):
        r = self.refiner(hysteresis=True)
        size = (self.W, self.H)
        first = r.ordinal([self.soft((10, 50, 20, 60, 0.9), (100, 140, 20, 60, 0.45))], size, [7])
        self.assertEqual((first[40, 30], first[40, 120]), (1, 0))      # 0.45 never entered
        second = r.ordinal([self.soft((10, 30, 20, 60, 0.45), (30, 50, 20, 60, 0.2),
                                      (100, 140, 20, 60, 0.45))], size, [7])
        self.assertEqual(second[40, 20], 1, "0.45 after 0.9: stays (over MASK_STAY)")
        self.assertEqual(second[40, 40], 0, "0.2 after 0.9: gone (under MASK_STAY)")
        self.assertEqual(second[40, 120], 0, "0.45 that never entered stays out")
        self.assertLess(ps.MASK_STAY, ps.MASK_ENTER)
        # ... and the raw mask drops the 0.45 pixel at once.
        self.assertEqual(self.raw([self.soft((10, 30, 20, 60, 0.45))])[40, 20], 0)

    def test_smoothing_steadies_a_noisy_edge_and_follows_a_real_change_at_once(self):
        r = self.refiner(smooth=True)
        size = (self.W, self.H)
        body = (100, 160, 40, 200, 0.9)
        states, raw_states = [], []
        for i in range(40):
            edge = (160, 164, 40, 200, 0.56 if i % 2 == 0 else 0.40)   # noise about the cut
            m = self.soft(body, edge)
            states.append(int(r.ordinal([m], size, [7])[100, 162]))
            raw_states.append(int(self.raw([m])[100, 162]))
        flips = lambda v: sum(a != b for a, b in zip(v[10:], v[11:]))
        self.assertEqual(flips(raw_states), 29, "the raw mask flickers every frame here")
        self.assertEqual(flips(states), 0, "the smoothed mask settles")
        # A limb arriving and leaving is a large change: followed in the same
        # frame, both ways (no lag, no trail).
        arrived = r.ordinal([self.soft(body, (200, 240, 90, 110, 0.95))], size, [7])
        self.assertEqual(arrived[100, 220], 1)
        left = r.ordinal([self.soft(body)], size, [7])
        self.assertEqual(left[100, 220], 0)

    def test_limbs_a_tracked_limb_the_mask_lost_is_filled_in(self):
        size = (self.W, self.H)
        torso = self.soft((130, 190, 50, 180, 0.9))
        # left arm out to the side: shoulder (190,72) -> elbow (230,100) -> wrist (270,100)
        arm = dict(i11=(189, 72), i13=(230, 100), i15=(270, 100))
        lm = _landmarks(self.np, visible=(11, 13, 15), **arm)
        got = self.refiner(limbs=True).ordinal([torso], size, [7], [lm])
        self.assertEqual((got[100, 270], got[100, 250], got[100, 230], got[86, 210]), (1, 1, 1, 1))
        self.assertEqual(got[60, 250], 0, "only the limb, not the space around it")
        self.assertEqual(got[100, 300], 0, "nothing past the wrist")
        width = int(got[:, 250].sum())
        self.assertTrue(4 <= width <= 12, f"forearm capsule {width} px wide at a 60 px torso")
        # without the part: no arm
        self.assertEqual(self.refiner().ordinal([torso], size, [7], [lm])[100, 250], 0)
        # a wrist the tracker does not see is not drawn to; the upper arm still is
        unseen = _landmarks(self.np, visible=(11, 13), **arm)
        got = self.refiner(limbs=True).ordinal([torso], size, [7], [unseen])
        self.assertEqual((got[100, 255], got[86, 210]), (0, 1))
        # no landmarks at all (an older backend): the mask, unchanged
        got = self.refiner(limbs=True).ordinal([torso], size, [7], None)
        self.assertTrue((got == self.raw([torso])).all())

    def test_limbs_a_limb_the_mask_has_is_left_alone(self):
        size = (self.W, self.H)
        # a thin arm the mask DOES have (5 px), landmarks along its middle
        m = self.soft((130, 190, 50, 180, 0.9), (190, 275, 98, 103, 0.9))
        lm = _landmarks(self.np, visible=(11, 13, 15), i11=(189, 100), i13=(230, 100), i15=(270, 100))
        got = self.refiner(limbs=True).ordinal([m], size, [7], [lm])
        self.assertTrue((got == self.raw([m])).all(), "a covered limb must not be thickened")
        # a wrist just off the mask's edge (inside MASK_LIMB_MARGIN) is covered too
        edge = _landmarks(self.np, visible=(11, 13, 15), i11=(189, 100), i13=(230, 100),
                          i15=(274 + ps.MASK_LIMB_MARGIN, 100))
        got = self.refiner(limbs=True).ordinal([m], size, [7], [edge])
        self.assertTrue((got == self.raw([m])).all())

    def test_tidy_drops_specks_and_closes_pinholes_but_keeps_real_pieces_and_real_holes(self):
        size = (self.W, self.H)
        m = self.soft((100, 160, 40, 160, 0.9),       # the body, 7200 px
                      (20, 23, 20, 23, 0.9),          # a 9 px speck
                      (200, 210, 100, 110, 0.9))      # a detached 100 px piece (over 1%)
        m[60, 130] = 0.0                              # a pinhole
        m[100:112, 124:136] = 0.0                     # a 12x12 hole (an arm akimbo)
        before = self.raw([m])
        self.assertEqual((before[21, 21], before[60, 130]), (1, 0))
        got = self.refiner(tidy=True).ordinal([m], size, [7])
        self.assertEqual(got[21, 21], 0, "the speck goes")
        self.assertEqual(got[60, 130], 1, "the pinhole closes")
        self.assertEqual(got[105, 205], 1, "a piece over MASK_SPECK_SHARE stays")
        self.assertEqual(got[106, 130], 0, "a real hole stays open")
        self.assertEqual(got[100, 110], 1)

    def test_state_follows_the_track_id_not_the_place_in_the_packet(self):
        r = self.refiner(hysteresis=True, smooth=True)
        size = (self.W, self.H)
        left, right = (20, 100, 40, 200), (200, 300, 40, 200)
        r.ordinal([self.soft(left + (0.9,)), self.soft(right + (0.9,))], size, [7, 9])
        # next frame the persons come in the other order, and 7 has faded to 0.4
        got = r.ordinal([self.soft(right + (0.9,)), self.soft(left + (0.4,))], size, [9, 7])
        self.assertEqual(got[100, 250], 1)
        self.assertEqual(got[100, 60], 2, "track 7 keeps its own history as the packet's 2nd person")

    def test_a_track_that_left_leaves_no_state_behind(self):
        r = self.refiner(hysteresis=True, smooth=True)
        size = (self.W, self.H)
        box = (20, 100, 40, 200)
        self.assertEqual(r.ordinal([self.soft(box + (0.9,))], size, [7])[100, 60], 1)
        self.assertEqual(int(r.ordinal([], size, []).max()), 0)
        back = r.ordinal([self.soft(box + (0.4,))], size, [7])
        self.assertEqual(back[100, 60], 0, "0.4 on a fresh track is under MASK_ENTER")

    def test_the_most_confident_person_still_wins_and_a_missing_mask_is_nobody(self):
        a = self.soft((0, 160, 0, 240, 0.9))
        b = self.soft((100, 320, 0, 240, 0.7), (100, 160, 0, 240, 0.95))
        got = ps.MaskRefiner(self.cv2, self.np).ordinal([a, b], (self.W, self.H), [7, 9])
        self.assertEqual((got[120, 10], got[120, 130], got[120, 300]), (1, 2, 2))
        # ... whichever comes first in the packet
        got = ps.MaskRefiner(self.cv2, self.np).ordinal([b, a], (self.W, self.H), [9, 7])
        self.assertEqual((got[120, 10], got[120, 130], got[120, 300]), (2, 1, 1))
        got = ps.MaskRefiner(self.cv2, self.np).ordinal([None, b], (self.W, self.H), [7, 9])
        self.assertNotIn(1, set(got.ravel().tolist()))

    def test_on_a_clean_mask_the_refined_block_is_the_raw_block(self):
        m = self.soft((100, 160, 40, 200, 1.0))
        m[100:120, 120:140] = 0.0
        refined = ps.camera_block(self.frame, [m], (self.W, self.H), self.cv2, self.np,
                                  ps.MaskRefiner(self.cv2, self.np), [7], None)
        raw = ps.camera_block(self.frame, [m], (self.W, self.H), self.cv2, self.np)
        self.assertEqual(refined, raw)


class MaskedBackend(FakeBackend):
    """One person whose soft mask is a body and a far speck."""

    def __init__(self, np):
        super().__init__()
        m = np.zeros((480, 640), np.float32)
        m[100:400, 250:390] = 0.9
        m[40:46, 40:46] = 0.9
        self.last_masks = [m]


class PixelCapture(FakeCapture):
    """FakeCapture whose frames are real arrays (camera_block scales them)."""

    def read(self):
        ok, frame = super().read()
        if ok:
            import numpy as np
            frame = np.full((self.size[1], self.size[0], 3), 90, dtype=np.uint8)
        return ok, frame


class RealCv2AroundFakeCapture(FakeCv2):
    """FakeCv2's capture, the real cv2 for everything else (resize, cvtColor...)."""

    def __getattr__(self, name):
        import cv2
        return getattr(cv2, name)


@unittest.skipUnless(_have_cv2_numpy(), "needs cv2 + numpy")
class MaskSwitchTest(unittest.TestCase):
    """--mask picks the mask the server SENDS (PLAN P-20): refined by default,
    raw = MediaPipe's mask cut at 0.5 as before."""

    def served_mask(self, *argv):
        import numpy as np
        a = ps.parse_args(["--frames", "320x240", *argv])
        a.camera = "/dev/video0"
        bodies = serve_and_read(a, PixelCapture(FakeClock(), frames=20, real_delay=0.002), 3,
                                backend=MaskedBackend(np), cv2_for=RealCv2AroundFakeCapture,
                                bodies=True)
        self.assertGreaterEqual(len(bodies), 1)
        _, tids, (w, h, _, mf, _, mask, rest) = split_v3(bodies[0])
        self.assertEqual((tids, w, h, mf, rest), ([7], 320, 240, ps.WIRE_MASK_ORDINAL, 0))
        return np.frombuffer(mask, np.uint8).reshape(h, w)

    def test_the_flag_parses_and_refined_is_the_default(self):
        self.assertEqual(ps.parse_args([]).mask, "refined")
        self.assertEqual(ps.parse_args(["--mask", "raw"]).mask, "raw")
        with self.assertRaises(SystemExit):
            ps.parse_args(["--mask", "soft"])

    def test_by_default_the_server_sends_the_refined_mask(self):
        m = self.served_mask()
        self.assertEqual(m[125, 160], 1)
        self.assertEqual(m[21, 21], 0, "the speck is dropped")
        self.assertEqual(set(m.ravel().tolist()), {0, 1}, "still an ordinal mask")

    def test_mask_raw_sends_the_mask_as_it_was(self):
        import cv2
        import numpy as np
        m = self.served_mask("--mask", "raw")
        self.assertEqual((m[125, 160], m[21, 21]), (1, 1))
        frame = np.full((480, 640, 3), 90, dtype=np.uint8)
        _, want, _, _ = ps.camera_block(frame, MaskedBackend(np).last_masks, (320, 240), cv2, np)
        self.assertEqual(m.tobytes(), want)


class _RefusingSocket:
    """A socket that refuses a send buffer above `limit`, as macOS does above
    kern.ipc.maxsockbuf (Linux clamps without an error)."""

    def __init__(self, limit):
        self.limit = limit
        self.asked = []
        self.size = 8192

    def setsockopt(self, level, name, value):
        assert (level, name) == (socket.SOL_SOCKET, socket.SO_SNDBUF)
        self.asked.append(value)
        if value > self.limit:
            raise OSError(55, "No buffer space available")
        self.size = value

    def getsockopt(self, level, name):
        assert (level, name) == (socket.SOL_SOCKET, socket.SO_SNDBUF)
        return self.size


class SendBufferTest(unittest.TestCase):
    """The client socket's send buffer holds a whole packet.

    macOS gives an AF_UNIX stream socket 8 KB. The Outbox drops a new packet
    while one is in flight, so a Mac that tracked two dancers at 28 fps
    delivered 2-3 poses a second to the game (sent=9 dropped=140 in 5 s)."""

    PACKET = b"p" * (100 << 10)     # smaller than a real packet; enough for the 8 KB case

    def small_pair(self):
        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        a.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 8192)     # the macOS default
        a.setblocking(False)
        return a, b

    def test_a_small_buffer_leaves_a_packet_in_flight_and_drops_the_next(self):
        # The control: without the widening this is what a Mac did.
        a, _b = self.small_pair()
        box = ps.Outbox(a)
        self.assertTrue(box.offer(self.PACKET))
        self.assertTrue(box.pending, "an 8 KB buffer took a whole 100 KB packet")
        self.assertFalse(box.offer(self.PACKET))
        self.assertEqual((box.sent_packets, box.dropped_packets), (1, 1))

    def test_a_widened_buffer_takes_whole_packets_while_the_reader_is_idle(self):
        a, _b = self.small_pair()
        size = ps.widen_send_buffer(a)
        self.assertGreaterEqual(size, 2 * len(self.PACKET))
        box = ps.Outbox(a)
        self.assertTrue(box.offer(self.PACKET))
        self.assertEqual(box.pending, b"")
        self.assertTrue(box.offer(self.PACKET))
        self.assertEqual((box.sent_packets, box.dropped_packets), (2, 0))

    def test_a_refused_size_is_halved_until_one_is_taken(self):
        sock = _RefusingSocket(limit=1 << 20)
        self.assertEqual(ps.widen_send_buffer(sock), 1 << 20)
        self.assertEqual(sock.asked, [4 << 20, 2 << 20, 1 << 20])

    def test_a_socket_that_refuses_every_size_keeps_its_own(self):
        sock = _RefusingSocket(limit=0)
        self.assertEqual(ps.widen_send_buffer(sock), 8192)
        self.assertEqual(sock.asked[-1], 64 << 10)      # stopped at the floor, did not loop

    def test_the_server_widens_the_socket_of_the_client_it_accepts(self):
        clock = FakeClock()
        cap = FakeCapture(clock, frames=120, size=(640, 480), latency=0.03, real_delay=0.004)
        widened = []
        real = ps.widen_send_buffer

        def recording(sock, *a, **kw):
            size = real(sock, *a, **kw)
            widened.append((sock.family, size))
            return size

        ps.widen_send_buffer = recording
        self.addCleanup(setattr, ps, "widen_send_buffer", real)
        with tempfile.TemporaryDirectory() as d:
            model = os.path.join(d, "m.task")
            open(model, "w").close()
            sock_path = os.path.join(d, "s.sock")
            a = args_for(socket=sock_path, model=model)

            def serve():
                try:
                    ps.run(a, cv2=FakeCv2(cap), make_backend=lambda _a: (FakeBackend(), 20, 1),
                           clock=clock, sleep=clock.sleep,
                           devices=FakeDevices({"/dev/video0": (True, "Fake")}))
                except ps.ServerExit:
                    pass

            th = threading.Thread(target=serve, daemon=True)
            th.start()
            deadline = time.monotonic() + 10
            while not os.path.exists(sock_path) and time.monotonic() < deadline:
                time.sleep(0.005)
            c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            c.connect(sock_path)
            read_packets(c, 5)
            th.join(20)
            c.close()
        self.assertFalse(th.is_alive())
        self.assertEqual(len(widened), 1, "the accepted client's send buffer was not widened")
        self.assertEqual(widened[0][0], socket.AF_UNIX)
        self.assertGreaterEqual(widened[0][1], 200 << 10)


class _RealCv2WithCapture:
    """Real cv2 (resize / cvtColor for the camera block) with a fake camera."""

    def __init__(self, capture):
        import cv2
        self._cv2 = cv2
        self._capture = capture

    def VideoCapture(self, source, *api):
        return self._capture

    def __getattr__(self, name):
        return getattr(self._cv2, name)


@unittest.skipUnless(sys.platform.startswith("linux"), "camera index probing is Linux-specific")
class RealScriptTest(unittest.TestCase):
    """The actual script, as the game spawns it, on a camera that cannot exist."""

    def run_server(self, *extra):
        with tempfile.TemporaryDirectory() as d:
            model = os.path.join(d, "m.task")
            open(model, "w").close()
            argv = [sys.executable, SERVER, "--socket", os.path.join(d, "s.sock"),
                    "--model", model] + list(extra)
            t0 = time.monotonic()
            p = subprocess.run(argv, capture_output=True, text=True, timeout=60)
            return p, time.monotonic() - t0

    def test_missing_model_is_exit_5_before_anything_else(self):
        p, secs = self.run_server("--model", "/nonexistent/model.task")
        self.assertEqual(p.returncode, ps.EXIT_NO_MODEL, p.stderr[-500:])
        self.assertIn("POSE_SERVER_ERROR exit=5", p.stderr)

    def test_no_camera_is_exit_3_fast(self):
        try:
            import cv2  # noqa: F401
        except ImportError:
            self.skipTest("cv2 not installed for this python")
        # A path, not an index: an index whose node is missing now falls
        # back to the auto scan, which finds a real camera on a box that has one.
        p, secs = self.run_server("--camera", "/dev/video-np-pose-no-such-node")
        self.assertEqual(p.returncode, ps.EXIT_NO_CAMERA, p.stderr[-800:])
        self.assertIn("POSE_SERVER_ERROR exit=3", p.stderr)
        self.assertLess(secs, ps.FIRST_FRAME_TIMEOUT_S + 3.0)


class NoAudioImportTest(unittest.TestCase):
    """mediapipe 1.0.0 imports sounddevice eagerly; on a PipeWire + rtkit box
    that made Python's main thread SCHED_FIFO under an RLIMIT_RTTIME budget,
    and the kernel SIGKILLed the server during the model load (the GPD
    playtest box, exit 137, every run). MediaPipeBackend must import
    mediapipe without the sound system (pose_mediapipe.block_audio_import)."""

    PROBE = (
        "import sys; sys.path.insert(0, %r)\n"
        "import pose_mediapipe as pm\n"
        "%s\n"
        "try:\n"
        "    pm.MediaPipeBackend('/nonexistent/model.task')\n"
        "except Exception:\n"
        "    pass\n"
        "import mediapipe\n"
        "print('SD', type(sys.modules.get('sounddevice')).__name__)\n")

    def probe(self, sabotage=""):
        code = self.PROBE % (os.path.join(REPO, "native", "scripts"), sabotage)
        p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
        line = [l for l in p.stdout.splitlines() if l.startswith("SD ")]
        self.assertTrue(line, p.stderr[-800:])
        return line[0].split()[1]

    def test_constructing_the_backend_does_not_import_sounddevice(self):
        try:
            import importlib.util
            if importlib.util.find_spec("mediapipe") is None:
                self.skipTest("mediapipe not installed for this python")
            have_sd = importlib.util.find_spec("sounddevice") is not None
        except ImportError:
            self.skipTest("mediapipe not importable")
        self.assertEqual(self.probe(), "NoneType")   # blocked, never loaded
        if have_sd:
            # Control: with the guard disabled the same probe loads it, so the
            # assertion above is not vacuous on this python.
            self.assertEqual(self.probe("pm.block_audio_import = lambda: None"), "module")


class _FakeResult:
    def __init__(self, n, who):
        self.pose_landmarks = [[who]] * n


class _FakeLandmarker:
    """A PoseLandmarker that sees `scene(ts_ms)` people, never more than its
    num_poses, and records which thread called it and when."""

    def __init__(self, num_poses, scene, log, busy):
        self.num_poses, self.scene, self.log, self.busy = num_poses, scene, log, busy
        self.ts = []
        self.closed = False

    def detect_for_video(self, image, ts_ms):
        key = id(self)
        if key in self.busy:
            raise AssertionError("one landmarker used from two threads at once")
        self.busy.add(key)
        try:
            time.sleep(0.001)
            if self.ts and ts_ms <= self.ts[-1]:
                raise AssertionError(f"VIDEO timestamps must increase: {self.ts[-1]} then {ts_ms}")
            self.ts.append(ts_ms)
            self.log.append((self.num_poses, threading.current_thread().name, ts_ms, image))
            return _FakeResult(min(self.num_poses, self.scene(ts_ms)), self.num_poses)
        finally:
            self.busy.discard(key)

    def close(self):
        self.closed = True


class SecondPersonProbeTest(unittest.TestCase):
    """pose_server.py --probe-second-person (PLAN L-3): num_poses 1 on every
    frame while one person is seen, a num_poses-2 probe off the main thread
    every interval, num_poses 2 on every frame while two are seen."""

    def setUp(self):
        try:
            import numpy  # noqa: F401  (pose_mediapipe imports it)
        except ImportError:
            self.skipTest("numpy not installed")
        from pose_mediapipe import SecondPersonProbe
        self.SecondPersonProbe = SecondPersonProbe

    def run_scene(self, scene, frames=300, period_ms=33, interval_s=0.5, hold_s=1.0):
        log, busy = [], set()
        made = {}

        def make(n):
            made[n] = _FakeLandmarker(n, scene, log, busy)
            return made[n]
        p = self.SecondPersonProbe(make, 2, interval_s=interval_s, hold_s=hold_s)
        out = []
        for i in range(frames):
            ts = i * period_ms
            res = p.detect_for_video(("frame", ts), ts, make_copy=lambda ts=ts: ("copy", ts))
            out.append((ts, res.pose_landmarks[0][0] if res.pose_landmarks else None,
                        len(res.pose_landmarks)))
            if p._probe is not None:        # let the fake probe finish: deterministic
                p._probe.exception(timeout=5)
        p.close()
        self.assertTrue(made[1].closed and made[2].closed)
        return p, out, log

    def test_one_dancer_is_tracked_by_num_poses_1_and_probed_off_thread(self):
        p, out, log = self.run_scene(lambda ts: 1)
        self.assertTrue(all(who == 1 for _, who, _ in out), "a frame came from the 2-pose landmarker")
        main = threading.current_thread().name
        multi_calls = [c for c in log if c[0] == 2]
        self.assertTrue(multi_calls)
        self.assertTrue(all(thread != main for _, thread, _, _ in multi_calls),
                        "the probe ran on the main thread")
        self.assertTrue(all(img[0] == "copy" for *_, img in multi_calls),
                        "the probe was handed the main thread's image, not a copy")
        # a probe on the first frame >= 0.5 s after the last: every 16th
        # 33 ms frame, frames 0, 16, ..., 288 -> 19
        self.assertEqual(p.probes, 19)
        steps = [b[2] - a[2] for a, b in zip(multi_calls, multi_calls[1:])]
        self.assertTrue(all(s >= 500 for s in steps), steps)

    def test_a_second_dancer_switches_to_num_poses_2_within_one_interval(self):
        join = 3000
        _, out, _ = self.run_scene(lambda ts: 2 if ts >= join else 1)
        first_two = next(ts for ts, _, n in out if n >= 2)
        self.assertGreaterEqual(first_two, join)
        self.assertLessEqual(first_two - join, 500 + 2 * 33)
        after = [(who, n) for ts, who, n in out if ts > first_two]
        self.assertTrue(all(who == 2 and n == 2 for who, n in after))

    def test_back_to_num_poses_1_after_hold_when_the_second_dancer_leaves(self):
        p, out, _ = self.run_scene(lambda ts: 2 if 1000 <= ts < 4000 else 1)
        whos = {ts: who for ts, who, _ in out}
        self.assertEqual(whos[3960], 2)                # still two
        self.assertEqual(whos[4950], 2)                # one, but within hold_s
        self.assertTrue(all(whos[ts] == 1 for ts in whos if ts >= 5100), "never went back")
        self.assertEqual(p.switches, 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
