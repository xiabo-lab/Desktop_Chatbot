"""AIPI5's settings, and how they sit on top of AIA's.

There are two configurations in this assistant and keeping them apart is the
point of this module.

**AIA's** (`aia/core/config.py`) owns everything about sound: which microphone,
what gain, how long silence has to last before an utterance has ended, which
recogniser, which Piper voices. Those are measurements, not preferences — the
file says what breaks if each one is changed and the numbers came off this
hardware. AIPI5 does not restate any of them and does not override them.

**This one** owns everything AIPI5 adds: a 1280x800 display, a location, an
LLM provider, a camera, a person detector, a screensaver timeout. It is YAML
rather than Python because these are settings a person changes on a device,
often over ssh, and editing a dataclass to change a screensaver timeout is a
worse experience than editing a line of YAML.

The one place they meet is `aia_config()`, which takes AIA's `Config` and
adjusts the two fields that are genuinely AIPI5's business: the retention
window (this project makes the same 24-hour promise but from its own setting)
and AIA's own web UI, which is switched off because AIPI5 serves its own and
two servers reading the same conversation is one more than anybody needs.

API credentials are never here. Provider keys come from the environment or a
protected key file — see `credentials()`.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from aipi5.core import aia_bridge  # noqa: F401  — puts AIA on sys.path

from aia.core.config import CONFIG as AIA_CONFIG, Config as AiaConfig

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[2]
MODELS = ROOT / "models"
DEFAULT_CONFIG = ROOT / "config" / "aipi5.yaml"


class ConfigError(ValueError):
    """The configuration file is wrong in a way that cannot be defaulted past.

    Raised at startup, where there is somebody watching, rather than left to
    surface as a tool that quietly never works. A missing provider key is *not*
    one of these — that is a degraded mode, and `preflight` reports it.
    """


# ── the sections ─────────────────────────────────────────────────────


@dataclass(frozen=True)
class DisplayConfig:
    width: int = 1280
    height: int = 800
    host: str = "127.0.0.1"
    port: int = 8092

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}/"


@dataclass(frozen=True)
class LocationConfig:
    city: str = "San Jose"
    state: str = "CA"
    zip: str = "95127"
    latitude: float = 37.3708
    longitude: float = -121.8163
    timezone: str = "America/Los_Angeles"
    units: str = "fahrenheit"

    @property
    def label(self) -> str:
        return f"{self.city}, {self.state} {self.zip}".strip()

    @property
    def temperature_unit(self) -> str:
        return "fahrenheit" if self.units.lower().startswith("f") else "celsius"

    @property
    def degree_symbol(self) -> str:
        return "F" if self.temperature_unit == "fahrenheit" else "C"


@dataclass(frozen=True)
class LLMConfig:
    """Provider-neutral settings for the voice assistant's main model."""

    provider: str = "anthropic"
    model: str = "claude-sonnet-5"
    vision_model: str = ""
    timeout_s: float = 20.0
    vision_timeout_s: float = 30.0
    max_retries: int = 1
    context_turns: int = 8
    context_idle_s: float = 600.0
    max_output_tokens: int = 400
    web_search: bool = False

    @property
    def vision(self) -> str:
        return self.vision_model or self.model

    @property
    def name(self) -> str:
        return "Claude" if self.provider == "anthropic" else "OpenAI"


@dataclass(frozen=True)
class OpenAIConfig:
    # The cheap, fast tier of GPT-5.6. See config/aipi5.yaml for the pricing
    # this was chosen from; the short version is that the model sits on the
    # slow path, so what it costs is a monthly figure and what it takes is a
    # person standing there waiting.
    model: str = "gpt-5.6-luna"
    vision_model: str = ""
    timeout_s: float = 20.0
    vision_timeout_s: float = 30.0
    max_retries: int = 1
    context_turns: int = 8
    context_idle_s: float = 600.0
    max_output_tokens: int = 400

    #: Whether the model may run the API's own web search.
    #:
    #: Off, and enabled one rollout step at a time. It is the fallback for a
    #: current fact this device has no provider for — a share price, say — and
    #: nothing else: the weather, the news and the clock all have narrow local
    #: providers that are faster, cheaper and already cached, and a model given
    #: both will sometimes search the web for a forecast it was handed a second
    #: ago. The prompt says to prefer the narrow ones; this switch is what
    #: decides whether the choice exists at all.
    web_search: bool = False

    # The agent loop's own settings. Separate because the two jobs are not
    # alike: conversation is one request whose answer is read aloud, and the
    # agent is a loop of tool calls whose answer is read on a phone.
    agent_model: str = ""
    agent_timeout_s: float = 120.0
    # **Deliberately not `max_output_tokens`.** That is 400, tuned for sentences
    # somebody listens to. An agent that has to plan its next step in 400 tokens
    # stops planning and starts looping.
    agent_max_output_tokens: int = 2000

    @property
    def agent(self) -> str:
        """Which model runs the agent loop.

        Empty means the conversational one, the same way `vision` works, so
        changing `model` in the YAML changes both — which is what somebody
        editing one line expects. Worth setting separately: `gpt-5.6-luna`
        refuses a tools array unless `reasoning_effort` is `"none"` (see
        `_variants` in `aipi5/llm/client.py`), and an agent loop is nothing but
        tool calls.
        """
        return self.agent_model or self.model

    @property
    def vision(self) -> str:
        """Which model sees pictures.

        Empty means the conversational one. Kept as a property rather than
        defaulted at load time so that changing `model` in the YAML also
        changes the vision model, which is what somebody editing one line
        expects.
        """
        return self.vision_model or self.model


@dataclass(frozen=True)
class WeatherConfig:
    provider: str = "open-meteo"
    cache_seconds: float = 600.0
    timeout_s: float = 8.0


@dataclass(frozen=True)
class NewsConfig:
    feeds: tuple[str, ...] = ()
    max_stories: int = 5
    cache_seconds: float = 900.0
    timeout_s: float = 8.0


@dataclass(frozen=True)
class StoryConfig:
    default_minutes: int = 4
    max_minutes: int = 10


@dataclass(frozen=True)
class CameraConfig:
    enabled: bool = True
    #: A V4L2 node, an index, or "auto" to find the webcam by name.
    device: str = "auto"
    #: What that search matches on. Both Logitech Brio generations use it.
    name_hint: str = "Brio"
    capture_width: int = 1280
    capture_height: int = 720
    fps: int = 30
    jpeg_quality: int = 80
    scratch: Path = Path("/dev/shm/aipi5-camera")
    warmup_ms: int = 400
    #: Keep the camera closed unless something is reading it: a photo or a
    #: description, the camera preview, a motion game, hand control or a call.
    #: Person detection does not run in this mode, because reading the camera
    #: twice a second forever is exactly the always-on camera this turns off;
    #: the screensaver then times out from the last touch or wake word.
    on_demand: bool = True
    #: How long after the last read an on-demand camera is closed. Long enough
    #: that a follow-up question does not pay for a reopen, short enough that
    #: the light goes out while the person is still looking at it.
    idle_close_seconds: float = 10.0


@dataclass(frozen=True)
class PersonDetectionConfig:
    enabled: bool = True
    backend: str = "hailo"
    model: Path = MODELS / "yolov8n.hef"
    cpu_model: Path = MODELS / "ssd_mobilenet_v1.onnx"
    confidence: float = 0.45
    interval_ms: int = 500
    frames_to_appear: int = 2
    frames_to_disappear: int = 8


@dataclass(frozen=True)
class MotionConfig:
    """The AI Motion pose service, shared by every body-motion game.

    Separate from `person_detection` although both run YOLO on the same
    accelerator, because they are answering different questions on different
    schedules: presence asks "is anybody there" twice a second forever, and
    this asks "where are their wrists" thirty times a second for as long as
    somebody is playing. One configuration section for both would mean a
    confidence threshold that has to mean two things.

    **The default model is the one the AI HAT+ packages already ship.**
    `/usr/share/hailo-models/yolov8s_pose_h10.hef` is present on this device
    from `hailo-models`, is compiled for HAILO10H, and needs no download —
    which is why there is no `get_pose_model.sh` beside
    `scripts/get_person_model.sh`.
    """

    enabled: bool = True
    pose_model: Path = Path("/usr/share/hailo-models/yolov8s_pose_h10.hef")
    #: Below this, a detection is not a person at all.
    person_confidence: float = 0.5
    #: Below this, one joint is not trusted enough to steer a sword — see
    #: `pose_filter`. Higher than the person threshold on purpose: a confident
    #: person can still have an uncertain wrist behind their back.
    keypoint_confidence: float = 0.45
    #: Boxes overlapping by more than this are the same person.
    iou: float = 0.7
    #: Smoothing weight on new samples. Measured on the device — see
    #: `pose_filter.SMOOTHING` for what moving it costs in either direction.
    smoothing: float = 0.55
    #: How long a wrist may coast on its last known position once confidence
    #: drops, before the hand is declared gone. Section 15.
    stale_ms: int = 250
    #: The BRIO 4K's fastest mode, and the one AI Motion plays in. Capture runs
    #: ahead of the pose model; CameraLease keeps only the newest frame, so
    #: those extra camera frames reduce age instead of becoming a queue.
    #:
    #: 4:3 rather than 16:9 on purpose — see `config/aipi5.yaml` for the full
    #: sweep and what the crop costs. Anything that measures the *shape* of a
    #: player is insulated from it by `PersonPose.shaped()`.
    capture_width: int = 640
    capture_height: int = 480
    capture_fps: int = 120
    #: Pixel format asked of the driver. MJPG is the only format this camera
    #: offers above 30 fps at any size worth using; YUYV and NV12 exist so the
    #: trade can be re-measured rather than re-argued — see
    #: `scripts/bench_motion.py`.
    capture_format: str = "MJPG"
    #: Frames per second the pose loop aims for. The Hailo model, rather than
    #: the camera, is the limiting stage at this value.
    target_fps: int = 30


@dataclass(frozen=True)
class GamesConfig:
    """The game library and where its scores live."""

    enabled: bool = True
    #: High scores, one small JSON file. Local by design — section 28 says
    #: game over must not need the network.
    scores: Path = Path.home() / ".config" / "aipi5" / "game-scores.json"
    #: Touchscreen choices that survive a restart. Separate from scores so a
    #: damaged preference can never take a high score with it.
    settings: Path | None = None
    #: The default until the touchscreen has saved a choice. GameManager
    #: validates it against the five durations the UI offers.
    round_seconds: int = 120
    #: How hard Fruit Ninja is until the touchscreen has saved a choice.
    #: `easy`, `normal` or `hard`; the values behind each live beside the
    #: spawner fields they override, in `aipi5/games/fruit_ninja/fruit.py`.
    difficulty: str = "normal"
    #: Draw the skeleton, the raw wrist coordinates and the frame timings over
    #: the game. Section 45: off by default.
    debug: bool = False
    #: Sound effects, through the same PipeWire graph as everything else.
    sound: bool = True


@dataclass(frozen=True)
class ScreensaverConfig:
    """When the screen goes away, and what is on it when it has.

    The two schedule fields are strings rather than parsed times because this
    is the file a person edits over ssh, and `"21:01"` is what they mean.
    `aipi5/screensaver/schedule.py` turns them into minutes and is the only
    place that knows how — section 22 asks for the schedule to live in one
    place in the configuration so it can be changed without touching the
    screensaver logic, and this is that place.
    """

    enabled: bool = True
    #: Release the USB camera first. Presence detection is the only continuous
    #: camera consumer while the device is otherwise idle, so it should not run
    #: for the full screensaver or display-power delay.
    camera_timeout_seconds: float = 60.0
    #: Show the clock or Google Photos after this much inactivity.
    timeout_seconds: float = 600.0
    #: Replace the idle screen with a completely black, touch-catching layer
    #: after this much inactivity. The HDMI output must stay powered because
    #: this panel disconnects its USB touch controller when output power drops.
    display_off_seconds: float = 1800.0
    #: How long the active UI stays up after a touch has woken it when the
    #: reopened camera still sees nobody. Kept separate because deployments
    #: can give a person at the edge of the camera view a longer reading grace.
    wake_grace_seconds: float = 600.0
    #: Release the camera at its own first idle stage. The point of the feature:
    #: an idle screen should not cost a USB transfer and an inference every
    #: 500 ms for a room with nobody in it.
    #:
    #: **It is what makes a touch necessary to wake the screen.** With the camera
    #: closed nothing can notice somebody walking up, so waking is a touch or a
    #: wake word rather than presence — the trade the deployment asked for, and a
    #: setting rather than a rewrite so it can be taken back in one line.
    release_camera: bool = True
    #: Enable the final black sleep stage. The historical name remains in the
    #: deployed YAML for compatibility; this no longer cuts physical output
    #: power because doing so makes touch-to-wake impossible on this panel.
    power_off_display: bool = True
    #: The specification's schedule. Inclusive start, and the night begins at
    #: 21:01 because section 24 puts 21:00 itself in the day.
    day_start: str = "07:00"
    night_start: str = "21:01"
    #: `photos` or `clock`. The day falls back to the clock on its own when
    #: there are no photographs to show, so this is for a household that wants
    #: the clock all day on purpose rather than for one with no Google account.
    day_mode: str = "photos"
    night_mode: str = "weather"


@dataclass(frozen=True)
class PhotosConfig:
    """The daytime slideshow, and the Google account behind it.

    **Nothing secret is in this dataclass or in the YAML that fills it.** The
    OAuth client and the refresh token live in two files under
    `~/.config/aipi5`, outside the repository, written 0600 — the same
    arrangement, and for the same reasons, as the video call's tokens. What is
    here is only where to look.
    """

    enabled: bool = True
    #: How long each photograph is up, before the crossfade. Section 11's
    #: 10–15 seconds; 15 is the specification's example default.
    interval_seconds: float = 15.0
    #: The crossfade itself. GPU-friendly opacity only — see the page.
    transition_ms: int = 1000
    shuffle: bool = True
    #: Two ceilings, and whichever is reached first wins. A count is what a
    #: person can reason about ("about three hundred pictures") and a byte
    #: total is what actually protects the SD card, since one 12-megapixel
    #: photograph is not the same size as another.
    max_photos: int = 300
    max_cache_mb: int = 512
    #: And a floor, which is the more important of the three. Cache cleanup may
    #: never take the running slideshow below this many photographs — a limit
    #: lowered in the YAML must not be able to empty the set somebody chose.
    #: Only replacing the selection or disconnecting the account does that, and
    #: both are things a person asked for.
    #:
    #: Deliberately **not** clamped to `max_photos`: a floor that shrank to
    #: match a lowered ceiling would protect nothing in exactly the case it is
    #: for. When the two conflict the floor wins, the cache stays above its
    #: ceiling, and both `_check` and the cache say so.
    min_photos: int = 50
    #: How often the sync thread looks for work. Bounded far below anything
    #: Google would object to: this is a photo frame, not a backup client.
    sync_minutes: float = 60.0
    #: What the download asks Google for. `w1600-h1000` is the 1280x800 panel
    #: with room for the blurred backdrop and for a display that is scaled —
    #: section 29 asks for enough and not more. Aspect ratio is preserved by
    #: the API; this is a bounding box, not a crop.
    download_size: str = "w1600-h1000"
    #: The cache. Under `~/.cache` rather than in the repository or in
    #: `~/.config`: these are re-downloadable copies of somebody else's
    #: photographs, and losing the lot costs a sync.
    cache_dir: Path = Path.home() / ".cache" / "aipi5" / "photos"
    #: The OAuth client — a *client id and secret for an installed app*, which
    #: Google's own documentation describes as not confidential, but which is
    #: still not ours to publish. Downloaded from the Cloud console and put
    #: here by hand; see scripts/link-google-photos.sh.
    client_file: Path = Path.home() / ".config" / "aipi5" / "google-photos-client.json"
    #: The refresh token, written by that script and read by nothing else.
    token_file: Path = Path.home() / ".config" / "aipi5" / "google-photos-token.json"
    #: The small date/album caption, off by default. Section 13 is explicit
    #: that it must not be mandatory and must not cover the photograph.
    show_info: bool = False


@dataclass(frozen=True)
class KodamaLaunchConfig:
    enabled: bool = True
    service: str = "kodama-lite.service"
    start_timeout_s: float = 20.0


@dataclass(frozen=True)
class BrowserConfig:
    """Opening a website by voice. What may be opened is not in here.

    The sites are a table in `aipi5/browser/launcher.py`, in source, and
    deliberately not a list in this file — a configuration key naming URLs is
    one the agent's `write_config` could widen, which is the same argument
    `AgentConfig` makes about its own allowlists. This block is the switch and
    the profile directory, and nothing that decides where the device may go.
    """

    enabled: bool = True
    #: Chromium's profile for these windows, expanded when the launcher is
    #: built so the same configuration works for whichever user runs the
    #: service. Never the kiosk's `~/.cache/aipi5-ui`: a shared profile makes
    #: a second launch open a tab inside the kiosk instead of a window.
    profile: Path = Path.home() / ".cache" / "aipi5-browser"


@dataclass(frozen=True)
class CallConfig:
    """The remote video call. Off by default, and that is deliberate.

    Every other feature here fails towards being useless; this one fails
    towards a camera and a microphone reachable from the network. A deployment
    that has not been configured for calling should not be listening, so the
    default is `enabled: false` and the server additionally refuses to start
    with no phone paired.
    """

    enabled: bool = False
    #: `0.0.0.0` because the phone is by definition not on this machine. This
    #: is the one listener in the project that is not loopback, which is why
    #: `aipi5/call/server.py` authenticates every route.
    #:
    #: Set to `127.0.0.1` with `tls: false` when something else is terminating
    #: TLS and proxying in — `tailscale serve` is the arrangement this was
    #: built for, and it is strictly safer: nothing accepts a connection from
    #: off this machine at all.
    host: str = "0.0.0.0"
    port: int = 8443
    #: Whether this server terminates TLS itself. Turning it off is refused
    #: unless `host` is loopback: a bearer token over plaintext on a shared
    #: network is a bearer token somebody else can read.
    tls: bool = True
    #: Written on first start if absent, and never committed — both are under
    #: ~/.config, which is outside the repository. See `aipi5/call/tls.py`.
    certificate: Path = Path.home() / ".config" / "aipi5" / "call-cert.pem"
    private_key: Path = Path.home() / ".config" / "aipi5" / "call-key.pem"
    #: The paired phones. Hashes only; see `aipi5/call/tokens.py`.
    devices: Path = Path.home() / ".config" / "aipi5" / "call-devices.json"
    #: Empty on a LAN. Phase 3 of the procedure fills these in.
    stun_servers: tuple[str, ...] = ()
    turn_servers: tuple[dict, ...] = ()
    #: Calls intentionally remain at 720p30. The BRIO 4K can capture 720p90,
    #: but WebRTC encoding and the home uplink gain little from tripling call
    #: cadence; the fast mode is reserved for local motion gameplay.
    width: int = 1280
    height: int = 720
    fps: int = 30


def _max_upload_bytes() -> int:
    """The upload ceiling, in bytes, honouring `AIPI5_FILE_MAX_UPLOAD_GB`.

    A default factory rather than a constant so the environment is read when
    the settings are built — including on the path where there is no YAML at
    all, which is the one a fresh device takes.
    """
    raw = os.environ.get("AIPI5_FILE_MAX_UPLOAD_GB", "").strip()
    if raw:
        try:
            gigabytes = float(raw)
            if gigabytes > 0:
                return int(gigabytes * 1024 ** 3)
            log.warning("AIPI5_FILE_MAX_UPLOAD_GB=%r is not positive; ignoring", raw)
        except ValueError:
            log.warning("AIPI5_FILE_MAX_UPLOAD_GB=%r is not a number; ignoring", raw)
    return 2 * 1024 ** 3


@dataclass(frozen=True)
class AgentConfig:
    """The agent layer. Off in the repository, on where it is deployed.

    **The allowlists are deliberately not here.** What the agent may read,
    write, restart or install lives in `/usr/local/lib/aipi5-agent/policy.py`,
    root-owned and installed by hand. If it were in this file the agent could
    widen its own permissions with the same `write_config` those permissions
    govern, and a routine deploy could change what root does without anybody
    deciding to.
    """

    enabled: bool = False
    #: Where `AgentRuntime` listens for the phone's requests, proxied by the
    #: call server. A Unix socket rather than a port: the filesystem permission
    #: is the authentication, and there is no secret to distribute between two
    #: processes running as different users.
    socket: Path = Path("/run/aipi5-agent/api.sock")
    helper_socket: Path = Path("/run/aipi5-agent-helper.sock")
    #: Ceilings for one run. A loop that cannot end is the failure mode here,
    #: and every one of these is a way of ending.
    max_steps: int = 24
    max_tool_calls: int = 40
    max_runtime_s: float = 900.0
    max_tokens: int = 400_000
    #: How long a run may wait for somebody to answer an approval. Stage 2.
    approval_timeout_s: float = 300.0
    #: The held GET the phone parks on. Comfortably inside the call server's own
    #: socket timeout, so a poll that waits its full window trips nothing below.
    poll_timeout_s: float = 20.0
    #: A day's worth of runs, so a loop that survives every other ceiling still
    #: cannot spend the month's budget overnight.
    daily_run_limit: int = 40


@dataclass(frozen=True)
class FilesConfig:
    """The folder the phone can put things in, and the limits around it.

    **Outside the repository, deliberately.** Uploads are somebody's photos and
    videos, not source, and a transfer directory inside a git checkout is one
    `git status` away from being confusing and one `git clean` away from being
    gone.
    """

    enabled: bool = True
    #: `~/Downloads/AIPI5`, expanded when the store is built so the same
    #: configuration works for whichever user the service runs as.
    root: Path = Path.home() / "Downloads" / "AIPI5"
    max_upload_bytes: int = field(default_factory=_max_upload_bytes)
    #: Never fill the root filesystem. The assistant writes a conversation
    #: database, Chromium writes a profile, and systemd writes a journal —
    #: none of which fail gracefully at zero bytes free.
    reserve_bytes: int = 2 * 1024 ** 3
    #: The Pi has four cores and one uplink; two at once is already generous.
    max_concurrent: int = 2


#: Every tool that can be turned off from the YAML, and what it is off by
#: default *for*. Nothing here is a security control — a tool's real bounds are
#: the validation in its handler and the object it was or was not injected
#: with. This is a rollout order.
#:
#: The order matters and is the one in the plan: deploy, use the device for a
#: day, then enable the next. Shipping every persistent or outward-facing side
#: effect in one release means that when something is wrong there is no way to
#: tell which of six new things did it, on a device whose failures are reported
#: as "it did something strange yesterday".
#:
#: A name absent from the YAML is on. New tools default to available, so this
#: is a list of things somebody has deliberately switched off rather than a
#: list that has to be kept complete.
TOOL_SWITCHES = (
    "volume",        # local, reversible by saying the opposite
    "calendar",      # local and persistent; deleting asks first
    "reminders",     # persistent, and delivered to a phone
    "photos",        # persistent, on disk, nowhere else
    "prices",        # the network, and a fact somebody may act on
    "call",          # rings a phone in somebody's pocket
    "launch",        # starts an application in a room
    "delegate",      # spends one of the day's maintenance runs
)


@dataclass(frozen=True)
class AssistantConfig:
    llm_enabled: bool = True
    #: Which everyday tools the model is offered. See `TOOL_SWITCHES` — this
    #: is a rollout order, not a security boundary.
    tools: frozenset = frozenset(TOOL_SWITCHES)

    def tool(self, name: str) -> bool:
        """Whether `name` may be offered. Unknown names are on.

        Unknown-is-on rather than unknown-is-off, because the alternative is a
        tool that was added, tested, deployed and then silently not offered
        because nobody thought to add a line to a file — which presents as the
        model refusing to do something it plainly can.
        """
        return name not in TOOL_SWITCHES or name in self.tools
    retention_hours: float = 24.0
    #: Play a short rising chime the instant the wake word fires.
    #:
    #: On by default, because without it the only acknowledgement is a line on
    #: the screen and there is no way to tell "it did not hear me" from "it
    #: heard me and is thinking" without saying the whole command. A switch
    #: rather than a constant because it is the one thing here that plays a
    #: sound into a room where somebody might be asleep.
    wake_chime: bool = True


def _tool_switches(raw) -> frozenset:
    """Which everyday tools are offered, from `assistant.tools` in the YAML.

    Absent means all of them, which is what an installation that has finished
    its rollout looks like and what every test wants. A list names exactly the
    ones to offer; a name that is not a switch is a mistake worth complaining
    about at startup rather than a tool that silently never appears.
    """
    if raw is None:
        return frozenset(TOOL_SWITCHES)
    if not isinstance(raw, (list, tuple)):
        raise ConfigError("assistant.tools must be a list of tool names")
    wanted = {str(name).strip().lower() for name in raw}
    unknown = wanted - set(TOOL_SWITCHES)
    if unknown:
        raise ConfigError(
            f"assistant.tools names {sorted(unknown)}, which is not a tool. "
            f"The switches are: {', '.join(TOOL_SWITCHES)}.")
    return frozenset(wanted)


@dataclass(frozen=True)
class AudioConfig:
    """How loud the device is.

    One number, because that is the whole of it and because the agent's write
    path edits one key in place. Anything richer -- a per-voice level, a night
    setting -- would be a second thing to keep in step with the sink, and the
    sink is what decides what a room hears.

    Applied by `aipi5.core.volume` at startup and after any change; changing it
    restarts the assistant, which is how every other setting takes effect.
    """

    #: 0-100. Clamped rather than refused: a file asking for 120 wants it loud,
    #: and a device that will not start because of a typo in a volume is worse
    #: than a device that is as loud as it goes.
    volume: int = 100


@dataclass(frozen=True)
class Settings:
    display: DisplayConfig = field(default_factory=DisplayConfig)
    location: LocationConfig = field(default_factory=LocationConfig)
    llm: LLMConfig = field(default_factory=LLMConfig)
    openai: OpenAIConfig = field(default_factory=OpenAIConfig)
    weather: WeatherConfig = field(default_factory=WeatherConfig)
    news: NewsConfig = field(default_factory=NewsConfig)
    story: StoryConfig = field(default_factory=StoryConfig)
    camera: CameraConfig = field(default_factory=CameraConfig)
    person: PersonDetectionConfig = field(default_factory=PersonDetectionConfig)
    motion: MotionConfig = field(default_factory=MotionConfig)
    games: GamesConfig = field(default_factory=GamesConfig)
    screensaver: ScreensaverConfig = field(default_factory=ScreensaverConfig)
    photos: PhotosConfig = field(default_factory=PhotosConfig)
    kodama: KodamaLaunchConfig = field(default_factory=KodamaLaunchConfig)
    browser: BrowserConfig = field(default_factory=BrowserConfig)
    call: CallConfig = field(default_factory=CallConfig)
    files: FilesConfig = field(default_factory=FilesConfig)
    agent: AgentConfig = field(default_factory=AgentConfig)
    audio: AudioConfig = field(default_factory=AudioConfig)
    assistant: AssistantConfig = field(default_factory=AssistantConfig)

    #: Where this was loaded from, for the settings page.
    source: Path | None = None

    def aia_config(self) -> AiaConfig:
        """AIA's configuration, adjusted for running inside AIPI5.

        Two changes and no more.

        `ui.enabled` goes off because AIPI5 serves its own page, on its own
        port, from the same conversation database. AIA's would work — it is
        read-only and harmless — but it would be a second thing to find, at a
        second address, showing the same transcript in a layout designed for a
        1920x440 strip.

        `retention.hours` follows this project's setting so there is one answer
        to "how long is anything kept", rather than a promise made in two files
        that can be edited independently.

        Everything else is AIA's exactly as measured, including the paths —
        which means the SenseVoice model, the Vosk wake model and both Piper
        voices are read out of the AIA checkout and are not fetched again here.
        """
        return replace(
            AIA_CONFIG,
            ui=replace(AIA_CONFIG.ui, enabled=False),
            retention=replace(AIA_CONFIG.retention,
                              hours=self.assistant.retention_hours),
        )


# ── loading ──────────────────────────────────────────────────────────


def _require_mapping(value: Any, where: str) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigError(f"{where} should be a block of settings, not {type(value).__name__}")
    return value


def _path(value: Any, fallback: Path) -> Path:
    """A path from the YAML, resolved against the project root if relative.

    Relative rather than absolute is the normal case in the file — `models/
    yolov8n.hef` reads better than a home directory somebody else does not
    have — and resolving it here means nothing downstream has to know where
    the project lives.
    """
    if value in (None, ""):
        return fallback
    path = Path(str(value)).expanduser()
    return path if path.is_absolute() else (ROOT / path)


def _secret_path(value: Any, name: str) -> Path:
    """A path for something that must never land in the repository.

    Deliberately *not* `_path`. That one resolves a relative setting against
    the project root, which is right for a model file and exactly wrong for a
    private key and a device store — a relative `call-key.pem` in the YAML
    would otherwise put a TLS private key inside a git checkout. Relative
    values here resolve under `~/.config/aipi5` instead, and a test asserts
    that the defaults are outside the tree.
    """
    base = Path.home() / ".config" / "aipi5"
    if value in (None, ""):
        return base / name
    path = Path(str(value)).expanduser()
    return path if path.is_absolute() else (base / path)


def _positive(value: Any, fallback: float, where: str) -> float:
    """A number that has to be above zero, or the default with a complaint.

    Zero is the interesting failure rather than a negative one: a
    `cache_seconds: 0` means every screensaver tick hits the weather API, and
    an `interval_ms: 0` is a busy loop on a device whose whole design is about
    leaving cores free. Both look like a plausible thing to type.
    """
    try:
        number = float(value)
    except (TypeError, ValueError):
        log.warning("%s is not a number (%r); using %s", where, value, fallback)
        return fallback
    if number <= 0:
        log.warning("%s must be above zero (got %s); using %s", where, number, fallback)
        return fallback
    return number


def _unit(value: Any, fallback: float, where: str) -> float:
    """A confidence or an overlap: a number in 0.0-1.0, or the default.

    Refused rather than clamped, and the reason is what these settings do. A
    `keypoint_confidence: 45` — somebody thinking in percent, which is the
    likely mistake — clamps to 1.0, and 1.0 is a threshold no keypoint ever
    meets, so the game detects a player and then never sees their hands. That
    is a failure nobody would connect back to this line. The default with a
    warning at least leaves a working game and a sentence in the journal.
    """
    try:
        number = float(value)
    except (TypeError, ValueError):
        log.warning("%s is not a number (%r); using %s", where, value, fallback)
        return fallback
    if not 0.0 <= number <= 1.0:
        log.warning("%s must be between 0 and 1 (got %s); using %s — if you "
                    "meant a percentage, divide by 100", where, number, fallback)
        return fallback
    return number


def _one_of(value: Any, allowed: tuple[str, ...], fallback: str,
            where: str) -> str:
    """A setting from a fixed list, lower-cased, or the default with a warning.

    Not an exception, for the same reason a missing file is not one: a typo in
    `day_mode` should leave a device showing the specification's screensaver
    and a line saying so, rather than an assistant that will not start.
    """
    text = str(value or "").strip().lower()
    if text in allowed:
        return text
    log.warning("%s is %r, which is not one of %s; using %s",
                where, value, ", ".join(allowed), fallback)
    return fallback


def _int_one_of(value: Any, allowed: tuple[int, ...], fallback: int,
                where: str) -> int:
    """An integer from a fixed list, or a safe default with a warning."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = -1
    if number in allowed:
        return number
    log.warning("%s is %r, which is not one of %s; using %s",
                where, value, ", ".join(map(str, allowed)), fallback)
    return fallback


def load(path: Path | str | None = None) -> Settings:
    """Read the configuration. A missing file is defaults, not an error.

    Defaults rather than a failure because every default in this module is the
    value the specification asks for — 1280x800, San Jose 95127, and the
    1/10/30-minute idle stages. A deployment that loses its YAML should come back up
    as the assistant it was, not refuse to start.

    A *malformed* file is a different matter and raises: that is somebody
    halfway through an edit, and starting with silently ignored settings is how
    a change appears not to have worked.
    """
    source = Path(path) if path else DEFAULT_CONFIG
    if not source.exists():
        log.warning("no configuration at %s; using built-in defaults", source)
        return Settings(news=NewsConfig(feeds=_DEFAULT_FEEDS))

    try:
        import yaml
    except ImportError as exc:  # pragma: no cover — a broken install
        raise ConfigError(
            "PyYAML is not installed, so config/aipi5.yaml cannot be read. "
            "pip install -r requirements.txt"
        ) from exc

    try:
        raw = yaml.safe_load(source.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"{source} is not valid YAML: {exc}") from exc
    except OSError as exc:
        raise ConfigError(f"cannot read {source}: {exc}") from exc

    raw = _require_mapping(raw, str(source))
    return _from_mapping(raw, source)


def _from_mapping(raw: dict, source: Path | None) -> Settings:
    display = _require_mapping(raw.get("display"), "display")
    location = _require_mapping(raw.get("location"), "location")
    llm = _require_mapping(raw.get("llm"), "llm")
    openai = _require_mapping(raw.get("openai"), "openai")
    weather = _require_mapping(raw.get("weather"), "weather")
    news = _require_mapping(raw.get("news"), "news")
    story = _require_mapping(raw.get("story"), "story")
    camera = _require_mapping(raw.get("camera"), "camera")
    person = _require_mapping(raw.get("person_detection"), "person_detection")
    motion = _require_mapping(raw.get("motion"), "motion")
    games = _require_mapping(raw.get("games"), "games")
    screensaver = _require_mapping(raw.get("screensaver"), "screensaver")
    photos = _require_mapping(raw.get("photos"), "photos")
    kodama = _require_mapping(raw.get("kodama"), "kodama")
    browser = _require_mapping(raw.get("browser"), "browser")
    call = _require_mapping(raw.get("call"), "call")
    files = _require_mapping(raw.get("files"), "files")
    agent = _require_mapping(raw.get("agent"), "agent")
    audio = _require_mapping(raw.get("audio"), "audio")
    assistant = _require_mapping(raw.get("assistant"), "assistant")

    feeds = news.get("feeds") or list(_DEFAULT_FEEDS)
    if isinstance(feeds, str):
        feeds = [feeds]

    llm_provider = str(llm.get("provider", "anthropic")).strip().lower()
    if llm_provider not in {"anthropic", "openai"}:
        raise ConfigError("llm.provider must be 'anthropic' or 'openai'")
    llm_defaults = OpenAIConfig()
    settings = Settings(
        display=DisplayConfig(
            width=int(display.get("width", 1280)),
            height=int(display.get("height", 800)),
            host=str(display.get("host", "127.0.0.1")),
            port=int(display.get("port", 8092)),
        ),
        location=LocationConfig(
            city=str(location.get("city", "San Jose")),
            state=str(location.get("state", "CA")),
            zip=str(location.get("zip", "95127")),
            latitude=float(location.get("latitude", 37.3708)),
            longitude=float(location.get("longitude", -121.8163)),
            timezone=str(location.get("timezone", "America/Los_Angeles")),
            units=str(location.get("units", "fahrenheit")),
        ),
        llm=LLMConfig(
            provider=llm_provider,
            model=str(llm.get(
                "model",
                "claude-sonnet-5" if llm_provider == "anthropic"
                else openai.get("model", llm_defaults.model))),
            vision_model=str(llm.get(
                "vision_model", openai.get("vision_model", "")
                if llm_provider == "openai" else "") or ""),
            timeout_s=_positive(llm.get(
                "timeout_s", openai.get("timeout_s", 20.0)
                if llm_provider == "openai" else 20.0), 20.0,
                                "llm.timeout_s"),
            vision_timeout_s=_positive(llm.get(
                "vision_timeout_s", openai.get("vision_timeout_s", 30.0)
                if llm_provider == "openai" else 30.0), 30.0,
                                       "llm.vision_timeout_s"),
            max_retries=max(0, int(llm.get(
                "max_retries", openai.get("max_retries", 1)
                if llm_provider == "openai" else 1))),
            context_turns=max(0, int(llm.get(
                "context_turns", openai.get("context_turns", 8)
                if llm_provider == "openai" else 8))),
            context_idle_s=_positive(llm.get(
                "context_idle_s", openai.get("context_idle_s", 600.0)
                if llm_provider == "openai" else 600.0), 600.0,
                                     "llm.context_idle_s"),
            max_output_tokens=max(1, int(llm.get(
                "max_output_tokens", openai.get("max_output_tokens", 400)
                if llm_provider == "openai" else 400))),
            web_search=bool(llm.get(
                "web_search", openai.get("web_search", False)
                if llm_provider == "openai" else False)),
        ),
        openai=OpenAIConfig(
            model=str(openai.get("model", "gpt-5.6-luna")),
            vision_model=str(openai.get("vision_model", "") or ""),
            timeout_s=_positive(openai.get("timeout_s", 20.0), 20.0, "openai.timeout_s"),
            vision_timeout_s=_positive(openai.get("vision_timeout_s", 30.0), 30.0,
                                       "openai.vision_timeout_s"),
            max_retries=max(0, int(openai.get("max_retries", 1))),
            context_turns=max(0, int(openai.get("context_turns", 8))),
            context_idle_s=_positive(openai.get("context_idle_s", 600.0), 600.0,
                                     "openai.context_idle_s"),
            max_output_tokens=max(1, int(openai.get("max_output_tokens", 400))),
            web_search=bool(openai.get("web_search", False)),
            agent_model=str(openai.get("agent_model", "") or ""),
            agent_timeout_s=_positive(openai.get("agent_timeout_s", 120.0), 120.0,
                                      "openai.agent_timeout_s"),
            agent_max_output_tokens=max(1, int(
                openai.get("agent_max_output_tokens", 2000))),
        ),
        weather=WeatherConfig(
            provider=str(weather.get("provider", "open-meteo")),
            cache_seconds=_positive(weather.get("cache_seconds", 600.0), 600.0,
                                    "weather.cache_seconds"),
            timeout_s=_positive(weather.get("timeout_s", 8.0), 8.0, "weather.timeout_s"),
        ),
        news=NewsConfig(
            feeds=tuple(str(f) for f in feeds if str(f).strip()),
            max_stories=max(1, int(news.get("max_stories", 5))),
            cache_seconds=_positive(news.get("cache_seconds", 900.0), 900.0,
                                    "news.cache_seconds"),
            timeout_s=_positive(news.get("timeout_s", 8.0), 8.0, "news.timeout_s"),
        ),
        story=StoryConfig(
            default_minutes=max(1, int(story.get("default_minutes", 4))),
            max_minutes=max(1, int(story.get("max_minutes", 10))),
        ),
        camera=CameraConfig(
            enabled=bool(camera.get("enabled", True)),
            device=str(camera.get("device", "auto") or "auto"),
            name_hint=str(camera.get("name_hint", "Brio") or ""),
            capture_width=int(camera.get("capture_width", 1280)),
            capture_height=int(camera.get("capture_height", 720)),
            fps=int(_positive(camera.get("fps", 30), 30, "camera.fps")),
            jpeg_quality=max(1, min(95, int(camera.get("jpeg_quality", 80)))),
            scratch=_path(camera.get("scratch"), Path("/dev/shm/aipi5-camera")),
            warmup_ms=max(0, int(camera.get("warmup_ms", 400))),
            on_demand=bool(camera.get("on_demand", True)),
            idle_close_seconds=_positive(
                camera.get("idle_close_seconds", 10.0), 10.0,
                "camera.idle_close_seconds"),
        ),
        person=PersonDetectionConfig(
            enabled=bool(person.get("enabled", True)),
            backend=str(person.get("backend", "hailo")).strip().lower(),
            model=_path(person.get("model"), MODELS / "yolov8n.hef"),
            cpu_model=_path(person.get("cpu_model"), MODELS / "ssd_mobilenet_v1.onnx"),
            confidence=float(person.get("confidence", 0.45)),
            interval_ms=int(_positive(person.get("interval_ms", 500), 500, "interval_ms")),
            # Both floors are 1. A zero means "change state with no evidence at
            # all", which is exactly the flapping the debounce exists to stop.
            frames_to_appear=max(1, int(person.get("frames_to_appear", 2))),
            frames_to_disappear=max(1, int(person.get("frames_to_disappear", 8))),
        ),
        motion=MotionConfig(
            enabled=bool(motion.get("enabled", True)),
            pose_model=_path(motion.get("pose_model"),
                             Path("/usr/share/hailo-models/yolov8s_pose_h10.hef")),
            person_confidence=_unit(motion.get("person_confidence", 0.5), 0.5,
                                    "motion.person_confidence"),
            keypoint_confidence=_unit(motion.get("keypoint_confidence", 0.45), 0.45,
                                      "motion.keypoint_confidence"),
            iou=_unit(motion.get("iou", 0.7), 0.7, "motion.iou"),
            # Clamped away from both ends rather than merely to 0-1. At 0 the
            # filter never accepts a new sample and the hands freeze where they
            # first appeared; at 1 there is no filtering at all and the sword
            # shakes. Neither is a setting anybody means to choose, and both
            # look like broken tracking rather than a bad number in a file.
            smoothing=min(0.95, max(0.05, float(motion.get("smoothing", 0.55)))),
            stale_ms=max(0, int(motion.get("stale_ms", 250))),
            capture_width=int(_positive(motion.get("capture_width", 1280), 1280,
                                        "motion.capture_width")),
            capture_height=int(_positive(motion.get("capture_height", 720), 720,
                                         "motion.capture_height")),
            capture_fps=int(_positive(motion.get("capture_fps", 90), 90,
                                      "motion.capture_fps")),
            capture_format=str(motion.get("capture_format", "MJPG")).upper(),
            target_fps=int(_positive(motion.get("target_fps", 30), 30,
                                     "motion.target_fps")),
        ),
        games=GamesConfig(
            enabled=bool(games.get("enabled", True)),
            scores=_path(games.get("scores"),
                         Path.home() / ".config" / "aipi5" / "game-scores.json"),
            settings=_path(games.get("settings"),
                           Path.home() / ".config" / "aipi5" / "game-settings.json"),
            round_seconds=_int_one_of(
                games.get("round_seconds", 120),
                (60, 120, 180, 240, 300), 120, "games.round_seconds"),
            debug=bool(games.get("debug", False)),
            sound=bool(games.get("sound", True)),
            difficulty=_one_of(games.get("difficulty", "normal"),
                               ("easy", "normal", "hard"), "normal",
                               "games.difficulty"),
        ),
        screensaver=ScreensaverConfig(
            enabled=bool(screensaver.get("enabled", True)),
            camera_timeout_seconds=_positive(
                screensaver.get("camera_timeout_seconds", 60.0), 60.0,
                "screensaver.camera_timeout_seconds"),
            timeout_seconds=_positive(screensaver.get("timeout_seconds", 600.0), 600.0,
                                      "screensaver.timeout_seconds"),
            display_off_seconds=_positive(
                screensaver.get("display_off_seconds", 1800.0), 1800.0,
                "screensaver.display_off_seconds"),
            wake_grace_seconds=_positive(
                screensaver.get("wake_grace_seconds", 600.0), 600.0,
                "screensaver.wake_grace_seconds"),
            release_camera=bool(screensaver.get("release_camera", True)),
            power_off_display=bool(screensaver.get("power_off_display", True)),
            # Not validated here. `ScheduleManager` parses these and falls back
            # to the specification's times with a warning if they are not
            # HH:MM, which keeps one module responsible for what a time means.
            day_start=str(screensaver.get("day_start", "07:00")),
            night_start=str(screensaver.get("night_start", "21:01")),
            day_mode=_one_of(screensaver.get("day_mode", "photos"),
                             ("photos", "clock"), "photos",
                             "screensaver.day_mode"),
            night_mode=_one_of(screensaver.get("night_mode", "weather"),
                               ("weather", "clock", "photos"), "weather",
                               "screensaver.night_mode"),
        ),
        photos=PhotosConfig(
            enabled=bool(photos.get("enabled", True)),
            interval_seconds=_positive(photos.get("interval_seconds", 15.0), 15.0,
                                       "photos.interval_seconds"),
            transition_ms=int(_positive(photos.get("transition_ms", 1000), 1000,
                                        "photos.transition_ms")),
            shuffle=bool(photos.get("shuffle", True)),
            max_photos=int(_positive(photos.get("max_photos", 300), 300,
                                     "photos.max_photos")),
            max_cache_mb=int(_positive(photos.get("max_cache_mb", 512), 512,
                                       "photos.max_cache_mb")),
            # **Taken as written, never clamped to `max_photos`.** A floor
            # that quietly shrank to match a lowered ceiling would protect
            # nothing in the one situation it exists for. `_check` warns when
            # the two conflict; the floor wins and the cache stays over.
            min_photos=int(_positive(photos.get("min_photos", 50), 50,
                                     "photos.min_photos")),
            sync_minutes=_positive(photos.get("sync_minutes", 60.0), 60.0,
                                   "photos.sync_minutes"),
            download_size=str(photos.get("download_size", "w1600-h1000")),
            cache_dir=(Path(str(photos["cache_dir"])).expanduser()
                       if photos.get("cache_dir")
                       else Path.home() / ".cache" / "aipi5" / "photos"),
            # `_secret_path`, not `_path`: a relative name here must land in
            # ~/.config/aipi5 and never inside the checkout. These two files
            # are an OAuth client and a refresh token.
            client_file=_secret_path(photos.get("client_file"),
                                     "google-photos-client.json"),
            token_file=_secret_path(photos.get("token_file"),
                                    "google-photos-token.json"),
            show_info=bool(photos.get("show_info", False)),
        ),
        kodama=KodamaLaunchConfig(
            enabled=bool(kodama.get("enabled", True)),
            service=str(kodama.get("service", "kodama-lite.service")),
            start_timeout_s=_positive(kodama.get("start_timeout_s", 20.0), 20.0,
                                      "kodama.start_timeout_s"),
        ),
        browser=BrowserConfig(
            enabled=bool(browser.get("enabled", True)),
            profile=(Path(str(browser["profile"])).expanduser()
                     if browser.get("profile")
                     else Path.home() / ".cache" / "aipi5-browser"),
        ),
        call=CallConfig(
            enabled=bool(call.get("enabled", False)),
            host=str(call.get("host", "0.0.0.0")),
            port=int(call.get("port", 8443)),
            tls=bool(call.get("tls", True)),
            certificate=_secret_path(call.get("certificate"), "call-cert.pem"),
            private_key=_secret_path(call.get("private_key"), "call-key.pem"),
            devices=_secret_path(call.get("devices"), "call-devices.json"),
            stun_servers=tuple(str(s) for s in (call.get("stun_servers") or ())),
            turn_servers=tuple(t for t in (call.get("turn_servers") or ())
                               if isinstance(t, dict)),
            width=int(call.get("width", 1280)),
            height=int(call.get("height", 720)),
            fps=int(call.get("fps", 30)),
        ),
        files=FilesConfig(
            enabled=bool(files.get("enabled", True)),
            root=(Path(str(files["root"])).expanduser() if files.get("root")
                  else Path.home() / "Downloads" / "AIPI5"),
            # The environment wins over the file here, which is the opposite of
            # everywhere else in this module and is what the variable is for:
            # a one-off large transfer without editing YAML on a device with no
            # keyboard. Absent, `_max_upload_bytes` returns the default and the
            # file has its usual say.
            max_upload_bytes=(_max_upload_bytes()
                              if os.environ.get("AIPI5_FILE_MAX_UPLOAD_GB", "").strip()
                              else int(_positive(files.get("max_upload_gb", 2.0), 2.0,
                                                 "files.max_upload_gb") * 1024 ** 3)),
            reserve_bytes=int(_positive(files.get("reserve_gb", 2.0), 2.0,
                                        "files.reserve_gb") * 1024 ** 3),
            max_concurrent=max(1, int(files.get("max_concurrent", 2))),
        ),
        audio=AudioConfig(
            volume=max(0, min(100, int(audio.get("volume", 100)))),
        ),
        agent=AgentConfig(
            enabled=bool(agent.get("enabled", False)),
            # `_path`, not `_secret_path`: these are runtime sockets under
            # /run, created by systemd, and nothing about them is a credential.
            socket=Path(str(agent.get("socket",
                                      "/run/aipi5-agent/api.sock"))),
            helper_socket=Path(str(agent.get("helper_socket",
                                             "/run/aipi5-agent-helper.sock"))),
            max_steps=max(1, int(agent.get("max_steps", 24))),
            max_tool_calls=max(1, int(agent.get("max_tool_calls", 40))),
            max_runtime_s=_positive(agent.get("max_runtime_s", 900.0), 900.0,
                                    "agent.max_runtime_s"),
            max_tokens=max(1000, int(agent.get("max_tokens", 400_000))),
            approval_timeout_s=_positive(agent.get("approval_timeout_s", 300.0),
                                         300.0, "agent.approval_timeout_s"),
            poll_timeout_s=_positive(agent.get("poll_timeout_s", 20.0), 20.0,
                                     "agent.poll_timeout_s"),
            daily_run_limit=max(1, int(agent.get("daily_run_limit", 40))),
        ),
        assistant=AssistantConfig(
            llm_enabled=bool(assistant.get("llm_enabled", True)),
            retention_hours=_positive(assistant.get("retention_hours", 24.0), 24.0,
                                      "assistant.retention_hours"),
            wake_chime=bool(assistant.get("wake_chime", True)),
            tools=_tool_switches(assistant.get("tools")),
        ),
        source=source,
    )

    _check(settings)
    return settings


def _check(settings: Settings) -> None:
    """Invariants that span two sections, complained about once at startup."""
    # The specification is explicit that this display is 1280x800 and that the
    # old 1920x440 geometry must not be inherited. Not fatal — somebody may
    # genuinely have a different panel — but it is worth a line in the journal
    # rather than a UI that mysteriously does not fit.
    if (settings.display.width, settings.display.height) != (1280, 800):
        log.warning("display is configured as %dx%d; the UI is designed for 1280x800",
                    settings.display.width, settings.display.height)

    # A person who has just left has to stay gone for `frames_to_disappear`
    # frames before the timeout even starts. If that debounce is longer than
    # the timeout itself, the screensaver number in the file is not the delay
    # anybody experiences, and the difference is silent.
    debounce_s = settings.person.frames_to_disappear * settings.person.interval_ms / 1000
    if settings.screensaver.enabled and debounce_s > settings.screensaver.timeout_seconds:
        log.warning(
            "person_detection takes %.1fs to decide the room is empty, which is longer "
            "than the %.0fs screensaver timeout — the real delay is the sum, %.1fs",
            debounce_s, settings.screensaver.timeout_seconds,
            debounce_s + settings.screensaver.timeout_seconds)

    # The screensaver is the reason person detection exists on this device.
    # Asking for one without the other is legal and probably a mistake.
    if settings.screensaver.enabled and not settings.person.enabled:
        log.warning("the screensaver is enabled but person detection is not, so nothing "
                    "will ever bring it up or take it away")

    # The slideshow cannot run without a Google account, and the failure is
    # otherwise invisible: the day screensaver simply shows the clock, which
    # is also what a working device does at night. Said once at boot rather
    # than left for somebody to notice.
    # A floor above the ceiling is legal — the floor wins, deliberately — but
    # it is much more likely to be somebody having edited one and forgotten
    # the other, and the consequence is a cache that never comes down to the
    # size they asked for.
    if settings.photos.min_photos > settings.photos.max_photos:
        log.warning(
            "photos.min_photos (%d) is above photos.max_photos (%d). The floor "
            "wins — cleanup will not take the slideshow below %d photos — so "
            "the cache will sit above its own limit.",
            settings.photos.min_photos, settings.photos.max_photos,
            settings.photos.min_photos)

    if settings.screensaver.day_mode == "photos" and settings.photos.enabled \
            and not settings.photos.token_file.exists():
        log.info("no Google Photos authorisation at %s, so the daytime "
                 "screensaver will show the clock until ./scripts/"
                 "link-google-photos.sh has been run",
                 settings.photos.token_file)


# Used when there is no configuration file at all, so that a deployment which
# has lost its YAML still knows where San Jose's news comes from.
_DEFAULT_FEEDS = (
    "https://news.google.com/rss/search?q=San+Jose+OR+%22Santa+Clara+County%22"
    "+when:1d&hl=en-US&gl=US&ceid=US:en",
    "https://www.mercurynews.com/location/california/bay-area/santa-clara-county/feed/",
    "https://sanjosespotlight.com/feed/",
)


# Provider-specific key files are considered only after the matching
# environment variable. Values are never read from YAML.
#
# These names are explicit because a wildcard over `*.txt` would eventually
# read somebody's notes and try to authenticate with them. Naming them is
# better than the alternatives: a wildcard over `*.txt` would eventually read
# somebody's notes and try to authenticate with them, and pretending the file
# is not there would mean an assistant that cannot talk on a device where the
# credential is sitting in plain sight.
#
# Every one of these is in `.gitignore`. That is what keeps the specification's
# "never commit API credentials" true while still reading one from a file, and
# it is the part to check if this list is ever extended.
OPENAI_KEY_FILES = (
    "openai API.txt",
    "openai_api_key.txt",
    ".openai_key",
)
ANTHROPIC_KEY_FILES = (
    "anthropic API.txt",
    "anthropic_api_key.txt",
    ".anthropic_key",
)
KEY_FILES = OPENAI_KEY_FILES + ANTHROPIC_KEY_FILES

# What an OpenAI key looks like. Checked so that a file holding a shell export
# line, a JSON blob or somebody's note to themselves is rejected here — where
# the message can say which file was wrong — rather than at the API, where it
# comes back as a 401 that reads like the key has been revoked.
_KEY_PREFIXES = ("sk-",)


def _key_from_file(provider: str = "openai") -> tuple[str, Path | None]:
    """A key read off disk, and which file it came from.

    Reads the first non-empty line and strips it, so a file with a trailing
    newline — which every editor writes — works, and so does one with a
    comment line above the key.
    """
    # An explicitly named file is the only one considered. Falling through to
    # the defaults after it would mean a deployment that pointed a key-file
    # environment variable at the wrong path came up working anyway, on a key
    # from a file nobody had mentioned — which is exactly the sort of thing
    # that is discovered when the *other* key is rotated.
    if provider == "anthropic":
        file_env = "ANTHROPIC_API_KEY_FILE"
        names = ANTHROPIC_KEY_FILES
        prefixes = ("sk-ant-",)
    else:
        file_env = "OPENAI_API_KEY_FILE"
        names = OPENAI_KEY_FILES
        prefixes = _KEY_PREFIXES

    explicit = os.environ.get(file_env, "").strip()
    if explicit:
        candidates = [Path(explicit).expanduser()]
    else:
        candidates = [ROOT / name for name in names]

    for path in candidates:
        try:
            if not path.is_file():
                continue
            for line in path.read_text(encoding="utf-8").splitlines():
                candidate = line.strip()
                if not candidate or candidate.startswith("#"):
                    continue
                if not candidate.startswith(prefixes):
                    prefix_hint = "sk-ant-" if provider == "anthropic" else "sk-"
                    log.warning("%s does not look like a %s API key (it should "
                                "start with '%s'); ignoring it", path.name,
                                provider, prefix_hint)
                    break
                return candidate, path
        except OSError as exc:
            log.warning("cannot read %s: %s", path, exc)
    return "", None


def credentials(provider: str = "openai") -> str:
    """Return a provider key from its environment variable or key file.

    The environment first — that is what the systemd unit supplies and it is
    the form that leaves no copy on disk — then a key file beside the project.

    Two rules hold whichever way it arrives. The value is never written to a
    log, an error message or the settings page; `describe_credentials()` exists
    so that "is there a key, and where did it come from" can be answered
    without the key itself appearing anywhere. And every filename it can be
    read from is in `.gitignore`, so a credential in the project directory is
    still a credential outside source control.

    An empty string is a valid answer and means degraded mode: every Kodama
    command, the weather, the clock and the screensaver still work, and
    `preflight` says plainly in the journal that conversation does not.
    """
    env_name = ("ANTHROPIC_API_KEY" if provider == "anthropic"
                else "OPENAI_API_KEY")
    from_env = os.environ.get(env_name, "").strip()
    if from_env:
        return from_env
    return _key_from_file(provider)[0]


def describe_credentials(provider: str = "openai") -> dict:
    """Whether there is a key and where it came from — never what it is.

    The settings page and the startup log both want to say something about the
    credential, and neither may say the credential. `suffix` is the last four
    characters, which is the amount every provider's own dashboard shows: it is
    enough to tell two keys apart when swapping them and not enough to use.
    """
    env_name = ("ANTHROPIC_API_KEY" if provider == "anthropic"
                else "OPENAI_API_KEY")
    from_env = os.environ.get(env_name, "").strip()
    if from_env:
        return {"present": True, "source": env_name, "suffix": from_env[-4:]}
    key, path = _key_from_file(provider)
    if key:
        return {"present": True, "source": path.name if path else "file",
                "suffix": key[-4:]}
    return {"present": False, "source": None, "suffix": None}
