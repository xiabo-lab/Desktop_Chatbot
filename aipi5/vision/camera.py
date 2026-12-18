"""The Logitech BRIO 4K, opened once and shared by both readers.

The camera allows exactly one owner, the same way the microphone does. Two
things in this assistant want frames from it — the person detector, twice a
second forever, and the vision question, once when somebody asks — and if each
opened its own handle on `/dev/video0` the second would fail with a device-busy
error at the moment a person spoke to it. So there is one `Camera`, one V4L2
handle inside it, and a lock. That is the whole reason the class exists rather
than a pair of functions.

**This is a USB camera now, not the CSI one.** The Camera Module 3 was replaced
with a USB Logitech Brio, and the difference is not only which library opens it:

* *No two streams.* picamera2 could be configured with a `main` still stream
  and a `lores` detection stream that libcamera produced from one sensor read,
  so the detector cost no extra capture. UVC gives one stream at one size.
  There is one frame here and both readers get it — the detector resizes it to
  its model's input anyway (`person_detection._resize`), so the second stream
  was never buying it anything except pixels it immediately threw away.
* *Frames queue up.* picamera2 handed back the current frame. V4L2 hands back
  the *oldest* buffer the driver has filled, and at 30 fps against a detector
  that looks twice a second that is a frame from up to a tenth of a second ago
  — or several seconds ago, if the queue is deep and nobody drains it. See
  `_read` for what is done about it, because "the camera saw a person" arriving
  four seconds late is a screensaver that lifts after somebody has left.
* *It is MJPEG off the wire and JPEG onto the disk*, with a decode in between
  that the CSI path did not have. Cheap on a Pi 5 at two frames a second, and
  the reason OpenCV is now a dependency where picamera2 was.

**A missing or broken camera is a degraded assistant, never a dead one.**
Section 37 requires that camera failure does not kill the assistant, so every
method here answers with `None` and a log line. `available()` is what the tools
ask before offering to look at anything.
"""

from __future__ import annotations

import base64
import logging
import subprocess
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

# Where V4L2 devices appear, and where their human-readable names do. Both are
# Linux-only and neither is touched off the Pi — `_candidates` degrades to the
# configured device, which is how these modules stay importable on the
# development machine the tests run on.
DEV = Path("/dev")
SYSFS = Path("/sys/class/video4linux")

# How many buffers to grab before decoding one, when the driver will not say
# how deep its queue is. Four is what OpenCV's V4L2 backend allocates by
# default; `_read` prefers the number the device actually reports.
DEFAULT_DRAIN = 5

# Bounds on that number. The floor is 2 because one grab can only ever return
# the buffer that was already sitting there — see `_read`. The ceiling is a
# guard against a driver reporting something absurd and turning every capture
# into a multi-second wait.
MIN_DRAIN, MAX_DRAIN = 2, 8

# How long the whole device search may take before the assistant gives up and
# starts without a camera. See `open()`: this is a bound on how long a missing
# camera can keep the microphone from coming up, not a target. The first
# candidate is always tried in full, however long it takes, because a bound
# that can refuse the likeliest camera is worse than no bound.
SEARCH_BUDGET_S = 12.0

# What the camera page's live preview is sent. Smaller and cheaper than a
# still on purpose — it is drawn at roughly half a 1280 px panel and replaced
# several times a second, so pixels beyond this are encode time spent on a
# frame nobody will look at for more than a fraction of a second.
PREVIEW_WIDTH = 640

# How long to keep trying to take the camera back after a video call, and how
# often. Both measured against the thing that actually happens: the browser is
# still holding the node when the call ends, and lets go a moment later.
#
# The window is generous because the cost of giving up too early is the whole
# session — no person detection, no screensaver, no camera page — while the
# cost of trying for another minute is one `open()` every two seconds against a
# device that is nearly always there. Bounded rather than endless so an
# unplugged camera produces one error and not a warning every two seconds until
# somebody notices.
RECLAIM_WINDOW_S = 60.0
RECLAIM_RETRY_S = 2.0

# A camera that was unplugged is looked for forever, because it comes back when
# somebody plugs it in and that may be tomorrow — the alternative is a cable
# reseated in the morning needing a service restart nobody knows to do. What is
# bounded is the noise: the fast cadence above for the first minute, then this.
LOST_PATIENCE_S = 60.0
LOST_SLOW_RETRY_S = 30.0
PREVIEW_QUALITY = 70


def _device_path(device: str) -> str:
    """Turn OpenCV's accepted bare index into a path `v4l2-ctl` accepts."""
    value = str(device).strip()
    return f"/dev/video{value}" if value.isdigit() else value


def _set_dynamic_framerate(device: str, enabled: bool) -> bool:
    """Best-effort UVC exposure policy for the current camera owner.

    The BRIO 4K advertises 720p90 while its dynamic-frame-rate control can
    silently lengthen exposure and deliver far less. On the installed camera
    that was about 38 fps in room light. Games disable the control so the
    sensor holds the requested cadence; the assistant enables it again for
    better low-light stills. Cameras without this UVC control simply ignore
    the optimisation and continue with their negotiated fallback mode.
    """
    node = _device_path(device)
    if not node:
        return False
    value = 1 if enabled else 0
    try:
        result = subprocess.run(
            ["v4l2-ctl", "-d", node,
             f"--set-ctrl=exposure_dynamic_framerate={value}"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log.debug("could not set dynamic frame rate on %s: %s", node, exc)
        return False
    if result.returncode:
        detail = (result.stderr or result.stdout or "unsupported").strip()
        log.debug("dynamic frame rate is unavailable on %s: %s", node, detail)
        return False
    return True


def _negotiated_fps(capture, cv2) -> float:
    """The driver's accepted cadence, or 0 when the backend cannot report it."""
    try:
        value = float(capture.get(cv2.CAP_PROP_FPS))
    except (AttributeError, TypeError, ValueError):
        return 0.0
    return value if value > 0 else 0.0


def _negotiated_fourcc(capture, cv2) -> str:
    """The driver's accepted fourcc as readable text."""
    try:
        value = int(capture.get(cv2.CAP_PROP_FOURCC))
    except (AttributeError, TypeError, ValueError):
        return ""
    text = "".join(chr((value >> (8 * index)) & 0xff) for index in range(4))
    return text.strip("\x00 ")


@dataclass(frozen=True)
class Capture:
    """One still, on disk and ready to send."""

    path: Path
    taken_at: float
    width: int
    height: int

    def as_data_url(self) -> str | None:
        """The image as a `data:` URL, which is how the vision API takes it.

        Read at send time rather than held in memory from capture, because the
        gap between the two is a network request and holding a megabyte of JPEG
        across it buys nothing.
        """
        try:
            encoded = base64.b64encode(self.path.read_bytes()).decode("ascii")
        except OSError as exc:
            log.warning("could not read the capture at %s: %s", self.path, exc)
            return None
        return f"data:image/jpeg;base64,{encoded}"


def _attribute(node: Path, name: str) -> str:
    """One sysfs attribute of a video node, or "" if it is not readable."""
    try:
        return (SYSFS / node.name / name).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _sysfs_name(node: Path) -> str:
    """What the kernel calls this video node, e.g. "Logitech BRIO"."""
    return _attribute(node, "name")


def _driver(node: Path) -> str:
    """Which kernel driver owns it — "uvcvideo" for any USB webcam."""
    try:
        return (SYSFS / node.name / "device" / "driver").resolve().name
    except OSError:
        return ""


def _rank(node: Path, hint: str) -> tuple:
    """Sort key: the likeliest camera first.

    Three fields, in the order they are trusted. The driver comes first because
    it is the only one of the three that is a fact about what the node *is*;
    the name is a product string, and the index is a convention.
    """
    return (
        # `uvcvideo` is every USB webcam and nothing else on this Pi, where the
        # other eighteen nodes belong to the ISP and the HEVC decoder.
        0 if _driver(node) == "uvcvideo" else 1,
        # Then the configured product name, which is what tells two webcams
        # apart once somebody plugs in a second one.
        0 if hint and hint in _sysfs_name(node).lower() else 1,
        # Then the node's own index within its device. The BRIO 4K uses 0 for
        # colour capture, 1 for its metadata, 2 for IR, and 3 for IR metadata.
        _to_int(_attribute(node, "index"), 99),
        _to_int(node.name[len("video"):], 999),
    )


def _to_int(value: str, fallback: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def _candidates(cfg) -> list[str]:
    """Which device nodes to try, best first.

    A configured `device` is taken literally and is the only thing tried — a
    deployment that names a node and then silently gets a different camera is
    the failure that is discovered from a description of the wrong room.

    Otherwise the nodes are ranked, because `/dev/video0` is not an identity.
    The BRIO 4K exposes colour capture, infrared capture, and two metadata
    nodes under the same product name. Only UVC interface index 0 is an
    automatic colour-camera candidate. The other Pi video nodes belong to the
    ISP and decoders and cannot produce a camera frame. Node numbers move with
    what else was plugged in at boot, so this uses driver, product name, and
    UVC interface index rather than trusting the number.

    The ISP and decoder nodes are then dropped rather than merely ranked last,
    and that is a measurement rather than a preference: refusing a node that is
    not a camera costs about two seconds, this runs before the microphone is
    up, and eighteen of them came to 81 s of an assistant that could not hear.
    Nothing is lost by dropping them, because a memory-to-memory ISP node
    cannot produce a camera frame however long it is asked.

    A node is worth trying if it is a UVC device's primary interface (index 0),
    or if it is on another driver and its name matches the hint. A missing
    sysfs index is accepted for compatibility. An explicit `device` above is
    still never second-guessed, including if somebody intentionally names IR.
    None of these tests opens the device.
    """
    wanted = str(cfg.device or "").strip()
    if wanted and wanted.lower() != "auto":
        return [wanted]

    try:
        nodes = list(DEV.glob("video*"))
    except OSError as exc:
        log.warning("cannot enumerate video devices: %s", exc)
        return []

    hint = str(cfg.name_hint or "").strip().lower()
    worth_trying = []
    for node in nodes:
        driver = _driver(node)
        index = _attribute(node, "index")
        if driver == "uvcvideo":
            if index in ("", "0"):
                worth_trying.append(node)
        elif hint and hint in _sysfs_name(node).lower():
            worth_trying.append(node)
    if not worth_trying:
        # The whole list, because this is the message somebody debugs from and
        # the answer is usually either a USB cable or a `name_hint` that no
        # longer matches something in it.
        log.warning("no USB camera among %d video nodes: %s", len(nodes),
                    ", ".join(f"{n.name} ({_sysfs_name(n) or 'unnamed'})"
                              for n in sorted(nodes)) or "none")
        return []

    worth_trying.sort(key=lambda node: _rank(node, hint))
    if hint and not any(hint in _sysfs_name(n).lower() for n in worth_trying):
        log.info("no camera is named %r; trying %d USB video node(s)",
                 cfg.name_hint, len(worth_trying))
    return [str(n) for n in worth_trying]


class Camera:
    """One UVC camera, or a clear explanation of why not."""

    def __init__(self, cfg):
        self.cfg = cfg
        self._capture = None
        self._lock = threading.Lock()
        self._error: str | None = None
        self._started = False
        self._device = ""
        self._name = ""
        self._size = (cfg.capture_width, cfg.capture_height)
        self._fps = 0.0
        self._format = ""
        self._drain = DEFAULT_DRAIN
        #: Who currently has the device instead of us, or "". While this is
        #: set, `open()` refuses — see `lend`.
        self._lent = ""
        #: Why the device was let go on purpose, or "". Unlike `_lent` this does
        #: *not* refuse a reopen: it means "nothing needs this right now", and
        #: the next reader takes it back automatically. See `sleep`.
        self._asleep = ""
        #: Who we are trying to take it back from, or "". See `reclaim`.
        self._reclaiming = ""
        self._reclaim_until = 0.0
        self._last_attempt = 0.0
        #: When the device went away mid-run, or 0. See `_mark_lost`.
        self._lost_since = 0.0
        #: The most recent still, or None. Held so the screen can show the
        #: picture the description was made from — `_prune` keeps the last ten
        #: files on tmpfs, but only this one is the one that was just asked
        #: about, and the page must not have to guess which by filename.
        self._last_capture: Capture | None = None
        #: **On demand: the camera is closed whenever nothing is reading it.**
        #: Every reader below opens it if it has to, and `release_if_unused`,
        #: called once a second by housekeeping, closes it again
        #: `idle_close_seconds` after the last read finished. A camera with its
        #: light on and nobody looking through it is what this is for.
        #:
        #: `getattr` because tests build this from bare namespaces as well as
        #: from `CameraConfig`; one without the field keeps the old behaviour.
        self._on_demand = bool(getattr(cfg, "on_demand", False))
        self._idle_close_s = float(getattr(cfg, "idle_close_seconds", 10.0))
        #: Readers in flight and when the last one finished. Guarded by
        #: `_use_lock` and never by `_lock`, so the idle closer can see a reader
        #: that has announced itself but not yet reached the camera lock —
        #: without that, a read starting on the very tick the closer fires
        #: would find the handle gone and return nothing.
        self._use_lock = threading.Lock()
        self._users = 0
        self._last_used = time.monotonic()

        if not cfg.enabled:
            self._error = "disabled in the configuration"
            log.info("camera disabled")
            return

        try:
            cfg.scratch.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            # /dev/shm not being writable is worth knowing about here rather
            # than on the first capture, but it is not fatal on its own — the
            # detector never writes a file.
            log.warning("cannot create the capture directory %s: %s", cfg.scratch, exc)

    def open(self) -> bool:
        """Start the camera. True if there is one running afterwards.

        Called once at startup so a missing camera is a line in the boot log
        beside the other subsystem checks, rather than something discovered
        when a person asks a question and gets an apology.
        """
        if not self.cfg.enabled:
            return False
        with self._lock:
            if self._started:
                return True
            # Lent out. The person detector polls twice a second and would
            # otherwise race Chromium for the node all through a call — winning
            # occasionally, which is worse than losing, because it takes the
            # picture away from the person on the other end.
            if self._lent:
                return False
            try:
                import cv2
            except ImportError as exc:
                self._error = f"OpenCV is not installed ({exc})"
                log.warning("camera unavailable: %s", self._error)
                return False

            candidates = _candidates(self.cfg)
            if not candidates:
                self._error = "no USB camera found — check the cable"
                log.warning("camera unavailable: %s", self._error)
                return False

            # This runs on the startup path, before the microphone is up, so an
            # unbounded search is an assistant that cannot hear for as long as
            # the search takes. Refusing one node costs seconds; before
            # `_candidates` learned to drop the ISP, refusing this Pi's twenty
            # of them measured at 81 s with the camera merely busy. A camera
            # that is missing is a degraded assistant, and it must not also be
            # a minute of deafness. This is the backstop behind that filter,
            # for the deployment with several cameras attached.
            deadline = time.monotonic() + SEARCH_BUDGET_S
            tried = 0
            for device in candidates:
                if tried and time.monotonic() > deadline:
                    log.warning("giving up the camera search after %.0f s and "
                                "%d of %d nodes", SEARCH_BUDGET_S, tried,
                                len(candidates))
                    break
                tried += 1
                capture = self._try_open(cv2, device)
                if capture is not None:
                    self._capture = capture
                    self._started = True
                    self._error = None
                    # Whatever the reason it was let go, it is open now. Clearing
                    # it here rather than in `wake` covers every other way back
                    # in — a reclaim after a call, a replug — so the two flags
                    # can never disagree about whether there is a handle.
                    self._asleep = ""
                    # Found again, whichever path got here. See `_mark_lost`:
                    # on demand, the next reader is what looks for a camera
                    # that went away, not a retry loop.
                    self._lost_since = 0.0
                    # The idle clock starts now, so a camera opened by somebody
                    # who then reads nothing — the boot check — still closes.
                    self._last_used = time.monotonic()
                    self._device = device
                    self._name = _sysfs_name(Path(device)) or "USB camera"
                    cadence = f"{self._fps:g} fps" if self._fps else "unknown fps"
                    log.info("camera ready: %s on %s at %dx%d %s, %s, "
                             "%d grabs a frame", self._name, device,
                             *self._size, self._format or "unknown format",
                             cadence, self._drain)
                    return True

            # Named, not listed. This goes across the top of a 1280 px screen
            # beside the weather, and the first candidate is the one somebody
            # needs anyway — the ranking already decided it was the likeliest
            # camera on the device.
            self._error = (f"no camera on {candidates[0]}"
                           + (f" or {tried - 1} other node(s)" if tried > 1 else ""))
            log.warning("camera would not start: %s", self._error)
            return False

    def _try_open(self, cv2, device: str):
        """Open one node, configure it, and prove it produces frames.

        Proof matters and a successful `isOpened()` is not it. The Brio's
        metadata node opens perfectly and never yields an image, and so does a
        capture node already held by something else on some driver versions —
        both would leave the assistant reporting a working camera and
        describing nothing. A decoded frame is the only answer that cannot be
        wrong.
        """
        try:
            index = int(device)
        except ValueError:
            index = None

        try:
            # Presence detection and vision stills favour exposure quality.
            # CameraLease changes this to fixed cadence for 90 fps gameplay,
            # and reclaiming the camera restores it here.
            _set_dynamic_framerate(device, True)
            # CAP_V4L2 explicitly rather than CAP_ANY. Every property set below
            # — the fourcc, the buffer count, the frame size — is honoured by
            # the V4L2 backend and silently ignored by the GStreamer one, which
            # CAP_ANY may pick instead depending on how this OpenCV was built.
            # Asking by name means a wrong pixel format is an error at open
            # time rather than a camera that works and is inexplicably 640x480.
            capture = cv2.VideoCapture(index if index is not None else device,
                                       cv2.CAP_V4L2)
            if not capture.isOpened():
                capture.release()
                return None

            # MJPEG before the size, and this order is not a style choice: the
            # driver's list of sizes depends on the pixel format, so asking for
            # 1280x720 while still in YUYV gets it clamped to whatever the
            # uncompressed mode can do over USB 2.0 bandwidth.
            capture.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
            capture.set(cv2.CAP_PROP_FRAME_WIDTH, self.cfg.capture_width)
            capture.set(cv2.CAP_PROP_FRAME_HEIGHT, self.cfg.capture_height)
            capture.set(cv2.CAP_PROP_FPS, self.cfg.fps)
            # One buffer, so there is as little as possible standing between a
            # read and the sensor. It is a request the backend and the driver
            # are both free to round back up, which is why the answer is read
            # back rather than assumed — see `_read` for what it is used for.
            capture.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            self._drain = self._drain_for(capture.get(cv2.CAP_PROP_BUFFERSIZE))
            self._fps = _negotiated_fps(capture, cv2)
            self._format = _negotiated_fourcc(capture, cv2)

            frame = self._warm_up(capture)
            if frame is None:
                capture.release()
                return None
        except Exception as exc:  # noqa: BLE001
            # OpenCV raises cv2.error, which is a subclass of Exception and
            # nothing more specific worth catching, and a missing device can
            # also surface as a plain RuntimeError from the backend.
            log.debug("%s did not open: %s", device, exc)
            return None

        height, width = frame.shape[:2]
        self._size = (width, height)
        if (width, height) != (self.cfg.capture_width, self.cfg.capture_height):
            # Not fatal. The Brio offers 1280x720; a camera that does not gets
            # described at whatever it does offer, and `Capture` carries the
            # real numbers rather than the configured ones.
            log.warning("asked %s for %dx%d and got %dx%d",
                        device, self.cfg.capture_width, self.cfg.capture_height,
                        width, height)
        return capture

    @staticmethod
    def _drain_for(buffersize) -> int:
        """How many grabs empty the queue and then fetch a live frame.

        The device's own answer plus one. A driver that honours a single buffer
        needs two grabs — one to throw the waiting frame away and one that
        blocks until the sensor produces a new one — where the four-deep
        default needs five. Getting this from the device rather than assuming
        the default is worth about 140 ms a capture on this camera, which is
        most of what a person waits for after "what do you see".
        """
        try:
            depth = int(buffersize)
        except (TypeError, ValueError):
            depth = 0
        if depth < 1:
            # 0 or a negative is "this backend does not implement the property",
            # not "there is no queue".
            return DEFAULT_DRAIN
        return max(MIN_DRAIN, min(MAX_DRAIN, depth + 1))

    def _warm_up(self, capture):
        """Read frames until auto-exposure has settled. The last one, or None.

        Auto exposure and auto white balance need a moment of real frames
        before they converge, and the first capture after a cold start is
        otherwise dark. On the CSI camera this was a sleep; on a UVC one it has
        to be actual reads, because the sensor is not streaming at all until
        somebody dequeues a buffer — a sleep here would warm up nothing and the
        first frame would be as dark as it ever was.

        Doubles as the proof that this node is a camera, which is why it
        returns the frame rather than a bool.
        """
        deadline = time.monotonic() + self.cfg.warmup_ms / 1000
        frame = None
        while True:
            ok, latest = capture.read()
            if ok and latest is not None and getattr(latest, "size", 0):
                frame = latest
            elif frame is None:
                # The very first read failing is a node that is not a camera.
                # A later one failing is a dropped frame, which is normal on
                # USB and not a reason to give up on a device that has already
                # produced an image.
                return None
            if time.monotonic() >= deadline:
                return frame

    def available(self) -> bool:
        """Whether a reader can expect a frame: running, or asleep and able
        to reopen.

        Asleep counts. `capture_still` and the preview wake the camera
        themselves, and the callers that ask this first — the describe tool,
        the photo tool, the preview stream — used to refuse a sleeping camera
        with "not available" without ever trying it. On demand, the camera is
        asleep nearly all the time, so that refusal would have been the answer
        to every question.
        """
        return self._started or (bool(self._asleep) and self.cfg.enabled
                                 and not self._lent)

    @property
    def error(self) -> str | None:
        return self._error

    def _read(self):
        """A frame captured just now, decoded. Caller holds the lock.

        The drain is the whole of this function's reason to exist, and what it
        is draining is not what it first looks like. V4L2 is a queue and
        `read()` returns the oldest buffer the driver filled — but the useful
        part is *when* that buffer was filled. Both readers here arrive every
        500 ms at the soonest, so the driver fills its queue within a few frame
        periods of the last read and then drops frames until somebody comes
        back. Every buffer waiting in the queue was therefore captured just
        after the *previous* read, not just before this one: on a 500 ms
        cadence the plain read is around 450 ms stale, and no amount of
        draining to the end of the queue fixes it.

        What fixes it is draining the queue *empty* and then taking the next
        frame the sensor produces, which is the one grab in here that blocks.
        `_drain` is sized for exactly that: the queue depth the device reported,
        plus one. Grabbing without retrieving costs a dequeue and a requeue and
        no JPEG decode, so the stale ones are nearly free and the cost of the
        whole call is one frame period.

        Measured on the Brio: 5 ms of decode on top of a wait that is 35 ms in
        a lit room and about 70 ms in a dim one, where the camera's own
        auto-exposure has halved the frame rate.
        """
        capture = self._capture
        for _ in range(self._drain):
            if not capture.grab():
                # A camera unplugged mid-run fails here rather than raising.
                # Say so once, at the level that gets read, because every
                # symptom downstream of this is silence.
                self._mark_lost("it stopped delivering frames")
                return None
        ok, frame = capture.retrieve()
        if not ok or frame is None or not getattr(frame, "size", 0):
            log.warning("the camera returned an empty frame")
            return None
        return frame

    def _mark_lost(self, why: str) -> None:
        """The device went away mid-run. Caller holds the lock.

        Before this, a Brio unplugged while the assistant was running left it
        reporting `running=True` forever with a handle to a device that no
        longer existed — no frames, no error, and a settings page that said
        everything was fine. Replugging did not help either, because the
        by-name search only runs inside `open()` and nothing called it again.

        And the search is exactly what a replug needs: measured on the device,
        a Brio unbound and rebound came back as **/dev/video1 rather than
        /dev/video0**, because node numbers are handed out in order of arrival.
        The stable identity is the name, which is why `device: auto` matches on
        it — but a match that only happens once at startup is a match that
        cannot survive the cable being knocked out.
        """
        if not self._started:
            return
        log.warning("lost the camera: %s", why)
        capture, self._capture = self._capture, None
        self._started = False
        self._lost_since = time.monotonic()
        self._last_attempt = 0.0
        if self._on_demand:
            # Asleep rather than merely gone: the next reader runs the search
            # by name again, which is what finds a replugged Brio on its new
            # node. See `retry_reclaim`.
            self._asleep = f"lost ({why})"
        if capture is not None:
            try:
                capture.release()
            except Exception:
                log.debug("releasing the lost camera failed", exc_info=True)

    def capture_still(self) -> Capture | None:
        """A fresh frame, written to tmpfs as JPEG. See `_capture_still`."""
        with self._in_use():
            return self._capture_still()

    def _capture_still(self) -> Capture | None:
        """A fresh frame, written to tmpfs as JPEG.

        Always fresh. Section 19 is explicit that an old image must not be
        reused unless it was asked for, and the reason is that "what do you
        see" asked twice, five minutes apart, in a room where something has
        changed, has two different right answers.
        """
        # Before the lock, because `wake` takes it. Somebody asking what the
        # camera sees while the screen is asleep is exactly the case this is
        # for: the question is proof that the device is wanted.
        self.wake()
        with self._lock:
            if not self._started or self._capture is None:
                log.info("no camera to capture from (%s)", self._error or "not started")
                return None

            try:
                import cv2

                frame = self._read()
                if frame is None:
                    return None

                path = self.cfg.scratch / f"{time.strftime('%Y%m%d-%H%M%S')}.jpg"
                # Re-encoded rather than passed through, even though what came
                # off the camera was already JPEG: OpenCV decodes on retrieve
                # and does not hand back the compressed buffer. One extra
                # generation of JPEG loss at quality 80 is invisible to a model
                # being asked what room this is.
                written = cv2.imwrite(str(path), frame,
                                      [cv2.IMWRITE_JPEG_QUALITY, self.cfg.jpeg_quality])
                if not written:
                    log.warning("could not write the capture to %s", path)
                    return None
            except Exception as exc:  # noqa: BLE001
                log.warning("capture failed: %s", exc)
                return None

            height, width = frame.shape[:2]

        self._prune()
        log.info("captured %s (%dx%d)", path, width, height)
        still = Capture(path=path, taken_at=time.time(), width=width, height=height)
        # Recorded after `_prune`, so what is remembered is a file that
        # survived it. The screen reads this through `/api/camera/capture` —
        # the picture the assistant is about to describe belongs beside the
        # description, and there is nothing else that knows which of the ten
        # files on tmpfs that is.
        self._last_capture = still
        return still

    @property
    def last_capture(self) -> Capture | None:
        """The most recent still, or None if nothing has been captured yet.

        Not a copy and not a guarantee that the file is still there: `_prune`
        keeps ten and a long-running session eventually deletes this one. The
        reader is `aipi5/ui/server.py`, which answers 404 when the file has
        gone rather than pretending it has a picture.
        """
        return self._last_capture

    def frame(self):
        """The current frame as an RGB numpy array, or None. See `_frame`."""
        with self._in_use():
            return self._frame()

    def _frame(self):
        """The current frame as an RGB numpy array, or None.

        For the detector. RGB rather than the BGR OpenCV hands back, because
        that is what both detection models were trained on — picamera2's
        "RGB888" was BGR in memory, so the CSI path had this quietly backwards
        and nobody noticed.

        Nobody noticed because it very nearly does not matter: measured on this
        device, the same photo of a crowd scores 0.943 through the reversal and
        0.947 without it. The reversal is here because feeding a model the
        channel order it was trained on is free and being right for the right
        reason survives the next model swap, not because it rescued anything.

        Returned full size. The detector resizes to its model's input as its
        first step, so a downscale here would be a resample thrown away.
        """
        self.wake()
        with self._lock:
            if not self._started or self._capture is None:
                return None
            try:
                frame = self._read()
            except Exception as exc:  # noqa: BLE001
                log.debug("could not read a detection frame: %s", exc)
                return None
        if frame is None:
            return None
        return frame[:, :, ::-1]

    def preview_jpeg(self, max_width: int = PREVIEW_WIDTH) -> bytes | None:
        """One preview frame as JPEG bytes. See `_preview_jpeg`."""
        with self._in_use():
            return self._preview_jpeg(max_width)

    def _preview_jpeg(self, max_width: int = PREVIEW_WIDTH) -> bytes | None:
        """One frame as JPEG bytes, for the camera page's live preview.

        Separate from `capture_still` because nothing about it is a capture:
        no file, no prune, no record that it happened. It is the picture on the
        screen, thrown away as soon as it has been sent.

        Downscaled and encoded at a lower quality than a still, because it is
        being drawn at about half the panel's width and re-encoded several
        times a second. At 640 px this is ~25 KB a frame over loopback against
        ~58 KB for the still — the difference is the encode time, which is paid
        on the HTTP thread while the detector is waiting for the same lock.

        Note what this shares with everything else here: the one camera handle
        and the one lock. A preview is another reader, and the reason the
        stream is rate-limited in `aipi5/ui/server.py` rather than here is that
        the limit is a property of who is watching, not of the camera.
        """
        # Somebody is looking at the camera page, so the camera is wanted even
        # if the idle policy had let it go.
        self.wake()
        with self._lock:
            if not self._started or self._capture is None:
                return None
            try:
                import cv2

                frame = self._read()
                if frame is None:
                    return None
                height, width = frame.shape[:2]
                if width > max_width:
                    scale = max_width / width
                    frame = cv2.resize(frame, (max_width, int(height * scale)),
                                       interpolation=cv2.INTER_AREA)
                ok, buffer = cv2.imencode(
                    ".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, PREVIEW_QUALITY])
            except Exception as exc:  # noqa: BLE001
                log.debug("preview frame failed: %s", exc)
                return None
        return buffer.tobytes() if ok else None

    def _prune(self) -> None:
        """Keep the last few captures and delete the rest.

        These land in /dev/shm, which is RAM. A megabyte per question is
        nothing; a megabyte per question for six months is the whole machine.
        A handful is kept rather than none because when a description is wrong,
        the picture it was wrong about is the only way to find out why.
        """
        try:
            existing = sorted(self.cfg.scratch.glob("*.jpg"))
        except OSError:
            return
        for stale in existing[:-10]:
            try:
                stale.unlink()
            except OSError:
                log.debug("could not prune %s", stale)

    # ── lending the camera to something else ─────────────────────────
    #
    # A video call needs this exact device, and it is Chromium that needs it —
    # the media on both ends of a call is the browser's. A UVC node allows one
    # reader, so for as long as a call is up this process must not be it.
    #
    # `yield`-free and explicit rather than a context manager, because the two
    # ends are driven from different places: the release is requested by the
    # call page over the loopback API, and the reacquire happens when the call
    # state machine says the call is over — which may be because the *phone*
    # hung up, on a thread that knows nothing about whoever released it.

    # ── letting the device go while nothing needs it ─────────────────
    #
    # Lending above answers "somebody else must have this device". These two
    # answer a different question: "nobody needs it at all". A UVC camera that
    # is open is a camera being read — the detector polls it twice a second —
    # and on this device that is a USB transfer, a JPEG decode and an
    # accelerator inference every 500 ms, for a room with nobody in it.
    #
    # **The difference from `lend` is that a sleeping camera reopens itself.**
    # Lending refuses `open()` until the borrower gives it back, because opening
    # it would take a call's picture away. Nothing owns a sleeping camera, so
    # every reader below wakes it instead of failing — which is what keeps
    # "what do you see?" working while the screen is asleep, and keeps this from
    # becoming a flag that every caller has to remember to clear.

    @contextmanager
    def _in_use(self):
        """Mark one read in flight, so the idle closer leaves the camera open.

        Entered before `wake`, so a reader that arrives while the camera is
        being closed either stops the close or waits for it and reopens.
        """
        with self._use_lock:
            self._users += 1
        try:
            yield
        finally:
            with self._use_lock:
                self._users -= 1
                self._last_used = time.monotonic()

    def release_if_unused(self, now: float | None = None) -> bool:
        """On demand, close a camera nothing has read for a while.

        Called once a second by `core/housekeeping.py`. True when this call
        closed it. A no-op unless the configuration asked for an on-demand
        camera, and for a lent one — a call, a game or hand control has the
        device, and their own release is what gives it back.

        Closed as *asleep*, not merely closed: the next reader reopens it by
        itself, which is the whole contract — nothing that wants a picture has
        to know the camera was ever off.
        """
        if not self._on_demand or not self.cfg.enabled:
            return False
        now = time.monotonic() if now is None else now
        # Both locks, in this order, and readers never hold `_lock` while
        # taking `_use_lock`, so this cannot deadlock against them.
        with self._use_lock:
            if self._users or now - self._last_used < self._idle_close_s:
                return False
            with self._lock:
                if not self._started or self._lent or self._asleep:
                    return False
                why = f"nothing has read it for {self._idle_close_s:g}s"
                self._asleep = why
                capture, self._capture = self._capture, None
                self._started = False
        if capture is not None:
            try:
                capture.release()
            except Exception:
                log.debug("releasing the idle camera failed", exc_info=True)
        log.info("camera closed: %s", why)
        return True

    def sleep(self, why: str = "nobody is there") -> bool:
        """Close the handle, and reopen it when something next reads. Idempotent.

        Returns True if the camera is asleep afterwards — including when it was
        never running, so a caller does not have to distinguish "released it"
        from "there was nothing to release".
        """
        if not self.cfg.enabled:
            return False
        with self._lock:
            if self._lent:
                # Somebody else already has it, which achieves the same thing
                # and must not be quietly overwritten: their `reclaim` is what
                # decides when the device comes back.
                return False
            if self._asleep:
                return True
            self._asleep = why
            was_running = self._started
        self.close()
        log.info("camera asleep: %s%s", why,
                 "" if was_running else " (it was not running)")
        return True

    def wake(self) -> bool:
        """Reopen a sleeping camera. True when there is one running afterwards.

        A no-op with no lock contention on the overwhelmingly common path, which
        matters because every read calls it: the check is one string compare.
        """
        if not self._asleep:
            return self._started
        with self._lock:
            why, self._asleep = self._asleep, ""
            if self._lent:
                return False
        ok = self.open()
        log.info("camera woken (was asleep: %s)%s", why,
                 "" if ok else f" — but it would not open: {self._error}")
        return ok

    @property
    def asleep(self) -> bool:
        return bool(self._asleep)

    def lend(self, to: str = "a call") -> bool:
        """Close the handle and refuse to reopen until `reclaim`. True if lent.

        Idempotent: lending an already-lent camera is what happens when a call
        reconnects, and it must not count as a second borrower or the reclaim
        would need to be paired.
        """
        with self._lock:
            if self._lent:
                return True
            self._lent = to
            # Exactly one of "lent" and "asleep" at a time. A borrower's
            # `reclaim` is what decides when this comes back, and leaving the
            # sleep flag set would have `describe()` reporting both — and the
            # next reader waking a device a call is using.
            self._asleep = ""
        # Closed outside the lock, because `close` takes it. The window between
        # these two lines is harmless: `_lent` is already set, so nothing can
        # reopen into it.
        was_running = self._started
        self.close()
        log.info("camera lent to %s%s", to,
                 "" if was_running else " (it was not running)")
        return True

    def reclaim(self) -> bool:
        """Take the camera back. True when it is running again.

        **The first attempt usually fails, and that is expected.** It is made
        the instant the call ends, and the browser has not finished letting go
        of the device — measured on the Pi: `camera would not start: no camera
        on /dev/video0`, one second after a hang-up, with `fuser` showing the
        node free moments later. The old version of this method tried once,
        warned, and stopped, so the assistant lost its camera for the rest of
        the session: no person detection, no screensaver, and nothing to
        connect it to a call that had ended normally.

        So a failure arms a retry instead. `retry_reclaim` does the work, from
        the voice loop's idle path, and gives up after `RECLAIM_WINDOW_S` so an
        unplugged camera does not become a warning every two seconds forever.
        """
        with self._lock:
            if not self._lent:
                return self._started
            borrower, self._lent = self._lent, ""
            if self._on_demand:
                # Nothing needs it just because the borrower is done. Hand it
                # back closed; the next reader opens it, by which time the
                # browser or the game has long since let go of the node — so
                # the retry loop below, which exists because the first reopen
                # after a call fails, is not needed at all.
                self._asleep = f"given back by {borrower}"
                log.info("camera given back by %s; it stays closed until "
                         "something reads it", borrower)
                return True
            self._reclaiming = borrower
            self._reclaim_until = time.monotonic() + RECLAIM_WINDOW_S
            self._last_attempt = 0.0
        return self.retry_reclaim(immediately=True)

    def retry_reclaim(self, immediately: bool = False) -> bool:
        """One bounded attempt to reopen a camera we should have and do not.

        Two cases, and they share everything but the reason. A call has just
        finished and the browser has not let go yet; or the device was
        unplugged and may since have been plugged back in. Both want the same
        thing — call `open()` again, which re-runs the search by name — and
        both must be cheap on the paths that call this every frame.

        Called from the voice loop's idle path. Returns True once the camera is
        running again.
        """
        with self._lock:
            if not self._reclaiming:
                # On demand, a lost camera is looked for by the next reader
                # (`_mark_lost` leaves it asleep). Retrying here would reopen
                # it with nothing to read it, which is the light this mode
                # exists to keep off.
                if self._lost_since and not self._on_demand:
                    return self._retry_lost_locked()
                return self._started
            borrower = self._reclaiming
            now = time.monotonic()
            if not immediately and now - self._last_attempt < RECLAIM_RETRY_S:
                return False
            expired = now > self._reclaim_until
            self._last_attempt = now

        if self.open():
            with self._lock:
                self._reclaiming = ""
            log.info("camera reclaimed from %s", borrower)
            return True

        if expired:
            with self._lock:
                self._reclaiming = ""
            # Once, at the end, rather than on every attempt. This is the line
            # that explains a dark camera page and a screensaver that never
            # lifts, so it says what to do about it.
            log.error("gave up reclaiming the camera from %s after %.0fs: %s — "
                      "the assistant has no camera until it is restarted",
                      borrower, RECLAIM_WINDOW_S, self._error)
        return False

    def _retry_lost_locked(self) -> bool:
        """Look for a camera that went away. Caller holds the lock.

        **Unbounded, unlike the reclaim above, and that is deliberate.** A
        borrowed camera comes back in seconds or something is wrong; an
        unplugged one comes back when somebody plugs it in, which may be
        tomorrow. Giving up would mean a cable reseated in the morning needing
        a service restart nobody knows to do.

        What is bounded is the *noise*: every two seconds for the first minute,
        then every thirty. `open()` logs its own failure, so an absent camera
        would otherwise write a warning every two seconds forever.
        """
        now = time.monotonic()
        patient = (now - self._lost_since) > LOST_PATIENCE_S
        interval = LOST_SLOW_RETRY_S if patient else RECLAIM_RETRY_S
        if now - self._last_attempt < interval:
            return False
        self._last_attempt = now

        # `open()` takes the lock, so it cannot be called from here. Released
        # and retaken around it: nothing else can be mid-read, because
        # `_started` is False and every reader checks it.
        self._lock.release()
        try:
            ok = self.open()
        finally:
            self._lock.acquire()
        if ok:
            self._lost_since = 0.0
            log.info("the camera is back")
        return ok

    @property
    def lent(self) -> bool:
        return bool(self._lent)

    @property
    def lost(self) -> bool:
        return bool(self._lost_since)

    @property
    def reclaiming(self) -> bool:
        return bool(self._reclaiming)

    def describe(self) -> dict:
        """For the settings page."""
        return {
            "enabled": self.cfg.enabled,
            "running": self._started,
            "device": self._device or str(self.cfg.device),
            "name": self._name,
            "still": f"{self._size[0]}x{self._size[1]}",
            "mode": {
                "format": self._format or None,
                "fps": round(self._fps, 1) if self._fps else None,
                "requested": (f"{self.cfg.capture_width}x"
                              f"{self.cfg.capture_height}@{self.cfg.fps}"),
            },
            "lent_to": self._lent or None,
            # Not an error and not the same thing as `running: false` with a
            # reason — the settings page must be able to say "asleep because
            # nobody is there" rather than implying the Brio is broken.
            "asleep": self._asleep or None,
            # Whether "asleep" is the normal state between reads rather than
            # an idle stage. See `release_if_unused`.
            "on_demand": self._on_demand,
            # Distinguishes "no camera was ever found" from "the camera was
            # working and the cable came out", which want different actions.
            "lost": bool(self._lost_since),
            "error": self._error,
        }

    def close(self) -> None:
        with self._lock:
            capture, self._capture = self._capture, None
            self._started = False
        if capture is None:
            return
        try:
            capture.release()
        except Exception:
            log.debug("releasing the camera failed", exc_info=True)
