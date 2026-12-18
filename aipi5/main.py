"""AIPI5 — the voice loop.

Wake word → capture → transcribe → route → act or answer → speak. The shape is
AIA's, because AIA's is the one that was measured on this hardware and lands
inside the latency budget, and the parts that do the work here *are* AIA's:
`aia.audio.wake`, `aia.audio.capture`, `aia.audio.vad`, `aia.stt`,
`aia.tts.piper`, `aia.router.fast` and `aia.plugins.kodama` are imported and
used unchanged.

What this file adds is the fork the router's decline used to fall off the end
of. In AIA, an utterance nothing matched is repeated back — "You said: …" — and
that was M2's job, left undone. Here it goes to the configured model with tools, and comes
back as an answer, the weather, the news, a story, or a description of what the
camera can see.

Two paths, and the difference between them is the whole performance story:

    fast    wake → STT → phrase match (~9 ms) → Kodama/system → done
    slow    wake → STT → declined → Claude/OpenAI (+ tools) → reply → Piper

Run it:

    systemctl --user stop aia        # the microphone allows exactly one reader
    .venv/bin/python -m aipi5.main

Environment variables, all AIA's and honoured here for the same reasons:

    AIA_NO_WAKE=1     any speech is a command
    AIA_DEBUG=1       debug logging
    AIA_SAVE_AUDIO=1  keep captured utterances for diagnosis
    AIPI5_NO_UI=1     no web UI (the voice loop does not depend on it)
    AIPI5_NO_LLM=1    behave exactly like AIA — decline instead of answering
"""

from __future__ import annotations

import logging
import os
import signal
import sys
import time
from contextlib import ExitStack
from dataclasses import replace

from aipi5.core import aia_bridge, hardware, screen_settings

from aia.audio import wake as wake_mod
from aia.audio.capture import Microphone
# The confirmation prompt and the yes/no reader, taken from AIA rather than
# rewritten. `is_affirmative` in particular is not the two-line function it
# looks like: it compares Chinese by *sound*, because the same speaker saying
# the same 确定 came back simplified three times and traditional three times in
# one evening, and character matching therefore cancelled shutdowns that had
# been clearly authorised. Reimplementing that would mean rediscovering it.
from aia.main import CONFIRM_PROMPT, is_affirmative
from aia.audio.ducking import Ducker
from aia.audio.vad import Endpointer
from aia.core.state import Machine, State
from aia.plugins.base import Registry, Result
from aia.plugins.system import System
from aia.router.fast import FastRouter
from aia.stt import build as build_stt
from aia.tts.language import reply_language
from aia.tts.piper import Speaker
from aia.ui.history import ConversationLog
from aia.ui.retention import Retention

from aipi5 import __version__
from aipi5.calendar import BirthdayStore
from aipi5.call.server import CallServer
from aipi5.agent.pilot import HandPilot
from aipi5.core import volume as volume_control
from aipi5.agent.proxy import AgentProxy
from aipi5.assistant import SOURCES, ConsentDesk, Coordinator, EventLog
from aipi5.call.signaling import SignalingHub
from aipi5.call.tokens import TrustedDevices
from aipi5.core import config as config_mod
from aipi5.browser.launcher import BrowserLauncher
from aipi5.core import earcon
from aipi5.core import preflight
from aipi5.core.audio_priority import AudioPriority
from aipi5.core.housekeeping import Housekeeping
from aipi5.core.presence import Presence, PresenceTracker, ScreensaverPolicy
from aipi5.core.shutdown import ShutdownCountdown, countdown_and_run
from aipi5.files import FileStore, human_size
from aipi5.photos.capture import PhotoCapture
from aipi5.tools.prices import PriceService
from aipi5.games.manager import GameManager
from aipi5.games.voice import GameVoice
from aipi5.kodama.launcher import AIPI5Player, KodamaLauncher
from aipi5.llm import prompts
from aipi5.llm import create_client
from aipi5.llm.conversation import Conversation
from aipi5.llm.tools import ToolBox
from aipi5.photos.service import GooglePhotosService
from aipi5.screensaver import (DisplayPower, IdleHardware, ScheduleManager,
                               ScreensaverManager)
from aipi5.tools.clock import Clock
from aipi5.tools.news import NewsService
from aipi5.tools.story import instructions as story_instructions
from aipi5.tools.story import parse as parse_story
from aipi5.tools.weather import WeatherService
from aipi5.ui.dictation import Dictation, Heard
from aipi5.ui.server import WebUI
from aipi5.ui.state import UiState
from aipi5.vision.camera import Camera
from aipi5.vision.describe import VisionDescriber
from aipi5.vision.person_detection import PresenceWatcher, build as build_detector

log = logging.getLogger("aipi5")

# Reused from AIA verbatim, including the reasoning: a wake word that fires on
# silence otherwise loops — open a turn, wait out `max_wait_ms`, close it, open
# another — ducking and un-ducking the music on every pass.
EMPTY_TURN_REFRACTORY_S = 1.0

# What the News button asks the model for.
#
# There is no news page any more, so this is the whole of the report rather
# than a spoken companion to a list somebody could read at their own pace. It
# is still two sentences: reading fifteen headlines aloud takes about three
# minutes, and nobody stands in front of a screen for that. What a person
# wants from a button is what has actually happened, first.
NEWS_BRIEF = {
    "en": ("Give me a two-sentence spoken summary of the most important local "
           "news right now, most important thing first. This is read aloud and "
           "there is nothing on screen to look at, so do not read out a list "
           "of headlines."),
    "zh": ("用两句话说一下现在最重要的本地新闻，最重要的先说。这段话是要念出来的，"
           "屏幕上没有列表可看，所以不要一条一条念标题。"),
}

LISTENING_TEXT = {"en": "Listening…", "zh": "我在听…"}
CONFIRM_LISTEN = {"en": "Say yes or no…", "zh": "请回答“确定”或“取消”…"}

# What is said once a parked action has been answered. Short on purpose: the
# person has just heard the question and given their answer, and a paragraph
# explaining what they already know is a paragraph they cannot interrupt.
CONSENT_CANCELLED = {"en": "All right, I have left it alone.",
                     "zh": "好的，我没有做。"}
CONSENT_DONE = {"en": "Done.", "zh": "好了。"}
# Said when the thing was done but the part somebody is standing there waiting
# for did not happen. Ringing a phone whose notification failed still puts the
# call up — the app sees it if it is open — but "Done." to somebody watching a
# silent phone is the assistant reporting a success they can see is not one.
CONSENT_DONE_QUIETLY = {
    "en": "The call is up, but I could not get the notification to the phone.",
    "zh": "通话已经接通了，但是通知没能发到手机上。"}
CONSENT_FAILED = {"en": "I could not do that.", "zh": "我没能完成。"}
THINKING_TEXT = {"en": "Thinking…", "zh": "让我想想…"}

# What a request that could not be answered sounds like. One sentence, because
# the person is standing there and a paragraph of apology is worse than a short
# one.
TROUBLE = {"en": "Sorry, something went wrong.", "zh": "抱歉，出错了。"}
NO_LLM = {
    "en": "I can't have a conversation right now, but music and the weather still work.",
    "zh": "我现在不能聊天，不过音乐和天气还可以用。",
}

# Utterances that are a story request rather than a question. Matched loosely
# and only to change the model's register — a false positive costs a slightly
# longer answer, not a wrong action, which is why this can afford to be a
# substring check rather than another router.
_STORY_MARKERS = ("bedtime story", "tell me a story", "tell a story",
                  "read me a story", "another story", "讲个故事", "讲一个故事",
                  "睡前故事", "讲故事", "说个故事")


def setup_logging() -> None:
    logging.basicConfig(
        level=logging.DEBUG if os.environ.get("AIA_DEBUG") else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)-20s %(message)s",
        datefmt="%H:%M:%S",
    )
    for noisy in ("openwakeword", "numba", "urllib3", "httpx", "httpcore",
                  "openai", "anthropic"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def wants_story(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in _STORY_MARKERS)


class Assistant:
    """Everything that is built once, and the turn that uses it.

    A class rather than one long function because there are now four things
    that can start a turn — the wake word, a screen button, a spoken follow-up,
    and the confirmation prompt holding the floor — and they all need the same
    dozen objects. AIA could keep them as locals in `main()` because it had
    one entry point.
    """

    def __init__(self, settings):
        self.settings = settings
        self.aia = settings.aia_config()
        self.ui_state = UiState()
        # Words for the agent console, which is on a panel with no keyboard.
        # A rendezvous rather than a queue because it has an answer, and it
        # sits beside `ui_state` because it is filled by the same loop for the
        # same reason: there is exactly one reader of the microphone.
        self.dictation = Dictation()
        # The visible delay in front of powering off. Owned here rather than by
        # the web server because the voice loop is what starts it and the
        # screen only answers it.
        self.countdown = ShutdownCountdown()
        self.started = time.time()
        self.save_audio = os.environ.get("AIA_SAVE_AUDIO") == "1"

        # Started first, so a restart also expires whatever the last session
        # left behind and the sweep has happened before the first turn.
        self.history = ConversationLog(self.aia.retention.database)
        self.retention = Retention(self.aia.retention, self.history)
        self.retention.start()

        # ── voice, all of it AIA's ───────────────────────────────────
        self.stt = build_stt(self.aia.stt, self.aia.audio.target_rate)
        self.speaker: Speaker | None = None
        self.detector_wake = None
        self.endpointer = Endpointer(self.aia.audio, self.aia.vad)
        self.confirm_endpointer = Endpointer(
            self.aia.audio, replace(self.aia.vad,
                                    max_wait_ms=self.aia.vad.confirm_wait_ms))
        self.ducker = Ducker()
        # Everything that makes the assistant's own noise goes through this,
        # and it is the only thing that calls the ducker. See
        # `aipi5/core/audio_priority.py` for why a second caller would be a bug
        # that leaves the music paused forever with nothing in the log.
        self.audio = AudioPriority(self.ducker)
        self.machine = Machine(self.aia.target_latency_ms)

        # The output level. Built here rather than with the other services
        # below, because `SystemVolume` is one of the spoken commands and the
        # registry is assembled a few lines down. Never fatal: a device that
        # will not set its volume is slightly too loud, and that must not be a
        # device that will not start.
        self.volume = volume_control.VolumeControl(
            settings.audio.volume, settings.source)
        self.volume.apply_configured()

        # ── the command set: AIA's, plus a launcher and the games ────
        #
        # `AIPI5Player`, not `KodamaLite`: the same plugin without its `volume`
        # command, which claimed the phrases people say for the *room* and set
        # the music player's own level with them. See `aipi5/kodama/launcher.py`.
        self.player = AIPI5Player()
        self.launcher = KodamaLauncher(settings.kodama, self.player)
        # Opening a website is a spoken command and not a tool, for the reason
        # `open_kodama` is: starting an application in somebody's living room
        # has to be a person deciding. See `aipi5/browser/launcher.py`.
        #
        # **The agent is handed over late-bound**, because the proxy is built
        # thirty lines below and the command set has to exist before the
        # toolbox that reads it — the same reason `GameVoice` is given a
        # `lambda` here. It matters more than tidiness: without a proxy the
        # launcher starts a Chromium of its own, which is a window no hand can
        # drive, and that failure is silent from the room.
        self.browser = BrowserLauncher(
            settings.browser, agent=lambda: getattr(self, "agent", None))
        # `SystemVolume` first, and Kodama's `volume` withheld above, so
        # that "turn the volume to thirty" has exactly one answer: the sink
        # every application on this device meets at, which is the slider the
        # settings page calls *All applications*.
        plugins = [volume_control.SystemVolume(self.volume), self.player,
                   System()]
        if settings.kodama.enabled:
            plugins.append(self.launcher)
        if settings.browser.enabled:
            plugins.append(self.browser)
        if settings.games.enabled:
            # `lambda: self.games` rather than the manager itself, because the
            # manager needs a camera, a ducker and a screensaver manager and
            # none of the three exist yet — the command set is built first so
            # that the toolbox below can have the registry. Late binding here
            # is a smaller change than reordering four blocks of a startup
            # sequence that works.
            #
            # This is the command that makes the game playable at all: the
            # player has to stand out of arm's reach for the camera to see
            # them, so START is a button only somebody in the wrong place can
            # press. See `aipi5/games/voice.py`.
            # `getattr` rather than `self.games`, because `Registry` asks each
            # plugin for its commands as it is built and that happens before
            # the attribute exists.
            plugins.append(GameVoice(lambda: getattr(self, "games", None)))
        self.registry = Registry(plugins)
        self.router = FastRouter(self.registry, wake_words=self.aia.wake.variants)

        # ── what this project adds ───────────────────────────────────
        self.clock = Clock(settings.location.timezone)
        self.weather = WeatherService(settings.location, settings.weather)
        self.news = NewsService(settings.news)
        # Current prices, from a provider with a timestamp. Built
        # unconditionally: it needs no key and no configuration, and a device
        # that cannot reach the network says "I could not check" rather than
        # not offering the tool at all.
        self.prices = PriceService()
        self.camera = Camera(settings.camera)

        llm_off = (os.environ.get("AIPI5_NO_LLM") == "1"
                   or not settings.assistant.llm_enabled)
        self.llm = None if llm_off else create_client(
            settings.llm, config_mod.credentials(settings.llm.provider))
        self.vision = VisionDescriber(self.llm) if self.llm else None
        self.conversation = Conversation(settings.llm.context_turns,
                                         settings.llm.context_idle_s)

        # ── the remote video call ────────────────────────────────────
        #
        # Built unconditionally so the settings page can say why calling is off,
        # and started only when it is on. Nothing here touches a capture device:
        # the media is Chromium's on both ends, and this side does signalling,
        # authentication, and deciding who owns the Brio.
        self.call_hub = SignalingHub()
        self.call_devices = TrustedDevices(settings.call.devices)
        # The transfer folder, shared by both servers so a file the phone sent
        # is on the screen's list with nothing synchronising the two. Built
        # before the call server, which is handed it.
        self.files = FileStore(settings.files)
        self.files.start()
        self.birthdays = BirthdayStore()
        # The agent console, when the agent is installed. This is a socket path
        # and a timeout and nothing else — `aipi5-agent.service` owns the
        # runtime, under a user this process is not, and the assistant holds no
        # part of it. A restart of *this* service therefore costs the phone its
        # connection and none of its transcript, which matters because
        # "restart the assistant" is the commonest thing the agent is asked to
        # do. See aipi5/agent/runtime.py.
        self.agent = (AgentProxy(settings.agent.socket)
                      if settings.agent.enabled else None)
        # Where an everyday action that rings, sends, or cannot be taken back
        # waits for a person. Built before the toolbox, which holds it.
        #
        # Separate from the agent's approval desk, deliberately: that one gates
        # `patch_file` and `restart_service`, lives in another process under
        # another user, and costs one of the day's maintenance runs to reach.
        # Putting "ring my phone" through it would spend a run to make a phone
        # buzz. Both are answered the same way from the page, and the rule is
        # the same for both — the model asks the question and never decides
        # the answer. See `aipi5/assistant/consent.py`.
        # Both listeners put the question, and then its outcome, on the
        # Assistant page. Without them the desk was reachable only by voice:
        # the assistant asked "shall I ring it?" out loud and the panel showed
        # nothing to answer with, because the card is drawn from an `approval`
        # row and nothing published one. The agent's approvals have arrived
        # that way since the console existed; these are the local half.
        self.consent = ConsentDesk(on_change=self.publish_consent,
                                   on_done=self.publish_consent_outcome)

        #: Which everyday tools this deployment offers. A rollout order rather
        #: than a security boundary — see `TOOL_SWITCHES`.
        tool = settings.assistant.tool

        # The toolbox is built *here*, after the volume control, the calendar,
        # the consent desk and the agent proxy, rather than up beside the model
        # client where it used to sit. Everything in it is injected and half of
        # those objects did not exist thirty lines ago — a `ToolBox`
        # constructed early and patched afterwards is a toolbox that is briefly
        # wrong, during the startup sequence, which is exactly where a failure
        # is hardest to see.
        self.toolbox = ToolBox(
            weather=self.weather, news=self.news, clock=self.clock,
            camera=self.camera if settings.camera.enabled else None,
            vision=self.vision,
            registry=self.registry,
            # The API's own web search, for a current fact with no local
            # provider. Off unless the YAML says otherwise — see
            # `LLMConfig.web_search`.
            web_search=settings.llm.web_search,
            # Built above, and injected rather than reached for. The tool calls
            # `VolumeControl.set()` and `BirthdayStore.save()` directly, which
            # is what keeps "there is no path from model output to a shell or a
            # filesystem path" true of `aipi5/llm/tools.py`.
            #
            # Every one of these is `X if enabled else None`, and `ToolBox`
            # leaves a tool out of `schemas()` when the thing behind it is
            # None. So `assistant.tools` in the YAML is a rollout order — one
            # tool at a time, deployed and used for a day before the next —
            # expressed as which objects the toolbox is handed. It is *not* a
            # security boundary: what bounds a tool is the validation in its
            # handler. See `TOOL_SWITCHES` in `aipi5/core/config.py`.
            # Every local tool call becomes a row on the Assistant page.
            # See `publish_tool` and `SAID` in `aipi5/llm/tools.py`.
            on_tool=self.publish_tool,
            volume=self.volume if tool("volume") else None,
            birthdays=self.birthdays if tool("calendar") else None,
            # Where deleting a birthday — and, later, ringing a phone — waits
            # for a person. The model asks the question; it never decides the
            # answer. See `aipi5/assistant/consent.py`.
            consent=self.consent,
            # The three deterministic reminder messages, and nothing else.
            # `Schedule` lives in `aipi5-agent.service` because reboot
            # survival, retry and the delivery handshake with `Housekeeping`
            # all belong to one owner; a second copy here would be a second
            # file of reminders the phone never hears about.
            agent=self.agent if tool("reminders") else None,
            # Taking a picture and keeping it, which is not what the camera
            # already does. `describe_camera_image` borrows the camera for a
            # moment and lets tmpfs reclaim the file; this copies it into the
            # transfer folder the Files screen shows. Two tools because they
            # are two requests. See `aipi5/photos/capture.py`.
            photos=PhotoCapture(
                camera=self.camera if settings.camera.enabled else None,
                files=self.files) if tool("photos") else None,
            on_capture=self.publish_photo,
            # A price, or nothing. Never the model's memory: a remembered
            # price is months out of date and sounds exactly like a current
            # one to somebody standing in a kitchen. See
            # `aipi5/tools/prices.py`.
            prices=self.prices if tool("prices") else None,
            # The launchers, for `open_known_app` and nothing else. Both take
            # a value from an enum built in code — never a URL, a command or a
            # path — and the tool is refused outright on any turn whose
            # utterance did not ask for something to be opened or played. See
            # `asks_to_open`, and the rule at the top of `aipi5/llm/tools.py`
            # about the player starting on its own. The model may drive the player and may not start it
            browser=(self.browser if settings.browser.enabled
                     and tool("launch") else None),
            launcher=(self.launcher if settings.kodama.enabled
                      and tool("launch") else None),
            settings=settings,
        )

        # One door in, for all four ways of asking. The wake word and the
        # Listen button reach it through `submit_voice`, the compose box and
        # the phone through `submit_text`, and every one of them ends up in
        # `self.answer` with the same tools and the same policy. Before this,
        # typing a sentence made it `agent.ask` and started a maintenance run
        # with a 24-step budget to do something the voice loop does in one
        # call — and there was no way for anybody to know which of the two
        # they had reached.
        #
        # `self.events` is a presentation index and not a second transcript:
        # the 24-hour audible record is `self.history`, the agent's own record
        # is its mailbox, and both outlive it. See `aipi5/assistant/events.py`.
        #: Photographs taken during a turn, held until the reply has been
        #: published so that the sentence introducing one comes first. See
        #: `finish_turn`.
        self._pending_captures: list[tuple[str, str, dict, str]] = []
        self.events = EventLog()
        self.coordinator = Coordinator(events=self.events, respond=self.answer,
                                       agent=self.agent, consent=self.consent,
                                       speak=self.speak_delegated_answer,
                                       on_turn=self.toolbox.begin_turn,
                                       after_turn=self.finish_turn,
                                       detect=reply_language)
        # Late, because the coordinator needs the toolbox and the tool needs
        # the coordinator. The alternative is a `lambda` reaching for an
        # attribute that does not exist yet, which is the pattern used three
        # times above and is one indirection more than this needs.
        self.toolbox.delegate = (self.coordinator.delegate
                                 if settings.assistant.tool("delegate") else None)

        self.call = CallServer(settings.call, hub=self.call_hub,
                               devices=self.call_devices,
                               on_change=self.on_call_change,
                               files=self.files, agent=self.agent,
                               # So the phone's compose box goes through the
                               # same door as the microphone and the panel.
                               coordinator=self.coordinator)
        # The call server is built after the toolbox — it wants the agent
        # proxy and the file store — so the controller is handed over here
        # rather than at construction. It is the *same object* the panel's
        # button reaches, which is the whole point of extracting it: one
        # implementation of start-the-session, tell-the-page, send-the-push.
        # Both flags, not just the rollout switch. `call.enabled: false` turns
        # the calling subsystem off — the server does not listen — but the
        # controller object still exists and `phones()` still reads whatever
        # push subscriptions are on disk from when it was on. So the model was
        # offered `call_phone` on a device with calling disabled, and a stale
        # subscription would have been rung.
        self.toolbox.calls = (self.call.controller
                              if settings.call.enabled
                              and settings.assistant.tool("call") else None)
        #: What the call was doing last time we looked, so a transition can be
        #: acted on once rather than on every poll.
        self._call_live = False

        # ── presence and the screen ──────────────────────────────────
        self.tracker = PresenceTracker(settings.person.frames_to_appear,
                                       settings.person.frames_to_disappear)
        self.screensaver = ScreensaverPolicy(
            settings.screensaver.timeout_seconds,
            settings.screensaver.enabled,
            wake_grace_seconds=settings.screensaver.wake_grace_seconds,
            camera_timeout_seconds=(
                settings.screensaver.camera_timeout_seconds),
            display_off_seconds=settings.screensaver.display_off_seconds)
        # The daytime slideshow's photographs. Built unconditionally, started
        # only when it is on, and never fatal — the same shape as the call
        # server, and for the same reason: a settings page that can say "no
        # Google account" is worth more than one that shows nothing at all.
        self.photos = GooglePhotosService(settings.photos)
        # The one object that decides which screensaver, layered over the idle
        # policy above rather than replacing it. Section 26: two screensavers
        # that each decide for themselves whether it is their turn will both
        # believe it is, at 21:01.
        self.screen = ScreensaverManager(
            self.screensaver,
            ScheduleManager.from_config(settings.screensaver),
            photos_ready=lambda: self.photos.ready,
            day_mode=settings.screensaver.day_mode,
            night_mode=settings.screensaver.night_mode,
            timezone=settings.location.timezone)
        # The screen's half of the schedule: applies to the manager above and
        # writes the same `config/aipi5.yaml` the volume slider does, so a
        # boundary set with a finger survives a restart. See
        # `aipi5/core/screen_settings.py` for why a second *editor* of one
        # store is not the second *store* the old comment warned about.
        self.screen_settings = screen_settings.ScreensaverSettings(
            self.screen, settings.source)
        # Hand control's half of the camera. Built whether or not the agent is
        # installed -- it does nothing at all until something tells it a
        # browser is open, and that only ever comes from the agent.
        #
        # **After the screensaver manager, because it needs it.** Holding the
        # camera stops presence detection, so without the hold the idle timer
        # sees a room that has gone quiet and blanks the screen on somebody
        # who is standing right there reading a page.
        self.hands = HandPilot(
            self.camera if settings.camera.enabled else None,
            settings.motion,
            send=self._hand_gesture,
            screen=self.screen)
        self.watcher: PresenceWatcher | None = None
        # The two hardware idle stages. The watcher is passed as a callable
        # because it does not exist yet: it is built in `start()`, after the
        # camera has been opened. DisplayPower keeps both Chromium and the
        # physical output alive; the fitted panel disconnects ILITEK-TOUCH
        # when HDMI output power is cut, so the final stage is a black layer
        # which can still receive and consume the first wake-only touch.
        #
        # Off for an on-demand camera. That camera is already closed between
        # reads, and this stage's other half — reopening it on every touch so
        # presence can look again — is the always-on camera that mode removes.
        self.idle_hardware = IdleHardware(
            self.camera, lambda: self.watcher,
            enabled=(settings.screensaver.release_camera
                     and not settings.camera.on_demand))
        self.display_power = DisplayPower(
            enabled=settings.screensaver.power_off_display)

        # ── AI Motion games ──────────────────────────────────────────
        #
        # Built unconditionally so the Games page can say why a game will not
        # start, and holding nothing until somebody opens one: no camera, no
        # accelerator, no thread. That is section 32's Option B and section
        # 31's "request camera / release camera" — a device nobody is playing
        # on must not be keeping the Brio from the camera page.
        #
        # It is handed the three things a game borrows and must give back —
        # the camera, the ducker and the screensaver — rather than reaching for
        # them, so that everything a game takes is visible in one line here.
        self.games = GameManager(
            settings.games, motion_cfg=settings.motion,
            camera=self.camera, audio=self.audio, screen=self.screen,
            # The fourth thing a game borrows: her voice. The Yoga Coach reads
            # each pose's instruction aloud; `_game_speak` is late-bound
            # because the speaker is not built until `start()`.
            speak=self._game_speak,
            on_change=self.publish) if settings.games.enabled else None
        # The periodic maintenance, on its own clock rather than the voice
        # loop's. See `core/housekeeping.py` for the failure that caused it to
        # be moved out of there.
        self.housekeeping = Housekeeping(self, settings.weather.cache_seconds)
        self.web = WebUI(settings.display, state=self.ui_state,
                         history=self.history, info=self.system_info,
                         # The dedicated pages read these directly rather than
                         # through a turn: a weather page that had to wait for
                         # the voice loop to be idle would be blank whenever
                         # somebody was talking.
                         weather=self.weather, news=self.news,
                         camera=self.camera if settings.camera.enabled else None,
                         call=self.call, on_call_change=self.on_call_change,
                         countdown=self.countdown, files=self.files,
                         photos=self.photos, screen=self.screen,
                         screen_settings=self.screen_settings,
                         volume=self.volume,
                         agent=self.agent,
                         coordinator=self.coordinator,
                         dictation=self.dictation,
                         hands=self.hands,
                         games=self.games,
                         birthdays=self.birthdays,
                         # A touch on the screensaver has to reopen the camera,
                         # and it cannot wait for the voice loop to notice.
                         on_wake=self.wake_screen)
        self.report: preflight.Report | None = None
        # Filled in by `start()`; defaulted here so `verify()` and the settings
        # page are safe to call against an assistant that failed to finish
        # starting, which is exactly when somebody is looking at them.
        self._ui_started = False
        self._llm_ok = False
        self._llm_detail = ""

    # ── startup ──────────────────────────────────────────────────────

    def _game_speak(self, text: str) -> None:
        """Say a line on a game's behalf, and never at its expense.

        Non-blocking, and silent rather than fatal if the speaker is not up:
        the pose loop calls this, and a class that stops animating while the
        coach talks is worse than a class nobody hears.
        """
        speaker = getattr(self, "speaker", None)
        if speaker is None:
            return
        try:
            speaker.say(text, "en", blocking=False)
        except Exception:
            log.warning("a game could not be spoken for", exc_info=True)

    def start(self) -> bool:
        """Bring everything up. False only when something critical failed."""
        log.info("AIPI5 %s starting (AIA %s)", __version__, aia_bridge.version())

        if not self.stt.wait_ready():
            log.error("speech recognition (%s) is not usable — see the error above",
                      self.aia.stt.backend)
            self.stt = None  # type: ignore[assignment]

        self.speaker = Speaker(self.aia.tts)
        self.speaker.warm()

        self.detector_wake = wake_mod.build(self.aia.wake, self.aia.audio)

        # Built now rather than on the first wake word. The waveform costs a
        # few milliseconds to generate and the whole point of it is to be
        # immediate, so paying that on the first utterance would put the cost
        # exactly where it is least wanted.
        if self.settings.assistant.wake_chime:
            earcon.warm()

        if self.settings.camera.enabled:
            self.camera.open()

        # **On demand, there is no person detection.** It is the one reader
        # that never stops — twice a second, all day — so running it would
        # keep the camera open exactly as before. The opened camera above only
        # proves the Brio is there for the boot report; housekeeping closes it
        # `idle_close_seconds` later.
        #
        # Without presence, nothing reports the room going quiet, and the
        # screensaver's countdown only ever starts on activity. Starting it
        # here is what lets a device that boots and is never touched still
        # reach its idle screen; every touch, wake word and call restarts it.
        if self.settings.camera.on_demand:
            detector = None
            if self.settings.camera.enabled:
                log.info("person detection off: the camera runs only while "
                         "something is using it; the screen sleeps %.0fs after "
                         "the last touch or wake word",
                         self.settings.screensaver.wake_grace_seconds)
            self.screensaver.suppress(person_present=False)
        else:
            # Person detection needs the camera, so it is built after it and
            # only when there is one. A detector polling a camera that never
            # opened would run forever finding nothing and hold presence at
            # UNKNOWN, which looks exactly like a broken detector.
            detector = build_detector(self.settings.person)
        if detector is None:
            pass  # on demand: no watcher, see above
        elif self.camera.available() and detector.available():
            self.watcher = PresenceWatcher(
                self.camera, detector, self.tracker,
                self.settings.person.interval_ms, on_change=self.on_presence)
            self.watcher.start()
        elif self.settings.person.enabled:
            log.warning("person detection is configured but cannot run "
                        "(camera %s, detector %s)",
                        "ready" if self.camera.available() else "unavailable",
                        detector.name)

        ui_started = False
        if os.environ.get("AIPI5_NO_UI") != "1":
            ui_started = self.web.start()

        self._ui_started = ui_started

        # After the UI, because a call is useless without the screen that
        # answers it — and never fatal, for the same reason as everything else
        # optional here: an assistant that cannot take calls is still an
        # assistant.
        if self.settings.call.enabled:
            if not self.call.start():
                log.warning("remote calling is on but not listening: %s",
                            self.call.error)

        # Asked once, at startup, off the voice path. A model name the API does
        # not recognise is then a line in the boot log naming the model, rather
        # than an apology to the first person who speaks.
        self._llm_ok = False
        self._llm_detail = "conversation is turned off in the configuration"
        if self.llm is not None and self.llm.available:
            self._llm_ok, self._llm_detail = self.llm.probe()
            if not self._llm_ok:
                # Not fatal. Everything deterministic still works and the
                # screen says which model was refused.
                log.error("conversation will not work: %s", self._llm_detail)
        elif self.llm is not None:
            self._llm_detail = self.llm.error or "no client"

        # The slideshow's cache, and the thread that fills it. Started after
        # the UI so a first sync cannot delay the screen coming up, and never
        # fatal: no Google account means the daytime screensaver shows the
        # clock, which is a working device rather than a broken one.
        if self.settings.photos.enabled:
            self.photos.start()

        # The weather is fetched once at boot rather than on the first draw, so
        # the screensaver has something on it the moment it first appears
        # instead of a dash that fills in ten seconds later.
        self.refresh_weather()

        # Section 25's three lines, and the reason they are three: at 23:00
        # with the wrong screen up, the questions are which timezone the Pi
        # believes it is in, what time it thinks it is, and what it concluded.
        # Any two without the third leaves it open.
        self.screen.log_startup()

        self.publish()
        # Last, so it never runs against a half-built assistant.
        self.housekeeping.start()
        return self.stt is not None

    def verify(self, mic) -> "preflight.Report":
        """The section 31 checks, run once the capture stream is actually open.

        Separate from `start()` and called after it for one reason: the
        microphone is the first thing on the critical list and there is no
        honest way to check it before the stream exists. Reporting it from
        `start()` would mean either a check that always fails or one that
        reports on a device it has not opened, and the second is the sort of
        green tick that makes a boot log worth less than no boot log.
        """
        self.report = preflight.run(
            self.settings,
            mic=mic,
            stt=self.stt,
            speaker=(self.speaker is not None, ""),
            camera=(self.camera.available(), self._camera_detail()),
            detector=((True, "off — the camera is on demand; the screen "
                       "sleeps after the last touch or wake word")
                      if self.settings.camera.on_demand
                      else (self.watcher is not None, "")),
            llm=(self._llm_ok, self._llm_detail or ""),
            wake=self.detector_wake,
            ui_started=self._ui_started,
            call=self._call_status(),
            files=self._files_status(),
            photos=self._photos_status(),
        )
        self.publish()

    def _photos_status(self) -> tuple[bool, str]:
        """Whether the daytime slideshow has anything to show, and why not.

        Four distinguishable states and they need different answers from
        somebody standing at the device: no OAuth client is a trip to the
        Cloud console, no authorisation is one ssh command, nothing picked is
        a QR code on the panel, and a cache with photographs in it is fine.
        Collapsing them into "photo slideshow: not ready" would leave the one
        question this line exists to answer unanswered.
        """
        described = self.photos.describe()
        auth = described["auth"]
        cache = described["cache"]
        if cache.get("error"):
            return False, str(cache["error"])
        if cache["photos"]:
            return True, (f"{cache['photos']} photos cached "
                          f"({cache['bytes'] / (1024 * 1024):.0f} MB) in "
                          f"{cache['root']}")
        if not auth["client_present"]:
            return False, (f"no Google OAuth client at {auth['client_file']} — "
                           f"see ./scripts/link-google-photos.sh")
        if not auth["authorised"]:
            return False, ("not authorised — run "
                           "./scripts/link-google-photos.sh over ssh")
        return False, ("connected, but no photos chosen yet — Settings → "
                       "Choose Photos on the screen")

    def _files_status(self) -> tuple[bool, str]:
        """Whether the phone can send files here, and where they land.

        Names the folder and the free space, because "file transfer ok" is not
        what somebody needs on the day the SD card is full — the number is.
        """
        if not self.files.ready:
            return False, self.files.error or "not available"
        storage = self.files.storage()
        return True, (f"{self.files.root} — {human_size(storage['free'])} free, "
                      f"{len(self.files.listing())} file(s)")

    def _call_snapshot(self) -> dict:
        """The hub's state, plus whether a phone could be rung.

        The hub deliberately knows nothing about notifications — it moves JSON
        between two seats — so this is where the two facts meet. The screen
        needs both: `state` to draw the call, and `can_ring` to decide whether
        to offer a dialler at all. A button that cannot work is worse than no
        button, because its failure is one the person has no way to read.
        """
        snapshot = self.call_hub.snapshot()
        try:
            snapshot["can_ring"] = bool(
                self.settings.call.enabled
                and self.call.subscriptions.names()
                and self.call.push.keys.available)
        except Exception:  # noqa: BLE001
            snapshot["can_ring"] = False
        return snapshot

    def _call_status(self) -> tuple[bool, str]:
        """Whether a phone could ring this device, and where from.

        Names the address, like the camera check names its node, because "calls
        ok" without one is the line somebody reads on the day the tailnet is
        down and the phone is being pointed at a LAN address that no longer
        works from outside the house.
        """
        if not self.settings.call.enabled:
            return True, "disabled in the configuration"
        if not self.call.error and self.call.url:
            paired = len(self.call_devices)
            return True, (f"{paired} phone(s) may call, at {self.call.url}"
                          if paired else f"listening at {self.call.url}")
        return False, self.call.error or "not listening"

    def _camera_detail(self) -> str:
        """Which camera, on which node — or why there is none.

        Worth the four lines because the camera is now a USB device that can
        move between nodes, and "camera ok" without a name is the line somebody
        reads on the day the assistant is describing the view out of the wrong
        one.
        """
        described = self.camera.describe()
        if not described["running"]:
            return self.camera.error or ""
        return (f"{described['name']} on {described['device']} "
                f"at {described['still']}")
        return self.report

    # ── the screen ───────────────────────────────────────────────────

    def on_presence(self, event) -> None:
        """Called from the detector thread. Must not block."""
        self.screensaver.presence_changed(event)
        self.publish()

    def wake_screen(self, why: str = "a touch") -> None:
        """Somebody is here. Take the screen back and start looking again.

        Called from the HTTP thread a touch arrives on, and safe to call from
        anywhere: everything it does is idempotent. `publish` is what actually
        reopens the camera — see `_reconcile_camera` — so this stays one line of
        policy and one of publication rather than a second copy of the handoff.
        """
        if self.screensaver.showing:
            # Only on the edge. This runs on every turn as well as every touch,
            # and a line per wake word would bury the journal.
            log.info("waking the screen: %s", why)
        self.screensaver.suppress(
            person_present=self.tracker.state is Presence.PERSON_PRESENT)
        self.publish()

    def _hand_gesture(self, gesture: str, at: dict | None) -> None:
        """The pilot's one way out, and the only thing it knows about the agent.

        Here rather than inside `HandPilot` so that module owns no transport:
        it can be tested with a list for a socket, and the rule that only the
        assistant holds credentials stays where every other agent path keeps
        it. Called from the pose thread, thirty times a second at most.
        """
        if self.agent is None:
            return
        self.agent.say({"type": "agent.gesture", "gesture": gesture,
                        "at": at})

    def on_call_change(self) -> None:
        """The call state moved. Called from an HTTP handler; must not block.

        This is the whole of the requirement's audio-and-hardware-priority
        section, and it is deliberately in one place rather than spread across
        the things it affects. A call outranks everything: the music pauses,
        the assistant stops speaking, and the wake word stops firing — the last
        because the Brio microphone is now carrying a conversation into a
        speaker in the same room, and a wake word that triggers on the caller's
        voice would have the assistant talking over them.

        The camera is lent here as well as by the handler that answers an
        incoming call (`_call_post` in `aipi5/ui/server.py`), and `lend` is
        idempotent precisely so both may. The answer handler cannot be the only
        place: **an outgoing call is not answered on this device.** The phone
        taps a notification and POSTs `/call/v1/pickup`, the hub moves to
        `connecting`, and the Pi's page then opens `getUserMedia` on a camera
        this process is still holding — `NotReadableError: Could not start
        video source`, on the one path where nobody here ever said "answer".
        Lending before `publish` is what keeps the order right: the page cannot
        learn the call is live until after the device is free.

        It is taken back here too, because by then the only thing that knows
        the call is over may be the phone.
        """
        live = self.call_hub.live
        if live == self._call_live:
            self.publish()
            return
        self._call_live = live

        if live:
            # Before anything else, and before the state is published: the
            # browser at the other end of `publish` opens the Brio the moment
            # it sees this.
            self.camera.lend("a video call")
            # Section 19: a call outranks either screensaver, and it has to be
            # decided here rather than only in the page. Presence is the
            # camera's opinion of the room *this* device is in, and during a
            # call the person worth showing the screen to is at the other end
            # of it — a caller who steps out of the Brio's view must not come
            # back to a slideshow drawn over the person they are talking to.
            self.screen.hold("a call")
            # The floor, held for the duration. `AudioPriority` counts holders,
            # so this nests correctly with a turn that was already in progress
            # rather than fighting it for the ducker.
            self.audio.acquire()
            _silence_tts()
            log.info("a call has the floor: music paused, wake word suspended")
        else:
            # The first attempt nearly always fails — the browser has not
            # finished with the device yet — so this arms a retry rather than
            # reporting success. The idle path finishes the job; see
            # `Camera.reclaim`. Saying "camera reclaimed" here regardless was
            # how a dead camera looked like a clean shutdown in the journal.
            back = self.camera.reclaim()
            self.audio.release()
            # The idle countdown applies again — from now, not from whenever
            # the room last emptied, because `ScreensaverPolicy.suppress`
            # restarts it. A call that just ended is activity.
            self.screen.release("a call")
            self.screensaver.suppress(
                person_present=self.tracker.state is Presence.PERSON_PRESENT)
            log.info("the call is over: audio restored, camera %s",
                     "reclaimed" if back else "still being released")

        self.publish()

    def refresh_weather(self) -> bool:
        """Republish the weather. False when there is none to publish.

        The return value is what lets housekeeping retry on a short interval
        after a failure instead of the long cache one — see `WEATHER_RETRY_S`.
        """
        weather = self.weather.current()
        self.ui_state.update(weather=weather.as_dict() if weather else None)
        return weather is not None

    def recheck_degraded(self) -> None:
        """Clear a startup warning that has stopped being true.

        `self.report` is built once, by `verify()`, at boot. Everything on the
        degraded banner across the top of the screen therefore describes the
        moment the assistant started and never changes — so a Pi that booted
        before its network came up says "model provider unavailable" until it is
        restarted, hours after the model started answering again. Measured:
        the API blocked at startup, unblocked a minute later, and the banner
        still there with the model reachable.

        Only the configured provider is re-probed, deliberately. It is the
        check whose failure is purely a network condition and whose probe is
        one cheap request.
        A camera or a microphone that was missing at boot is a physical change
        with its own recovery path, and re-running the whole preflight from a
        background thread would mean opening capture devices underneath the
        code already using them.
        """
        if self.report is None:
            return
        for check in self.report.checks:
            if check.ok or check.critical or check.name != self.settings.llm.name:
                continue
            if self.llm is None or not self.llm.available:
                return
            ok, detail = self.llm.probe()
            if ok:
                check.ok, check.detail = True, detail
                self._llm_ok, self._llm_detail = True, detail
                log.info("%s is answering again (%s); clearing the "
                         "degraded banner", self.settings.llm.name, detail)
            return

    def publish(self, **extra) -> None:
        """Push the current state to whatever the screen polls."""
        # A QR code waiting to be scanned outranks the idle timeout. Section
        # 19 lists an important system dialog among the things that suppress
        # the screensaver, and this is one: somebody who put the code up and
        # walked off to fetch their phone must not come back to a clock.
        # Released the moment the pick finishes, times out, or is cancelled.
        if self.photos.pick_waiting():
            self.screen.hold("choosing photos")
        else:
            self.screen.release("choosing photos")

        call = self._call_snapshot()
        # `ringing` is earlier than `live`: the trusted phone has reached the
        # Pi, but the browser has not answered yet. Light the physical panel at
        # that first state without waking the camera; the live transition below
        # will lend the camera only after answer.
        screen = self.screen.snapshot(
            display_attention=call.get("state") == "ringing")
        # Remove the black sleep layer first, so a wake touch becomes visible
        # before reopening the slower USB camera. On the way to idle the
        # booleans turn true in the opposite order: camera at 1 min, black
        # display at 30 min.
        self.display_power.screen_changed(screen["display_off"])
        self.idle_hardware.camera_changed(screen["camera_idle"])
        self.ui_state.update(
            assistant=self.machine.state.value,
            presence=self.tracker.state.value,
            # Two fields for one decision, and the boolean keeps its old name
            # because that is what the page has always read. `screensaver_mode`
            # is the new half — `active`, `day-photos` or `night-weather`.
            screensaver=screen["showing"],
            screensaver_mode=screen["mode"],
            # The 30-minute stage. The page turns its existing full-screen
            # screensaver entirely black, but keeps it as the touch target.
            display_off=screen["display_off"],
            kodama_running=self.player.available(),
            degraded=self.report.degraded if self.report else [],
            call=call,
            # Two fields, so a page that is *not* on the game can notice that
            # it should be — the same job `call` does when the phone rings,
            # and needed for the same reason: a game started by voice has to
            # bring the screen with it, because the person who started it is
            # standing too far away to navigate there. Everything else about a
            # game goes over `/api/game/stream`, which only the game page
            # opens; this poll runs twice a second on every page.
            game=self.games.brief() if self.games else None,
            # None almost always, and the one moment it is not is the only
            # moment the screen may stop the device powering off.
            shutdown=self.countdown.payload(),
            **extra,
        )

    def system_info(self) -> dict:
        """The settings page, built fresh on every request."""
        return {
            "aipi5": {"version": __version__, "aia": aia_bridge.version(),
                      "uptime_s": round(time.time() - self.started),
                      "config": str(self.settings.source or "defaults")},
            "display": {"width": self.settings.display.width,
                        "height": self.settings.display.height},
            # What the device physically is: board, temperature, memory, disk.
            # On `/api/system` rather than a route of its own, because the
            # settings page already polls this one every four seconds for the
            # same screen and a second endpoint would be a second request for
            # it. Never raises — see `aipi5/core/hardware.py`.
            "hardware": hardware.snapshot(),
            "location": self.settings.location.label,
            "stt": self.stt.describe() if self.stt else {"engine": "not started"},
            "tts": self.speaker.describe() if self.speaker else [],
            "llm": self.llm.describe() if self.llm else {"available": False},
            "credentials": config_mod.describe_credentials(
                self.settings.llm.provider),
            "audio_priority": self.audio.describe(),
            # One PipeWire sink sits after every playback stream, so this is
            # the level for games, calls, Kodama-Lite, browser media and both
            # assistant voices—not a separate TTS preference.
            "volume": self.volume.describe(),
            "camera": self.camera.describe(),
            "presence": self.watcher.describe() if self.watcher
            else {"backend": "not running", "state": self.tracker.state.value},
            "screensaver": self.screen.describe(),
            # Whether the camera is released right now, and whether it is
            # supposed to be. Beside the camera and the detector it moves, so a
            # dark camera light and a parked detector have one explanation to
            # read rather than three to correlate.
            "idle_hardware": self.idle_hardware.describe(),
            "display_power": self.display_power.describe(),
            "photos": self.photos.describe(),
            # Visible because a stalled housekeeping thread is exactly the
            # kind of failure that otherwise shows up only as "the camera
            # never came back" days later.
            "housekeeping": self.housekeeping.describe(),
            "conversation": self.conversation.describe(),
            "kodama": {"running": self.player.available(),
                       "service": self.settings.kodama.service},
            "browser": self.browser.describe(),
            "call": self.call.describe(),
            "files": self.files.describe(),
            # None when the agent is not installed, which the settings page
            # shows as "not installed" rather than as a broken agent.
            "agent": ({"enabled": True, "socket": str(self.agent.socket_path),
                       "reachable": self.agent.available()}
                      if self.agent is not None else {"enabled": False}),
            "checks": self.report.as_dict() if self.report else {},
        }

    # ── the slow path ────────────────────────────────────────────────

    def answer(self, text: str, language: str) -> str:
        """What to say to an utterance the router declined.

        The whole of the LLM integration is here, and it is short on purpose:
        assemble the facts the device already knows, pick a register, send,
        speak what comes back. Everything that could go wrong has been pushed
        into the configured model client, which never raises and always returns
        a sentence.
        """
        if self.llm is None or not self.llm.available:
            return NO_LLM.get(language, NO_LLM["en"])

        forgot = self.conversation.begin_turn()
        if forgot:
            log.info("starting a fresh conversation")

        moment = self.clock.as_dict()
        facts = {
            "time": moment["time"],
            "date": moment["date"],
            "kodama_running": self.player.available(),
        }
        system = prompts.with_facts(self.settings.location.label, language, facts)

        if wants_story(text):
            # A story is a different register and a different length, so it is
            # asked for as its own instruction rather than as a conversational
            # turn with a hint. The rules it is generated under are in
            # `aipi5/tools/story.py` where they can be read as a list.
            request = parse_story(text, language,
                                  self.settings.story.default_minutes,
                                  self.settings.story.max_minutes)
            log.info("bedtime story: %r, about %.1f minutes",
                     request.subject or "anything", request.minutes)
            system = system + "\n\n" + prompts.STORY_MODE
            self.conversation.user(story_instructions(request))
        else:
            self.conversation.user(text)

        reply = self.llm.respond(self.conversation, system, self.toolbox)
        self.conversation.trim()

        if reply.tool_calls:
            log.info("used %s", ", ".join(reply.tool_calls))
        if not reply:
            log.warning("no answer (%s)", reply.error)
            return _cannot(reply.error, language)

        log.info("llm %.0f ms: %r", reply.ms, reply.text[:100])
        # A camera description reached the screen through the tool result; the
        # spoken reply is the model's summary of it, and both belong on the
        # display. The description is what the tool put there.
        #
        # The picture goes with it. Section 19 asks for the description on the
        # display; what the Talk page now shows is the photograph the
        # description was made from, and the only thing that knows which of the
        # files on tmpfs that is, is the camera that just wrote it.
        if self.vision is not None and "describe_camera_image" in reply.tool_calls:
            taken_at = self._last_capture_at()
            self.ui_state.describe_camera(self.vision.last_description, taken_at)
            # And into the Assistant page's transcript, which reads the event
            # stream rather than `ui_state`. Queued rather than published: this
            # is inside the turn, and the sentence that introduces the picture
            # has not been published yet. See `finish_turn`.
            if taken_at is not None:
                self.queue_capture(str(taken_at))
        return reply.text

    #: The longest delegated answer worth reading out loud. Above this it is
    #: on the screen and the person can read it — speech is linear, cannot be
    #: skimmed, and cannot be interrupted without the wake word.
    DELEGATED_SPEAK_CHARS = 320

    def speak_delegated_answer(self, text: str, run_id: str = "") -> None:
        """Read out a finished maintenance answer, when that makes sense.

        Three conditions, and every one of them exists because the failure it
        prevents was easy to walk into:

        **Short enough to hear.** A run that read a journal comes back with
        paragraphs. Spoken, that is a minute during which the music is ducked
        and nobody in the room can interrupt.

        **Somebody still there.** A run started twelve minutes ago finished
        into an empty kitchen more often than not, and a device that talks to
        an empty room at eleven at night is a device people unplug.

        **Nothing else using the audio.** A call, a game and a bedtime story
        all own the speaker, and cutting into any of them with the answer to a
        question asked before they started is worse than not answering.

        The transcript has the answer either way. This is the extra, and when
        it is declined the reason goes in the log rather than nowhere.
        """
        text = (text or "").strip()
        if not text:
            return
        if len(text) > self.DELEGATED_SPEAK_CHARS:
            log.info("run %s answered in %d characters; leaving it on the "
                     "screen", run_id or "?", len(text))
            return
        if self.speaker is None:
            return
        if self.call is not None and self.call.hub.live():
            log.info("run %s finished during a call; leaving it on the screen",
                     run_id or "?")
            return
        if self.games is not None and self.games.active:
            log.info("run %s finished during a game; leaving it on the screen",
                     run_id or "?")
            return
        if self.tracker.state is not Presence.PERSON_PRESENT:
            log.info("run %s finished with nobody in the room; "
                     "leaving it on the screen", run_id or "?")
            return

        language = reply_language(text, fallback="en")
        log.info("speaking the answer to run %s", run_id or "?")
        # `say` records it. Doing it here as well wrote every spoken
        # delegated answer into the 24-hour audible log twice, which reads as
        # an assistant that repeated itself.
        say(self, text, language)

    def publish_fast_turn(self, said: str, reply: str, intent=None) -> None:
        """Put a fast-path command in the shared transcript. Never raises.

        The router answers "pause", "next" and "open YouTube" in about nine
        milliseconds without a network, which is the whole point of it — and it
        answers them *before* the coordinator, so none of them reached the
        event log. The Assistant page reads only that log, deliberately, to
        avoid drawing the spoken turns twice from `/api/feed`. The result was a
        page called unified on which the fastest and most-used commands on the
        device left no trace at all: somebody says "next", the music changes,
        and the transcript shows the weather question from five minutes ago.

        Published together at the end rather than the user row first, because
        by here the whole turn is known and there is nothing to interleave —
        the model path is the one that needs its question on screen while it
        thinks.
        """
        try:
            self.events.publish("user", "voice", text=said)
            if intent is not None:
                self.events.publish("tool", "voice", ok=True,
                                    tool=intent.command.name,
                                    text=intent.command.describe("en"))
            if reply:
                self.events.publish("assistant", "voice", text=reply)
        except Exception:
            log.exception("could not put the spoken command in the transcript")

    def publish_consent(self, pending) -> None:
        """Draw the card, or take it away. Never raises.

        The same two rows the agent's approvals use, so the page has one
        renderer and one Yes/No control for both -- see `translate` in
        `aipi5/assistant/coordinator.py`. Which desk a token belongs to is
        decided by the token itself, in `answer_approval`.
        """
        try:
            if pending is None:
                self.events.publish("approval", "system", text="",
                                    meta={"gone": True, "outcome": ""})
                return
            self.events.publish("approval", "system", text=pending.question,
                                meta={"token": pending.token,
                                      "detail": pending.detail})
        except Exception:
            log.exception("could not put the question on the page")

    def publish_consent_outcome(self, said: str, allowed: bool,
                                ok: bool) -> None:
        """What came of it, once it has actually come of it.

        Nothing for a no: the row for that is the card disappearing, and a
        transcript line about something that did not happen is noise on a
        panel that is read from across a room.
        """
        if not allowed or not said:
            return
        # "system", not the way the answer arrived. The desk does not know
        # whether somebody said yes or pressed it, and this row is about the
        # action rather than about who authorised it.
        self.publish_tool("consent", ok, "system", said)

    def publish_tool(self, name: str, ok: bool, source: str,
                     said: str = "") -> None:
        """One row of the shared transcript per local tool call.

        The name, whether it worked, and a fixed phrase — never the arguments
        and never the result. `AssistantEvent` refuses both anyway; the reason
        it refuses them is that this transcript is a presentation index shown
        on a panel in a living room, and a tool result is where the contents of
        somebody's calendar would arrive in it.

        The agent's tools have appeared here since the coordinator existed and
        the short loop's had not, so the page showed "checked the disk" for a
        maintenance run and a bare sentence for a volume change. On a device
        whose faults are reported as "it did something strange yesterday", what
        it *did* is the question being asked.
        """
        try:
            self.events.publish("tool", source if source in SOURCES else "system",
                                tool=name, ok=bool(ok), text=said)
        except Exception:
            log.exception("could not put %s in the transcript", name)

    def publish_photo(self, saved: dict) -> None:
        """Put a photograph that was kept into the conversation.

        Two channels, because two pages read different things. The camera page
        and the home screen watch `ui_state`, where the picture and the
        sentence about it move together under one id — a page that received
        them separately showed the previous photograph under the current answer
        for one poll interval, which is why `describe_camera` sets all three at
        once. That was measured on the panel.

        The Assistant page reads the event stream, and there the picture is
        *queued* rather than published. The reason is the same ordering
        problem seen from the other side: this runs inside the model's turn, so
        publishing here would put the photograph above the sentence that
        introduces it. `finish_turn` drains the queue after the reply has been
        published, which makes it "here is what I can see", then the picture,
        every time rather than most times.

        What differs from a description is the sentence. A description is the
        answer to a question; this is a receipt — the filename, because that is
        what somebody will look for on the Files screen, and because the device
        chose it rather than the person.
        """
        name = str(saved.get("filename", ""))
        text = f"Saved as {name}" if name else "Saved."
        self.ui_state.describe_camera(text, saved.get("taken_at"))
        self.queue_capture(str(saved.get("token", "")), text,
                           {"filename": name} if name else None)

    def queue_capture(self, token: str, text: str = "",
                      meta: dict | None = None) -> None:
        """Hold a picture until the turn that produced it has been answered.

        The source is read *now*, while the turn is still running, rather than
        when the queue is drained: it is a fact about who asked. Every capture
        used to be published as `voice`, so a photograph asked for from the
        compose box was attributed to somebody speaking — a small untruth about
        who did what, on a panel several people share.
        """
        if not token:
            return
        source = self.toolbox.source if self.toolbox is not None else "voice"
        self._pending_captures.append(
            (token, text, meta or {}, source if source in SOURCES else "voice"))

    def finish_turn(self) -> None:
        """Everything that must happen after a reply has been published.

        Handed to the coordinator as `after_turn`, so it runs on every one of
        the four ways in and runs in a `finally` — a turn that raised must not
        leave a launch permission standing or a photograph queued for whatever
        gets asked next.
        """
        self.toolbox.end_turn()
        pending, self._pending_captures = self._pending_captures, []
        for token, text, meta, source in pending:
            try:
                self.events.publish("capture", source, capture=token,
                                    text=text, meta=meta)
            except Exception:
                log.warning("could not publish a capture", exc_info=True)

    def _last_capture_at(self) -> float | None:
        """When the newest still was taken, or None if there is not one.

        A token, not a path. It is what the page hangs off
        `/api/camera/capture?t=` to stop Chromium drawing the previous
        photograph under the current answer — see `_camera_capture` in
        `aipi5/ui/server.py`.
        """
        still = self.camera.last_capture
        return still.taken_at if still is not None else None

    # ── shutdown ─────────────────────────────────────────────────────

    def close(self) -> None:
        """Release everything, on any exit path, from any point in `start()`.

        Every entry is guarded individually and several are guarded against the
        thing not existing at all, because `start()` can fail at any line and
        this runs from `main()`'s `finally` regardless of how far it got.
        systemd papers over the difference by killing the whole cgroup;
        `python -m aipi5.main` by hand, which the README documents, does not —
        and a Piper process or a Hailo device left held is the kind of thing
        that makes the *next* start fail for an unrelated-looking reason.
        """
        for name, closer in (
            # First. It hangs up, which releases whatever is polling and lets
            # the phone show "call ended" instead of timing out — and it is the
            # only thing here somebody on the other end of is waiting on.
            ("call", self.call.stop),
            # Before the hardware it touches, so a tick cannot land on a
            # camera or a weather session that is being closed underneath it.
            ("housekeeping", self.housekeeping.stop),
            # Never leave the physical panel powered down after the process
            # that owns its touchscreen wake endpoint has gone away.
            ("display", lambda: self.display_power.screen_changed(False)),
            # Before the camera and before presence, because a game holds both
            # the Brio and a configured model on the accelerator and gives them
            # back through here. Closing the camera first would leave the pose
            # thread reading a released handle, and leaving the game until
            # after `presence` would have the detector reopening a camera the
            # game is about to hand back.
            ("games", lambda: self.games and self.games.close()),
            ("presence", lambda: self.watcher and self.watcher.stop()),
            ("camera", self.camera.close),
            ("wake", lambda: self.detector_wake and self.detector_wake.close()),
            ("stt", lambda: self.stt and self.stt.close()),
            ("speaker", lambda: self.speaker and self.speaker.close()),
            # Before the model client, so the bridge thread is not left
            # long-polling the agent while everything under it is torn down.
            ("coordinator", self.coordinator.close),
            ("prices", self.prices.close),
            ("llm", lambda: self.llm and self.llm.close()),
            ("weather", self.weather.close),
            ("news", self.news.close),
            # Before the web server, so a sync in flight cannot be writing
            # into the cache the page is still being served from.
            ("photos", self.photos.stop),
            ("web", self.web.stop),
            ("retention", self.retention.stop),
            # Last, so anything the final turn queued is written before the
            # database connection goes.
            ("history", self.history.close),
        ):
            try:
                closer()
            except Exception:
                log.debug("closing %s failed", name, exc_info=True)


def _silence_tts() -> None:
    """Cut off whatever the assistant is saying, right now.

    `Speaker` has no `stop` — it has `say` and `wait`, because until now
    nothing ever wanted a reply to end early. A call does: the sentence in
    progress is about to be played into a room where two people are talking to
    each other, and waiting politely for it to finish is several seconds of the
    assistant over the top of a conversation.

    `sd.stop()` on the module AIA is already using, which is the same PortAudio
    instance in the same process. Deliberately *not* `sd._terminate()` /
    `_initialize()`: `aia/tts/piper.py` documents at length that rebuilding
    PortAudio to fix output also destroys the input stream this process holds,
    and a call that killed the microphone would take the assistant with it.
    Stopping a playback stream does no such thing.
    """
    try:
        import sounddevice as sd
        sd.stop()
    except Exception:
        log.debug("could not stop playback for a call", exc_info=True)


def _cannot(error: str, language: str) -> str:
    """A failed request, as one spoken sentence.

    The specific reason is deliberately not read out. "The API does not
    recognise the model 'gpt-5.6-luna'" is exactly right for the journal and
    means nothing to somebody standing in a kitchen; it is on the screen and in
    the log, and what they hear is what they can do about it.
    """
    if "key" in error or "rate limit" in error or "quota" in error:
        return ("I can't reach my language model right now."
                if language == "en" else "我现在联系不上语言模型。")
    if "time" in error or "server" in error or "answer" in error:
        return ("That took too long to answer. Try again?"
                if language == "en" else "回答超时了，再试一次好吗？")
    return ("Sorry, I couldn't work that one out."
            if language == "en" else "抱歉，这个我没想明白。")


def main() -> int:
    setup_logging()

    try:
        settings = config_mod.load()
    except config_mod.ConfigError as exc:
        # A configuration error is a person halfway through an edit. Say what
        # is wrong on one line rather than raising a traceback out of a
        # systemd unit, where it lands in the journal as forty lines of stack.
        log.error("%s", exc)
        return 2

    assistant = Assistant(settings)
    stopping = False

    def stop(signum, frame):
        nonlocal stopping
        stopping = True
        log.info("shutting down")

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)

    if not assistant.start():
        log.error("cannot start without speech recognition")
        assistant.close()
        return 1

    cfg = assistant.aia
    speaker = assistant.speaker
    machine = assistant.machine
    stt_language = cfg.stt.default_language

    # Opening the microphone is the one critical step that happens *after*
    # everything else is built, and it raises rather than returning a status —
    # so without this it is the only startup failure in the whole program that
    # reaches the journal as a traceback. Measured, on the day the capsule was
    # unplugged while the camera was being fitted: twenty-one lines of stack
    # whose last line was the only one that mattered.
    #
    # Exiting is still right. A voice assistant that cannot hear is not
    # degraded, it is off, and `Restart=on-failure` with `StartLimitIntervalSec=0`
    # means the service keeps trying — so plugging the microphone back in
    # recovers the device with nothing to run by hand.
    # Both halves are guarded: constructing raises when no capsule matches a
    # configured profile, and entering raises when one does but the device is
    # busy — the microphone allows exactly one reader, so a dying instance
    # still holding it lands here. The two want different advice and neither
    # wants a stack trace.
    opening = ExitStack()
    try:
        mic = opening.enter_context(Microphone(cfg.audio))
    except Exception as exc:  # noqa: BLE001
        log.error("cannot open the microphone: %s", exc)
        if "no input device matching" in str(exc):
            log.error("Plug the capture device back in — `arecord -l` should "
                      "list a card. The service keeps retrying, so it will "
                      "come back on its own.")
        else:
            log.error("Something else may be holding it: `systemctl --user "
                      "stop aia` and check for a stray `python -m aipi5.main`.")
        assistant.close()
        return 1

    try:
        with opening:
            frames = mic.frames()
            assistant.verify(mic)
            log.info("AIPI5 ready — say %s", cfg.wake.phrase)
            last_empty_turn = 0.0
            in_call = False

            while not stopping:
                frame = next(frames)

                # Two ways a turn starts. The wake word, and a button on the
                # screen — which is the same event as far as everything below
                # is concerned, and is checked here rather than on its own
                # thread so there is still exactly one thing driving the
                # microphone.
                requested = assistant.ui_state.take_action()

                # A call outranks the assistant's own voice. The wake word is
                # not merely ignored while one is up — it is never asked, so
                # the caller's voice coming out of the speaker beside the Brio
                # cannot start a turn that would then talk over them. Buttons
                # go the same way for the same reason.
                #
                # `detect` is skipped rather than its result discarded because
                # the recogniser is stateful: feeding it a whole call's worth
                # of audio and then throwing away the answers would leave it
                # part-way through a phrase when the call ends.
                if assistant.call_hub.live:
                    in_call = True
                    assistant.call_hub.sweep()
                    # `on_call_change` rather than `publish`, and that is the
                    # whole fix for a bug worth naming. The hub can end a call
                    # on its own — a timeout, from `sweep` — and when it did,
                    # nothing told the assistant: the camera stayed lent and
                    # the music stayed paused, forever, from a call nobody had
                    # hung up. Every path that can change the call's state now
                    # goes through the one reconciler, which is cheap and
                    # idempotent when nothing moved.
                    assistant.on_call_change()
                    continue

                if in_call:
                    # Coming out of a call. The wake recogniser has not been
                    # fed for the length of it and the microphone buffer holds
                    # however much of the call was captured while nobody was
                    # reading — both have to go, or the first thing the
                    # assistant does after a call is act on a fragment of it.
                    in_call = False
                    assistant.detector_wake.reset()
                    mic.drain()

                # Words for the agent console, and nothing else.
                #
                # Before the wake detector is fed rather than after, because
                # the capture below eats the frames it would have been reading
                # and a detector part-way through a phrase then acts on the
                # half it kept. The same reason the call branch skips `detect`
                # instead of discarding its answer.
                if assistant.dictation.waiting():
                    dictate(assistant, mic, frames)
                    continue

                woke = assistant.detector_wake.detect(frame)

                if not woke and requested is None:
                    # **The idle housekeeping is not here any more.** Sweeping
                    # expired calls, retrying a lost camera, refreshing the
                    # weather and publishing the UI state all used to run on
                    # this line, and all four therefore stopped whenever the
                    # microphone did — `next(frame)` above yields nothing, so
                    # the loop body never runs. Measured on the device: a
                    # camera unplugged while the microphone was already dead
                    # never came back, because the only thing that retries it
                    # is reached through audio. See `core/housekeeping.py`,
                    # which now runs the same four calls on its own clock.
                    continue

                if woke and time.monotonic() - last_empty_turn < EMPTY_TURN_REFRACTORY_S:
                    continue

                # Somebody is here, whatever the camera thinks. A person can
                # speak from outside its view, and answering onto a clock face
                # is answering into the wrong screen.
                #
                # Presence is passed so the countdown can restart rather than
                # stop: a command spoken from the next room does not put a
                # person in front of the camera, and the screen has to go back
                # to sleep afterwards. See `ScreensaverPolicy.suppress`.
                #
                # Through `wake_screen` rather than straight into the policy,
                # because the screensaver now takes the camera with it and a
                # wake word has to bring both back — the microphone is never
                # released, so this is what keeps section 26's promise alive for
                # anybody who would rather speak than touch.
                assistant.wake_screen("the wake word")

                turn = machine.begin_turn()
                machine.to(State.LISTENING)

                # "I heard you", out loud, before anything slower happens.
                #
                # Until this existed the only acknowledgement was a line on the
                # screen, which is no use to somebody across the room, outside
                # the camera's view, or standing back from the panel with their
                # hands up playing a motion game. Without it the only way to
                # find out whether the wake word fired is to say the whole
                # command and see — and when it did not, people say the wake
                # word again over the turn that did start.
                #
                # Non-blocking, and placed before the duck rather than after,
                # because ducking shells out to playerctl and can take a
                # noticeable moment. The acknowledgement has to be immediate or
                # it is not an acknowledgement.
                if assistant.settings.assistant.wake_chime:
                    earcon.play()

                # `talk` opens the conversation page and then behaves exactly
                # like the wake word: it wants the microphone, so it falls
                # through to the listening path rather than being served from
                # the tools the way the other four buttons are.
                if requested is not None and requested not in ("wake", "talk"):
                    # A button that names what it wants. It does not need the
                    # microphone at all, so the turn is served straight from
                    # the tools and the loop goes back to listening.
                    # **Not `stt_language`.** That variable follows whatever
                    # was last *spoken* to the device, and a button is not
                    # speech: it is a press on a screen whose labels are all in
                    # one language, carrying no opinion about which language
                    # the answer should be in. Inheriting the last utterance's
                    # made News and Weather answer in Chinese for the rest of
                    # the session because somebody had said 关机 an hour
                    # earlier — with nothing on the screen to explain it and no
                    # way to change it back except by speaking English at it.
                    #
                    # The configured default is the honest answer, and it is
                    # already the knob for this: `stt.default_language` in
                    # AIA's configuration is what the loop above starts from.
                    handle_button(assistant, requested, cfg.stt.default_language,
                                  turn)
                    machine.end_turn()
                    assistant.publish()
                    continue

                # Silence the music FIRST. The microphone and the speakers
                # share a room, so a command given over music is captured as
                # the command plus the song. AIA's reasoning, unchanged — with
                # the floor now taken for the whole turn through
                # `assistant.audio`, so that anything else which speaks during
                # it nests rather than fighting over the same ducker.
                assistant.audio.acquire()
                if assistant.audio.ducked:
                    mic.drain()

                assistant.publish(listening_text=LISTENING_TEXT.get(
                    stt_language, LISTENING_TEXT["en"]))

                audio = assistant.endpointer.collect(frames)
                turn.mark("captured")
                if audio is None:
                    assistant.audio.release()
                    assistant.detector_wake.reset()
                    machine.end_turn()
                    assistant.publish(listening_text="")
                    last_empty_turn = time.monotonic()
                    continue

                machine.to(State.THINKING)
                intent = None
                try:
                    result = assistant.stt.listen(audio)
                    turn.mark("stt")
                    text = result.text.strip()

                    if not text:
                        machine.to(State.SPEAKING)
                        apology = ("I'm sorry, could you repeat that?"
                                   if stt_language == "en" else "抱歉，请再说一遍。")
                        say(assistant, apology, stt_language)
                        machine.end_turn()
                        assistant.detector_wake.reset()
                        mic.drain()
                        continue

                    language = reply_language(text, fallback=result.language)
                    stt_language = result.language
                    assistant.history.record("user", text, language)
                    assistant.publish(listening_text="")

                    chain = assistant.router.match_sequence(text)
                    intent = chain[-1] if chain else None
                    turn.mark("routed")

                    speak = False
                    # Reset every turn, and deliberately not once outside the
                    # loop: a turn id left over from the previous utterance
                    # would let this turn hear the answer to the last one's
                    # question, which is the bug being fixed with a longer
                    # fuse.
                    spoken_turn = ""

                    if intent is not None and intent.command.name == "shutdown":
                        # Not a spoken confirmation, and not because one would
                        # be worse — because it cannot work. `poweroff` takes
                        # the audio stack down with it, so the last thing this
                        # device does is the one thing it cannot narrate. A
                        # countdown on the screen with a touch to cancel is the
                        # answer AIA arrived at; this is the same policy on a
                        # display that is already a touchscreen.
                        machine.to(State.ACTING)
                        reply, intent = countdown_and_run(
                            assistant, intent, language)
                        turn.mark("acted")
                    elif intent is not None and intent.command.confirm:
                        reply, speak, intent = confirm_and_run(
                            assistant, mic, frames, intent, language)
                        turn.mark("acted")
                    elif intent is not None:
                        machine.to(State.ACTING)
                        missing = next(
                            (s for s in chain if not s.plugin.available()), None)
                        if missing is not None:
                            reply = Result.failed(
                                f"{missing.plugin.description} is not currently running.",
                                f"{missing.plugin.description} 没有在运行。",
                            ).say(language)
                            speak = True
                        else:
                            for step in chain:
                                outcome = step.command.handler(**step.arguments)
                                reply = outcome.say(language)
                            speak = intent.command.speaks
                        turn.mark("acted")
                    else:
                        # The fork this whole project exists for. AIA repeats
                        # the utterance back here; AIPI5 answers it.
                        #
                        # Through the coordinator rather than straight into
                        # `answer`, so that this — the wake word — and the
                        # compose box and the phone are all one path. The fast
                        # router above is untouched and still matched first, in
                        # about nine milliseconds and without a network; what
                        # changed is only what happens when it declines.
                        machine.to(State.THINKING)
                        assistant.publish(listening_text=THINKING_TEXT.get(
                            language, THINKING_TEXT["en"]))
                        outcome = assistant.coordinator.submit_voice(text, language)
                        spoken_turn = str(outcome.get("turn", ""))
                        # `answer` returns a sentence on every path, including
                        # its failures, so `text` is normally what to say. The
                        # fallback is for the two cases the coordinator itself
                        # refuses on — no conversation configured, and a turn
                        # already in flight — where there is no reply to read.
                        reply = (outcome.get("text")
                                 or outcome.get("error")
                                 or TROUBLE.get(language, TROUBLE["en"]))
                        turn.mark("llm")
                        speak = True

                    machine.to(State.SPEAKING)
                    assistant.publish(listening_text="")
                    assistant.history.record("aia", reply, language)
                    # The coordinator publishes its own rows, and `spoken_turn`
                    # is set only when it ran. So this is the fast path, whose
                    # commands reached no transcript at all before.
                    if not spoken_turn:
                        assistant.publish_fast_turn(text, reply, intent)
                    # A tool that parked something behind a question needs the
                    # question spoken and the answer heard, so this one is
                    # blocking whatever the command list said. Read before the
                    # speaking rather than after it, so the floor is never
                    # given up between the two.
                    # **This turn's question, not whatever is on the desk.**
                    # A question parked by somebody typing on the panel is not
                    # a question the room was asked, and the room has not heard
                    # it — so reading the desk globally meant "what's the
                    # weather" was answered with the forecast and then, in
                    # silence, listened for consent to ring a phone. Anything
                    # affirmative in the next sentence rang it.
                    #
                    # A fast-path command never has one: it does not reach the
                    # model, parks nothing, and leaves `spoken_turn` empty,
                    # which `waiting_for` answers with None.
                    awaiting = assistant.consent.waiting_for(spoken_turn)
                    if speak or awaiting is not None:
                        speaker.say(reply, language,
                                    blocking=awaiting is not None)
                        turn.mark("audio_out")
                        if awaiting is None:
                            speaker.wait()
                    else:
                        turn.mark("audio_out")
                        log.info("reply not spoken (%s): %r",
                                 f"{intent.plugin.name}.{intent.command.name}"
                                 if intent is not None else "no command", reply)

                    if awaiting is not None:
                        hear_consent(assistant, mic, frames, awaiting, language)

                except Exception:
                    log.exception("turn failed")
                    machine.to(State.ERROR)
                    try:
                        say(assistant, TROUBLE.get(stt_language, TROUBLE["en"]),
                            stt_language)
                    except Exception:
                        log.exception("could not announce the failed turn")
                finally:
                    # A command that stopped the music on purpose must not have
                    # it come back; everything else resumes where it paused.
                    # `release` unwinds the nesting either way, so the two are
                    # sequential rather than alternatives.
                    if intent is not None and intent.command.stops_playback:
                        assistant.audio.forget()
                    assistant.audio.release()
                    machine.end_turn()
                    assistant.detector_wake.reset()
                    mic.drain()
                    assistant.publish(listening_text="")

    finally:
        assistant.close()

    return 0


def say(assistant, text: str, language: str) -> None:
    """Speak and record in one call, so the two cannot drift apart.

    Takes audio priority for the duration. On the voice path the turn already
    holds it and this nests harmlessly; on every other path this is the thing
    that stops the assistant talking over the music.
    """
    assistant.history.record("aia", text, language)
    assistant.publish()
    if assistant.speaker is not None:
        with assistant.audio.priority():
            assistant.speaker.say(text, language)


def hear_consent(assistant, mic, frames, pending, language) -> None:
    """Hold the floor for a yes or a no, and never ask the model which it was.

    This is the second half of every everyday tool that rings, sends or cannot
    be taken back. The tool parked a closure on `assistant.consent` and
    answered the model with a question; the model spoke it; and what happens
    now is decided by `is_affirmative` over the raw transcript. **The model is
    not consulted.** It is the thing that might have misheard the request in
    the first place, and a model reporting "they said yes" is reporting rather
    than deciding — which is exactly the distinction that keeps a phone from
    ringing because a half-heard sentence sounded like a request.

    AIA's shape, for AIA's reason: asking and then returning to idle would make
    the answer a separate request needing the wake word again, so "确定" arrives
    as "小艾同学，确定" and the confirmation is silently dropped. A question you
    have to be re-summoned to answer is not a question.

    Silence, "no", and anything unclear all cancel. Nothing is spoken about a
    cancellation beyond one short line, because the person who said nothing has
    already made their decision.
    """
    log.info("holding the floor for %r", pending.what)
    mic.drain()
    assistant.machine.to(State.LISTENING)
    assistant.publish(listening_text=CONFIRM_LISTEN.get(language,
                                                        CONFIRM_LISTEN["en"]))

    decision = None
    answer_audio = assistant.confirm_endpointer.collect(frames)
    if answer_audio is not None:
        heard = assistant.stt.listen(answer_audio, language=language)
        if heard.text.strip():
            assistant.history.record("user", heard.text, language)
            decision = is_affirmative(heard.text)
        log.info("consent answer %r -> %s", heard.text, decision)
    else:
        log.info("nobody answered about %r", pending.what)

    assistant.machine.to(State.ACTING)
    outcome = assistant.consent.answer(pending.token, decision is True)
    assistant.publish(listening_text="")

    if decision is not True:
        say(assistant, CONSENT_CANCELLED.get(language, CONSENT_CANCELLED["en"]),
            language)
        return

    result = outcome.get("result") or {}
    if outcome.get("ok") and result.get("ok", True):
        # `notified` is only present on a call, and only False when the ring
        # went up and the push did not.
        quiet = result.get("notified") is False
        spoken = (CONSENT_DONE_QUIETLY.get(language, CONSENT_DONE_QUIETLY["en"])
                  if quiet else CONSENT_DONE.get(language, CONSENT_DONE["en"]))
    else:
        spoken = str(result.get("error") or outcome.get("error")
                     or CONSENT_FAILED.get(language, CONSENT_FAILED["en"]))
    say(assistant, spoken, language)


def confirm_and_run(assistant, mic, frames, intent, language):
    """Ask before a destructive command, holding the floor for the answer.

    AIA's logic, unchanged and for its reasons: asking and then returning to
    idle made the reply a separate request that needed the wake word again, so
    "确定" arrived as "小艾同学，确定" and the shutdown was silently dropped. A
    question you have to be re-summoned to answer is not a question.

    Returns (reply, speak, intent) — `intent` comes back as None when the
    action was cancelled, so the caller restores the music.
    """
    question = CONFIRM_PROMPT.get(language, CONFIRM_PROMPT["en"]).format(
        what=intent.command.describe(language))
    log.info("asking to confirm %s.%s", intent.plugin.name, intent.command.name)

    assistant.machine.to(State.SPEAKING)
    assistant.history.record("aia", question, language)
    assistant.publish()
    # Blocking: the answer must not be recorded over our own question.
    assistant.speaker.say(question, language, blocking=True)
    mic.drain()

    assistant.machine.to(State.LISTENING)
    assistant.publish(listening_text=CONFIRM_LISTEN.get(language,
                                                        CONFIRM_LISTEN["en"]))
    answer_audio = assistant.confirm_endpointer.collect(frames)
    decision = None
    if answer_audio is not None:
        answer = assistant.stt.listen(answer_audio, language=language)
        if answer.text.strip():
            assistant.history.record("user", answer.text, language)
            decision = is_affirmative(answer.text)
        log.info("confirmation answer %r -> %s", answer.text, decision)
    else:
        log.info("no answer to the confirmation")

    if decision is True:
        assistant.machine.to(State.ACTING)
        return intent.command.handler(**intent.arguments).say(language), True, intent

    # Silence, "no", or anything unclear all cancel. For an irreversible
    # action "I could not tell" must mean no.
    return ("Cancelled." if language == "en" else "已取消。"), True, None


def dictate(assistant, mic, frames) -> None:
    """Capture one utterance for the agent console and hand back the words.

    A turn's first half and none of its second. The router is not asked, the
    model is not asked, and nothing is spoken — the person is dictating into a
    box addressed to the agent. Answering here would mean the assistant
    replying to a question that was not put to it.

    Runs on the voice loop's thread, which is the only thread allowed near the
    microphone. The HTTP request that asked for this is asleep in
    `Dictation.ask` and wakes when the answer is filled in.

    The chime plays, and that is not decoration: between pressing the button
    and the words appearing there is nothing to see, and this device has
    already learned once that silence is indistinguishable from being ignored.

    **No `begin_turn`, deliberately.** A turn is judged against a 2500 ms
    budget, and the elapsed time here is somebody talking — which is not
    latency, and is not bounded by anything this code does. Measured on the
    device before this was taken out: a capture with nobody speaking logged
    `turn 4201ms to audio [OVER by 1701ms]`, and a real sentence would have
    been worse. That line teaches people to stop reading the journal, which is
    the failure `Turn.judged_ms` exists to prevent. The two numbers that are
    worth having are logged below instead, and neither is a verdict.
    """
    request = assistant.dictation.take()
    if request is None:
        return

    assistant.machine.to(State.LISTENING)
    if assistant.settings.assistant.wake_chime:
        earcon.play()

    # The same reason the voice path does it: the microphone and the speaker
    # share a room, so a sentence dictated over music is captured as the
    # sentence plus the song.
    assistant.audio.acquire()
    if assistant.audio.ducked:
        mic.drain()
    assistant.publish(listening_text=LISTENING_TEXT.get(
        assistant.aia.stt.default_language, LISTENING_TEXT["en"]))

    heard = Heard(error="I didn't catch that.")
    started = time.monotonic()
    try:
        audio = assistant.endpointer.collect(frames)
        spoke_ms = (time.monotonic() - started) * 1000
        if audio is not None:
            result = assistant.stt.listen(audio)
            text = result.text.strip()
            if text:
                heard = Heard(ok=True, text=text, language=result.language)
                log.info("dictation: %r (%s) — %.0f ms of speech, %.0f ms to "
                         "transcribe", text, result.language, spoke_ms, result.ms)
            else:
                log.info("dictation: nothing was said in %.0f ms", spoke_ms)
        else:
            log.info("dictation: no speech in the capture window (%.0f ms)",
                     spoke_ms)
    except Exception:
        # Never leave the caller waiting out its deadline for a failure that
        # has already happened and is already in the journal.
        log.exception("dictation failed")
        heard = Heard(error="Something went wrong while listening.")
    finally:
        request.answer(heard)
        assistant.audio.release()
        # The detector has been starved for the length of the utterance and
        # the buffer holds all of it. Both have to go, or the first thing the
        # assistant does afterwards is act on a fragment of what was dictated.
        assistant.detector_wake.reset()
        mic.drain()
        assistant.machine.to(State.IDLE)
        assistant.publish(listening_text="")


def handle_button(assistant, action: str, language: str, turn=None) -> None:
    """A press on the touchscreen, served without the microphone.

    Each of these is the same work the equivalent spoken request does, reached
    by a different door. None of them is destructive — `aipi5/ui/state.py`
    holds the list and explains why.

    `language` is the *configured* one, not the language of the last thing
    anybody said. A button carries no language of its own, and following the
    conversation meant a session that had once been Chinese stayed Chinese for
    every press afterwards. See the call site.

    `turn` is marked the moment audio starts, for the same reason the voice
    path marks it there: reading a reply aloud is the answer arriving, not
    latency. Without it every button press logged a budget violation the length
    of whatever was said — a four-second news summary read out over twenty-five
    seconds was reported as `turn 28666ms [OVER by 26166ms]`, which is the sort
    of line that teaches people to stop reading the journal.
    """
    log.info("button: %s", action)

    if action == "call":
        # The Call page is opened by the browser on the press; there is no
        # spoken half of it and nothing to say, so this returns before the
        # state machine is moved and before anything takes the floor.
        #
        # It still travels through the queue rather than being navigation the
        # page does on its own, because everything the call will need from
        # this side arrives here: the ten-second cooldown, the single list of
        # what a button may ask for, and — when the call subsystem lands — the
        # handoff that takes the Brio, the microphone and the speaker away
        # from the voice loop for the duration and gives them back afterwards.
        # The Call page is opened by the browser on the press. This device
        # answers calls; it does not place them, so there is nothing further
        # for the voice loop to do.
        log.info("call page opened")
        return

    assistant.machine.to(State.ACTING)

    # Which role the spoken line is recorded under. The conversation is
    # `aia`; a page speaking about its own subject is not conversation, and
    # the Talk page filters on this — see `_feed` in aipi5/ui/server.py. It is
    # still recorded, because the 24-hour transcript is a record of what was
    # audible in the room and page summaries were audible in the room.
    role = "aia"

    if action == "weather":
        weather = assistant.weather.current()
        # `brief`, not `summary`. The page shows the temperature, the range,
        # the humidity, the wind, the UV index and the chance of rain; reading
        # all of that back is what makes a device like this tiresome. See
        # `Weather.brief`.
        reply = (weather.brief(language) if weather else
                 ("I can't reach the weather right now." if language == "en"
                  else "现在联系不上天气服务。"))
        assistant.refresh_weather()
        role = "aia:weather"
    elif action == "news":
        # Spoken only, and no longer reached from the screen at all: the page
        # of headlines and the button that opened it are both gone. The report
        # is not — it is asked for out loud, and this path remains as the way
        # to trigger the same two sentences without a microphone. What is said
        # lands in the feed on the main screen, like any other reply.
        reply = assistant.answer(NEWS_BRIEF.get(language, NEWS_BRIEF["en"]),
                                 language)
        role = "aia:news"
    elif action == "camera":
        # `aia`, not `aia:camera`. The camera no longer has a page of its own
        # to speak on — the button is on the Talk page and the answer belongs
        # in the conversation there, beside the picture it was made from. A
        # role of its own is for a page speaking about its own subject, which
        # the weather and news summaries still are; this is now somebody asking
        # the assistant a question by pressing a button instead of saying it.
        # See `_feed` in aipi5/ui/server.py for the filter this passes.
        role = "aia"
        # The Talk page draws this beside the capture and fades it ten seconds
        # after the speaking stops. Published with an id so a second identical
        # description of an unchanged room still reads as a new answer rather
        # than as the old one still being on screen.
        #
        # `answer` already publishes it when the model actually called the
        # vision tool, so this only fills in the case where it answered
        # without looking. Detected by the id rather than by the text: writing
        # it unconditionally bumped the id twice for one press, which showed
        # the overlay, restarted its ten-second fade, and showed it again.
        #
        # No picture on this branch, and that is the point of it: the model
        # answered without a capture, so there is nothing taken just now to
        # draw. Passing the last one would put a photograph of whenever that
        # was under a sentence that never looked at it.
        before = assistant.ui_state.snapshot()["camera_description_id"]
        reply = assistant.answer(
            "What do you see?" if language == "en" else "你看到了什么？", language)
        if assistant.ui_state.snapshot()["camera_description_id"] == before:
            assistant.ui_state.describe_camera(reply)
    elif action == "kodama":
        # Launches it, or raises the window it already has. No page of our own
        # — Kodama-Lite is a separate application and this project deliberately
        # does not grow a second music player.
        reply = assistant.launcher.open("the Music button").say(language)
        role = "aia:music"
    else:
        return

    if turn is not None:
        turn.mark("acted")
    assistant.machine.to(State.SPEAKING)
    assistant.history.record(role, reply, language)
    assistant.publish()
    if assistant.speaker is not None:
        # The floor is taken for the speech and given back after it. This is
        # the path that used to talk over the music: the voice loop ducks
        # around a whole turn, but a button never went through the voice loop.
        with assistant.audio.priority():
            # Non-blocking, then marked, then waited on — the same three lines
            # the voice path uses, and in that order for the same reason. What
            # the person experiences is the wait before hearing anything.
            assistant.speaker.say(reply, language, blocking=False)
            if turn is not None:
                turn.mark("audio_out")
            assistant.speaker.wait()
    elif turn is not None:
        turn.mark("audio_out")


if __name__ == "__main__":
    sys.exit(main())
