"""Waven Wyoming proxy — a standalone Wyoming server that fronts the Waven
hosted STT + TTS API.

This is the spec's Phase 3 deliverable: a clean process boundary for users who
won't run our integration code inside Home Assistant (privacy-minded, HA Core in
a venv) and a reusable Wyoming endpoint for non-HA clients (Rhasspy, homemade
satellites). HA connects to it via the built-in **Wyoming** integration
("Add a Wyoming service" → host = this add-on, port = 10300); one endpoint
advertises both an ASR program and a TTS program.

Wake word, VAD and intent matching stay in Home Assistant. This process only
sees the post-wake utterance (transcribed) and the response text (synthesised).

It is intentionally self-contained — it does NOT import the custom_components
package, so the add-on builds from this directory alone. What it copies by hand
from the integration, and what pins each copy (tests/test_proxy_parity.py):

  * ``parse_voice``  <- routing.parse_voice_value + selection_from_voice_value (pinned)
  * ``clone_language``, ``CHATTERBOX_LANGUAGES``  <- routing.generate_language,
    const.CHATTERBOX_LANGUAGES (pinned)
  * ``_KOKORO_VOICES``, default voice/cap, notify thresholds, STT/TTS language
    lists, source/retention header names  <- const (pinned)
  * ``DailyCap.would_exceed`` / ``newly_crossed`` / ``reserve`` / ``release``
    <- quota.DailyCapTracker (pinned)
  * ``SpeechSegmenter`` and its constants  <- segments (pinned)
  * ``_CHARS_PER_SECOND`` (tts), the ``WavenError`` classes and
    ``raise_for_waven_status`` (api, a subset) — NOT pinned.
"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import logging
import os
import re
import socket
import wave
from functools import partial
from urllib.parse import urlsplit

import aiohttp
from wyoming.asr import Transcribe, Transcript
from wyoming.audio import AudioChunk, AudioStart, AudioStop
from wyoming.error import Error
from wyoming.event import Event
from wyoming.info import (
    AsrModel,
    AsrProgram,
    Attribution,
    Describe,
    Info,
    TtsProgram,
    TtsVoice,
)
from wyoming.server import AsyncEventHandler, AsyncServer
from wyoming.tts import (
    Synthesize,
    SynthesizeChunk,
    SynthesizeStart,
    SynthesizeStop,
    SynthesizeStopped,
    SynthesizeVoice,
)

_LOGGER = logging.getLogger("waven_wyoming")

VERSION = "0.6.0"
_ATTRIBUTION = Attribution(name="Waven", url="https://waven.ai")

# Curated Kokoro stock voices advertised to HA. This list MIRRORS
# `custom_components/waven/const.py::KOKORO_VOICES` — same ids, same order, same
# labels — so a household sees the same picker whichever path it runs. The two
# copies exist because the add-on image is built from this directory alone and
# must not import the integration package; `tests/test_proxy_parity.py` locks
# them together, and vendoring the shared modules at build time is the standing
# follow-up (see README "Shared code with the integration").
#
# The backend accepts any `<lang><gender>_<name>` id and falls back to af_heart
# for unknowns.
_KOKORO_VOICES: list[tuple[str, str, str]] = [
    # (voice id sent to /generate, friendly description, language)
    ("af_heart", "Heart — US English, female", "en"),
    ("af_bella", "Bella — US English, female", "en"),
    ("af_nicole", "Nicole — US English, female", "en"),
    ("af_sarah", "Sarah — US English, female", "en"),
    ("am_michael", "Michael — US English, male", "en"),
    ("am_adam", "Adam — US English, male", "en"),
    ("am_fenrir", "Fenrir — US English, male", "en"),
    ("bf_emma", "Emma — UK English, female", "en"),
    ("bf_isabella", "Isabella — UK English, female", "en"),
    ("bm_george", "George — UK English, male", "en"),
    ("bm_lewis", "Lewis — UK English, male", "en"),
    ("ef_dora", "Dora — Spanish, female", "es"),
    ("ff_siwis", "Siwis — French, female", "fr"),
]
# Rough speaking rate (chars/sec) used only to pre-flight the daily-cap gate;
# the real duration is charged after synthesis. Mirrors tts._CHARS_PER_SECOND
# (15 ran ~40% hot against measured Kokoro/clone output at speed 1.0, so
# every announcement reserved half again more budget than it spent).
_CHARS_PER_SECOND = 21.0

# Hard ceiling on one buffered utterance, in seconds of audio. Wyoming has no
# obligation to send AudioStop: a satellite that dies mid-stream, or a stuck
# microphone with VAD disabled, just keeps sending AudioChunk. Every chunk was
# appended to an unbounded bytearray, so the process grew until the OS killed
# it — on an HA Green or a Pi 4, that is the whole add-on. 600 s is ~20x the
# longest plausible Assist utterance and, at 16 kHz/16-bit/mono, ~19 MB.
MAX_UTTERANCE_SECONDS = float(os.environ.get("WAVEN_MAX_UTTERANCE_SECONDS", "600"))

# The integration's STT_SUPPORTED_LANGUAGES (tests/test_proxy_parity.py): the
# multilingual engine's published list. Hindi is TTS-only.
_STT_LANGUAGES = [
    "en",
    "de",
    "es",
    "fr",
    "it",
    "nl",
    "pt",
    "ar",
    "el",
    "ja",
    "ko",
    "pl",
    "vi",
    "zh",
]
_TTS_LANGUAGES = ["en", "fr", "de", "es", "it", "pt", "nl", "ja", "zh", "hi"]

# Mirrors const.DEFAULT_VOICE_VALUE / DEFAULT_KOKORO_VOICE.
DEFAULT_VOICE_VALUE = "kokoro:af_heart"
DEFAULT_KOKORO_VOICE = "af_heart"
# Mirrors const.CHATTERBOX_VOICE_VALUE / CHATTERBOX_VOICE_LABEL.
CHATTERBOX_VOICE_VALUE = "chatterbox:default"
CHATTERBOX_VOICE_LABEL = "Chatterbox — natural, slower (built-in voice)"
# Mirrors const.DEFAULT_DAILY_CAP_MINUTES + CAP_NOTIFY_PERCENTS.
DEFAULT_DAILY_CAP_MINUTES = 30
CAP_NOTIFY_PERCENTS = (80, 100)
# Mirrors const.DEFAULT_SPEECH_SPEED / MIN_SPEECH_SPEED / MAX_SPEECH_SPEED.
DEFAULT_SPEECH_SPEED = 1.0
MIN_SPEECH_SPEED = 0.5
MAX_SPEECH_SPEED = 2.0

# The proxy always asks /generate for WAV: `wav_to_pcm` below unpacks the
# response with the stdlib `wave` module to get the raw PCM frames Wyoming
# streams, so an mp3/ogg response would simply fail to parse. There is
# deliberately no format option — see `Config` and README.
TTS_FORMAT = "wav"

SOURCE_HEADER = "X-Waven-Source"
SOURCE_VALUE = "home-assistant-wyoming"
# Per-request retention opt-out. Enforced server-side: for a flagged
# POST /api/v1/generate the backend deletes the synthesized clip as soon as
# this proxy has downloaded it in full (a ranged read does not burn a clip —
# this proxy never sends one). A clip that is never downloaded falls to the
# cleanup sweep, which drops it past `NO_RETAIN_AUDIO_TTL_MINUTES` (default 10)
# rather than the 72-hour `AUDIO_TTL_HOURS` unflagged clips get. Worst case at
# the defaults: 10 min TTL + `AUDIO_CLEANUP_MIN_INTERVAL_SECONDS` (3600, the
# minimum gap between sweeps) + one `CLEANUP_INTERVAL_SECONDS` (300) tick that
# notices the gap has elapsed ≈ 75 min from render; a sweep that stops running
# altogether alerts at 2 h (CleanupWedged). /generate is the only TTS endpoint
# this proxy calls, and the only one wired. The STT endpoints this proxy uses
# (POST /api/v1/stt/transcribe) do not keep utterance audio server-side once
# processing ends, either way (temp files while processed; #1039 VR1.1). (The async job endpoint POST /api/v1/stt/transcribe/jobs, which
# this proxy does not call, spools uploads on disk; a flagged upload expires
# after NO_RETAIN_JOB_AUDIO_TTL_SECONDS, default 600 s. /generate-long and
# async TTS jobs honour the header too.)
# Gallery-voice reference audio is user-managed persistent storage, unaffected.
RETENTION_HEADER = "X-Waven-Retain-Audio"


# --- config ------------------------------------------------------------------
class Config:
    """Resolved from /data/options.json (HA add-on) then overlaid by env vars
    (plain ``docker run``)."""

    def __init__(self, raw: dict) -> None:
        self.api_key: str = str(raw.get("api_key", "")).strip()
        self.host: str = str(raw.get("host", "https://api.waven.ai")).rstrip("/")
        # Batch STT model: auto | parakeet | cohere. "auto" lets the backend's
        # stt_batch_chain pick per language; Parakeet is English-only.
        # `stt_model` was the option's name before 0.5.0. The add-on renamed it
        # so its list could drop the retired `voxtral` without the Supervisor
        # refusing to start an install that had saved it. Plain Docker setups may
        # still use the old name or value.
        engine = str(raw.get("stt_engine") or raw.get("stt_model") or "auto")
        self.stt_model: str = "cohere" if engine == "voxtral" else engine
        self.stt_language: str = str(raw.get("stt_language", "en"))
        self.default_voice: str = str(raw.get("default_voice", DEFAULT_VOICE_VALUE))
        self.retain_audio: bool = bool(raw.get("retain_audio", True))
        self.uri: str = str(raw.get("uri", "tcp://0.0.0.0:10300"))
        # Safety rail, mirroring the integration's DEFAULT_DAILY_CAP_MINUTES: a
        # stuck microphone or a runaway automation must not be able to drain an
        # account. An explicit 0 (including a blank value) disables it.
        self.daily_cap_minutes: int = int(
            raw.get("daily_cap_minutes", DEFAULT_DAILY_CAP_MINUTES) or 0
        )

        # A blank value means the default. Out of range is clamped, not fatal: a
        # mistyped speed must not keep the whole voice service down.
        speed = float(raw.get("speech_speed") or DEFAULT_SPEECH_SPEED)
        self.speech_speed: float = min(MAX_SPEECH_SPEED, max(MIN_SPEECH_SPEED, speed))
        if self.speech_speed != speed:
            _LOGGER.warning(
                "speech_speed=%s is outside %s-%s; using %s",
                speed,
                MIN_SPEECH_SPEED,
                MAX_SPEECH_SPEED,
                self.speech_speed,
            )

        # There is no output-format option: the proxy always requests WAV (see
        # TTS_FORMAT). Older configs may still carry `tts_format` / set
        # WAVEN_TTS_FORMAT — accepted and ignored, but say so rather than
        # silently pretending it applied.
        legacy_format = raw.get("tts_format")
        if (
            legacy_format is not None
            and str(legacy_format).strip().lower() != TTS_FORMAT
        ):
            _LOGGER.warning(
                "tts_format=%r is not supported and is ignored: the Wyoming "
                "proxy always speaks WAV (it decodes the response to raw PCM "
                "frames). Remove the option from your configuration.",
                legacy_format,
            )

    @classmethod
    def load(cls) -> "Config":
        """Return Config from the options JSON overlaid by WAVEN_* environment values.

        Reads disk synchronously during startup; unreadable/invalid JSON is logged.
        A daily_cap_minutes or speech_speed that is not a number raises TypeError
        or ValueError.
        """
        raw: dict = {}
        options_path = os.environ.get("WAVEN_OPTIONS_PATH", "/data/options.json")
        if os.path.exists(options_path):
            try:
                with open(options_path, encoding="utf-8") as handle:
                    raw = json.load(handle)
            except (OSError, ValueError) as err:  # pragma: no cover - defensive
                _LOGGER.warning("Could not read %s: %s", options_path, err)

        # Env overrides (WAVEN_API_KEY, WAVEN_HOST, ...).
        env_map = {
            "WAVEN_API_KEY": "api_key",
            "WAVEN_HOST": "host",
            "WAVEN_STT_MODEL": "stt_engine",
            "WAVEN_STT_LANGUAGE": "stt_language",
            "WAVEN_DEFAULT_VOICE": "default_voice",
            "WAVEN_TTS_FORMAT": "tts_format",
            "WAVEN_URI": "uri",
            "WAVEN_DAILY_CAP_MINUTES": "daily_cap_minutes",
            "WAVEN_SPEECH_SPEED": "speech_speed",
        }
        for env_key, opt_key in env_map.items():
            if env_key in os.environ:
                raw[opt_key] = os.environ[env_key]
        if "WAVEN_RETAIN_AUDIO" in os.environ:
            raw["retain_audio"] = os.environ["WAVEN_RETAIN_AUDIO"].lower() not in (
                "0",
                "false",
                "no",
            )
        return cls(raw)


def parse_voice(value: str | None, default: str) -> tuple[str, str | None, str | None]:
    """``"kokoro:af_heart"`` → (model, speaker, gallery_id). A ``gallery:`` prefix
    routes to Chatterbox cloning and ``chatterbox:`` to its built-in voice; anything else is a Kokoro stock speaker.

    This is `routing.parse_voice_value` + `routing.selection_from_voice_value`
    from the custom integration, applied to ``value or default``, and it must
    stay bug-for-bug identical to them — a household that moves between the
    add-on and the integration has to keep the same voice. The parity is locked
    by `tests/test_proxy_parity.py`. Two behaviours the earlier `startswith`
    version got wrong:

      * the kind is **case-insensitive and whitespace-tolerant** per part, so
        ``"Gallery: abc"`` routes to Chatterbox, not to a Kokoro speaker literally
        named ``"Gallery: abc"``;
      * an unknown prefix (``"piper:x"``) falls back to the WHOLE string as a
        bare Kokoro id, matching the integration's forgiving override handling.
    """
    raw = value or default or DEFAULT_VOICE_VALUE
    if not raw:
        return "kokoro", DEFAULT_KOKORO_VOICE, None
    if ":" in raw:
        kind, _, voice_id = raw.partition(":")
        kind = kind.strip().lower()
        voice_id = voice_id.strip()
        if voice_id:
            if kind == "gallery":
                return "chatterbox", None, voice_id
            if kind == "chatterbox":
                return "chatterbox", None, None
            if kind == "kokoro":
                return "kokoro", voice_id, None
        # Unknown prefix (or an empty id) — treat the whole thing as a bare id.
        return "kokoro", raw.strip(), None
    return "kokoro", raw.strip(), None


# Chatterbox Multilingual's language set — the integration's
# const.CHATTERBOX_LANGUAGES, plus the same aliases its routing resolves.
# Locked against the integration by tests/test_proxy_parity.py.
CHATTERBOX_LANGUAGES = frozenset(
    {
        "ar",
        "da",
        "de",
        "el",
        "en",
        "es",
        "fi",
        "fr",
        "he",
        "hi",
        "it",
        "ja",
        "ko",
        "ms",
        "nl",
        "no",
        "pl",
        "pt",
        "ru",
        "sv",
        "sw",
        "tr",
        "zh",
    }
)
_CHATTERBOX_ALIASES = {"nb": "no", "nn": "no", "iw": "he", "in": "ms"}


def _mostly_latin(text: str) -> bool:
    letters = [char for char in text if char.isalpha()]
    # Basic Latin to Extended-B, and Extended Additional (Vietnamese).
    latin = sum(c < "\u0250" or "\u1e00" <= c <= "\u1eff" for c in letters)
    return latin * 2 >= len(letters)


def clone_language(requested: str | None) -> str:
    """The ``language`` field for a cloned (Chatterbox) voice: the requested
    language's base code when Chatterbox speaks it, else ``Auto`` (the server
    default) rather than a code it would refuse."""
    base = (requested or "").strip().replace("_", "-").lower().split("-")[0]
    base = _CHATTERBOX_ALIASES.get(base, base)
    return base if base in CHATTERBOX_LANGUAGES else "Auto"


# --- sentence streaming ------------------------------------------------------
# Copied from the integration's segments.py, which explains the numbers; pinned
# by tests/test_proxy_parity.py.
FIRST_SEGMENT_CHARS = 40
SEGMENT_GROWTH = {"kokoro": 3.0, "chatterbox": 1.4}

# The end of a sentence: closing punctuation before a space, CJK full stops,
# or a line break. A few titles are not sentence ends.
_SENTENCE_END = re.compile(
    r"(?<!\bDr)(?<!\bMr)(?<!\bMs)(?<!\bMrs)(?<!\bSt)"
    r"[.!?…]+[\"'”’)\]]*(?=\s)|[。！？]+[”」』）]*|\n+"
)


def _speakable(text: str) -> bool:
    return any(char.isalnum() for char in text)


class SpeechSegmenter:
    """Collect text as it arrives and release whole sentences to speak."""

    def __init__(self, model: str) -> None:
        self._growth = SEGMENT_GROWTH[model]
        self._target = float(FIRST_SEGMENT_CHARS)
        self._text = ""
        self._released = False

    def feed(self, text: str) -> list[str]:
        """Add text; return the pieces that are ready, in order."""
        self._text += text
        # SSML is one document, so it is only released whole by flush().
        if self._text.lstrip().startswith("<"):
            return []
        ready = []
        while end := self._next_end():
            piece, self._text = self._text[:end].strip(), self._text[end:]
            if piece:
                ready.append(piece)
                self._released = True
                self._target *= self._growth
        return ready

    def flush(self) -> str:
        """Return the remaining text; empty when there is nothing left to speak."""
        rest, self._text = self._text.strip(), ""
        # A lone emoji or quote mark makes no sound, and a model may refuse it.
        return rest if not self._released or _speakable(rest) else ""

    def _next_end(self) -> int | None:
        for match in _SENTENCE_END.finditer(self._text):
            end = match.end()
            if end == len(self._text) and not match[0].endswith("\n"):
                return None  # a closing quote may still follow
            if end >= self._target and _speakable(self._text[:end]):
                return end
        return None


# --- daily cap (process-local) ----------------------------------------------
class DailyCap:
    """Per-household daily minute cap mirroring `quota.DailyCapTracker`.

    The add-on is one household, so a single counter is enough.
    ``cap_minutes <= 0`` disables it.

    Ported from the integration so the two paths behave the same:

      * ``would_exceed`` — a preflight so a request that would reach the cap is
        declined *before* the minute is spent upstream, with the same inclusive
        boundary (``>=``: landing exactly on the cap is declined too);
      * ``newly_crossed`` — the 80% / 100% thresholds, each fired at most once
        per local day (the proxy has no notification surface, so it logs);
      * ``to_dict`` / ``load_dict`` — so the counter survives a restart. Without
        it, restarting the add-on silently re-armed a cap the household had
        already spent, which defeats the point of a safety rail.

    One instance is shared by every connection, and admission reserves: an
    admitted request holds its preflight seconds (``reserve``) until the real
    duration is charged or the request fails (``release``), and
    ``would_exceed`` counts the holds. So of two 40 s utterances against a
    1-minute cap, the second is declined. Holds are never persisted; a restart
    releases them.
    """

    def __init__(self, cap_minutes: int, state_path: str | None = None) -> None:
        self.cap_minutes = cap_minutes
        self.state_path = state_path
        self._day = ""
        self._seconds = 0.0
        self._notified: list[int] = []
        self._holds: dict[object, float] = {}

    # --- state ---------------------------------------------------------------
    @property
    def used_seconds(self) -> float:
        """float: Recorded seconds; reading this property does not roll the day."""
        return self._seconds

    @property
    def used_minutes(self) -> float:
        """float: Recorded minutes; reading this property does not roll the day."""
        return self._seconds / 60.0

    @property
    def held_seconds(self) -> float:
        """float: Seconds held by admitted requests still in flight."""
        return sum(self._holds.values())

    def _roll(self, today: str) -> None:
        if self._day != today:
            self._day = today
            self._seconds = 0.0
            self._notified = []

    # --- accounting ----------------------------------------------------------
    def allows(self, today: str) -> bool:
        """Return whether recorded usage is below the cap; holds are ignored.

        Args:
            today (str): ISO local date; rolls counters only when the cap is enabled.

        Returns:
            bool: True below the limit or when cap_minutes is nonpositive.

        """
        if self.cap_minutes <= 0:
            return True
        self._roll(today)
        return self._seconds / 60.0 < self.cap_minutes

    def would_exceed(self, today: str, seconds: float) -> bool:
        """Would charging ``seconds`` on top of usage and holds reach or pass the cap?

        ``>=``, matching ``allows()`` and the integration's
        ``quota.DailyCapTracker.would_exceed``. Locked by
        tests/test_proxy_parity.py: a household that moves between the add-on
        and the integration must see the cap bite on the same request.
        """
        if self.cap_minutes <= 0:
            return False
        self._roll(today)
        committed = self._seconds + self.held_seconds
        return (committed + max(0.0, seconds)) / 60.0 >= self.cap_minutes

    def reserve(self, seconds: float) -> object:
        """Hold ``seconds`` for an admitted request; returns a token for ``release``.

        Call it right after ``would_exceed`` returned False, with no ``await``
        in between. Settling is ``release`` then ``add`` of the real duration,
        again with no ``await`` in between.
        """
        token = object()
        self._holds[token] = max(0.0, float(seconds))
        return token

    def release(self, token: object) -> bool:
        """Drop a hold; True iff it was still held. Idempotent, so ``finally`` can call it."""
        return self._holds.pop(token, None) is not None

    def add(self, today: str, seconds: float, persist: bool = True) -> None:
        """Charge ``seconds``. ``persist=False`` skips the (blocking) file
        write so an async caller can offload it — see
        ``WavenEventHandler._charge``."""
        self._roll(today)
        self._seconds += max(0.0, seconds)
        if persist:
            self.save()

    def percent_used(self) -> float:
        """Return float usage percent capped at 100, or 0 for a disabled cap."""
        if self.cap_minutes <= 0:
            return 0.0
        return min(self.used_minutes / self.cap_minutes * 100.0, 100.0)

    def newly_crossed(self) -> list[int]:
        """Notify thresholds crossed since the last call, once per local day."""
        if self.cap_minutes <= 0:
            return []
        pct = self.percent_used()
        crossed = [
            t for t in CAP_NOTIFY_PERCENTS if pct >= t and t not in self._notified
        ]
        self._notified.extend(crossed)
        return crossed

    # --- persistence ---------------------------------------------------------
    def to_dict(self) -> dict:
        """Return a dict snapshot of day, seconds and copied notification thresholds."""
        return {
            "day": self._day,
            "seconds": self._seconds,
            "notified": list(self._notified),
        }

    def load_dict(self, data: dict | None) -> None:
        """Restore counters without rolling the day or writing to disk.

        Args:
            data (dict | None): Persisted day/seconds/notified fields; empty is a no-op.

        Raises:
            TypeError: A persisted numeric field cannot be converted.
            ValueError: A persisted numeric string is invalid.

        """
        if not data:
            return
        self._day = str(data.get("day") or "")
        self._seconds = float(data.get("seconds") or 0.0)
        self._notified = [int(p) for p in (data.get("notified") or [])]

    def save(self) -> None:
        """Best-effort persist. A read-only/full /data must never take voice
        down, so failures are logged at debug and otherwise ignored."""
        if not self.state_path:
            return
        try:
            with open(self.state_path, "w", encoding="utf-8") as handle:
                json.dump(self.to_dict(), handle)
        except OSError as err:  # pragma: no cover - defensive
            _LOGGER.debug("Could not persist daily-cap state: %s", err)

    def load(self) -> None:
        """Restore state synchronously at startup, leaving missing state unchanged.

        Read/JSON/ValueError failures are logged; a new tracker then remains empty.
        Other malformed state, including TypeError from load_dict, propagates.
        """
        if not self.state_path or not os.path.exists(self.state_path):
            return
        try:
            with open(self.state_path, encoding="utf-8") as handle:
                self.load_dict(json.load(handle))
        except (OSError, ValueError) as err:  # pragma: no cover - defensive
            _LOGGER.warning("Could not read daily-cap state: %s", err)


# --- audio helpers -----------------------------------------------------------
def pcm_to_wav(pcm: bytes, rate: int, width: int, channels: int) -> bytes:
    """Wrap raw PCM in a WAV container synchronously without resampling.

    Args:
        pcm (bytes): Interleaved PCM frames matching the supplied format.
        rate (int): Positive sample rate in Hz.
        width (int): Sample width in bytes, from 1 through 4.
        channels (int): Positive channel count.

    Returns:
        bytes: WAV header and frames.

    Raises:
        wave.Error: Rate, sample width or channel count is invalid.

    """
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(width)
        wav.setframerate(rate)
        wav.writeframes(pcm)
    return buf.getvalue()


def wav_to_pcm(data: bytes) -> tuple[bytes, int, int, int]:
    """Decode an uncompressed WAV synchronously without resampling.

    Args:
        data (bytes): Complete WAV container.

    Returns:
        tuple[bytes, int, int, int]: PCM frames, rate in Hz, width in bytes, channels.

    Raises:
        wave.Error: Unsupported or malformed WAV format.
        EOFError: Truncated container header.

    """
    with wave.open(io.BytesIO(data), "rb") as wav:
        return (
            wav.readframes(wav.getnframes()),
            wav.getframerate(),
            wav.getsampwidth(),
            wav.getnchannels(),
        )


# --- Waven client ------------------------------------------------------------
class WavenError(Exception):
    """Base for Waven API failures; a subset of the integration's api.py hierarchy.

    Not pinned by a parity test. The proxy has no scope, household-cap or
    sync-limit classes and a 5xx is a plain WavenError, so those are logged
    under other classes (a missing scope reads as a rejected key).
    """


class WavenAuthError(WavenError):
    """Invalid API key, or the account is disabled (HTTP 401/403)."""


class WavenQuotaError(WavenError):
    """Server-side usage limit hit (HTTP 402/429)."""


class WavenConsentError(WavenError):
    """Account hasn't accepted the current ToS/Privacy (HTTP 428)."""


class WavenModelRetiredError(WavenError):
    """The server retired the requested model (HTTP 400 ``model_retired``) —
    e.g. OmniVoice after the move to Chatterbox. Only an add-on update helps."""


def _error_code(body: str) -> str | None:
    """``detail.error`` (or ``error.code``) from a Waven error body, if any.

    Two of the three envelopes the integration's ``api._error_code`` accepts
    (it also reads a top-level ``error_code``).
    """
    try:
        payload = json.loads(body) if body else None
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    error = payload.get("error")
    if isinstance(error, dict) and isinstance(error.get("code"), str):
        return error["code"]
    detail = payload.get("detail")
    if isinstance(detail, dict) and isinstance(detail.get("error"), str):
        return detail["error"]
    return None


def raise_for_waven_status(status: int, body: str = "") -> None:
    """Classify a Waven HTTP status.

    `resp.raise_for_status()` collapsed 401, 428 and 429 into one
    ``ClientResponseError`` that the handler logged as a generic "STT failed" —
    so the three states a user can actually DO something about (bad key, terms
    not accepted, out of minutes) were indistinguishable in the add-on log,
    which is the only surface this headless process has.

    Args:
        status (int): HTTP status; below 400 returns without raising.
        body (str): Response text; most messages quote its first 200 chars.

    Raises:
        WavenAuthError: 401 or any 403, including ``insufficient_scope``.
        WavenConsentError: 428.
        WavenQuotaError: 402 or any 429, including ``household_daily_cap``.
        WavenModelRetiredError: 400 with error code ``model_retired``.
        WavenError: Any other status >= 400, 5xx included.

    """
    if status in (401, 403):
        raise WavenAuthError(f"Authentication failed ({status}): {body[:200]}")
    if status == 428:
        raise WavenConsentError(
            "This Waven account hasn't accepted the current Terms of Service "
            "and Privacy Policy. Accept them in the Waven dashboard, then retry."
        )
    if status in (402, 429):
        raise WavenQuotaError(f"Usage limit reached ({status}): {body[:200]}")
    if status == 400 and _error_code(body) == "model_retired":
        raise WavenModelRetiredError(
            f"Waven retired the requested voice model: {body[:200]}"
        )
    if status >= 400:
        raise WavenError(f"Request failed ({status}): {body[:200]}")


def _log_api_failure(what: str, err: BaseException) -> None:
    """One log line per failure class, worded so a user can act on it."""
    if isinstance(err, WavenAuthError):
        _LOGGER.error(
            "%s failed: Waven rejected the API key. Check `api_key` in the "
            "add-on configuration (it should begin with wvn_ or wvt_ and be active).",
            what,
        )
    elif isinstance(err, WavenConsentError):
        _LOGGER.error(
            "%s failed: %s (Speech-to-text and text-to-speech are both blocked "
            "until the terms are accepted.)",
            what,
            err,
        )
    elif isinstance(err, WavenModelRetiredError):
        _LOGGER.error(
            "%s failed: %s. Update the Waven Wyoming Proxy add-on to the latest "
            "version; stock Kokoro voices are unaffected.",
            what,
            err,
        )
    elif isinstance(err, WavenQuotaError):
        _LOGGER.error(
            "%s failed: the Waven account has reached its usage limit. This is "
            "the SERVER-side quota, not this add-on's daily cap.",
            what,
        )
    else:
        _LOGGER.error("%s failed: %s", what, err)


class WavenAPI:
    """Send asynchronous STT/TTS requests through a caller-owned aiohttp session.

    Args:
        session (aiohttp.ClientSession): Open session; the caller closes it.
        cfg (Config): API host, key, voice, model and retention preferences.

    """

    def __init__(self, session: aiohttp.ClientSession, cfg: Config) -> None:
        self._session = session
        self._cfg = cfg

    def _headers(self) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self._cfg.api_key}",
            SOURCE_HEADER: SOURCE_VALUE,
        }
        if not self._cfg.retain_audio:
            headers[RETENTION_HEADER] = "false"
        return headers

    async def transcribe(self, wav_bytes: bytes, language: str | None = None) -> str:
        """Transcribe on the event loop with a 60 s total timeout and no retry.

        Args:
            wav_bytes (bytes): Complete WAV utterance.
            language (str | None): Language hint; empty uses the configured default.

        Returns:
            str: Transcript, defaulting to empty when absent.

        Raises:
            WavenError: HTTP auth, quota, consent or other API refusal (typed subclasses).
            aiohttp.ClientError: Transport or response decoding failure.
            TimeoutError: The request exceeds 60 s.

        """
        form = aiohttp.FormData()
        form.add_field(
            "file", wav_bytes, filename="utterance.wav", content_type="audio/wav"
        )
        form.add_field("model", self._cfg.stt_model)
        form.add_field("language", language or self._cfg.stt_language)
        async with self._session.post(
            f"{self._cfg.host}/api/v1/stt/transcribe",
            headers=self._headers(),
            data=form,
            timeout=aiohttp.ClientTimeout(total=60),
        ) as resp:
            if resp.status != 200:
                raise_for_waven_status(resp.status, await resp.text())
            data = await resp.json()
        return data.get("text", "") or ""

    async def list_clones(self) -> list[tuple[str, str]]:
        """The account's cloned voices as ``(id, name)``; empty on any failure.

        Runs once at startup, so a slow or refused request must not keep the
        service from starting: 5 s limit, and the stock voices still work.
        """
        try:
            async with self._session.get(
                f"{self._cfg.host}/api/v1/voice-gallery",
                headers=self._headers(),
                params={"limit": "200"},
                timeout=aiohttp.ClientTimeout(total=5),
            ) as resp:
                if resp.status != 200:
                    raise_for_waven_status(resp.status, await resp.text())
                items = (await resp.json()).get("items") or []
                return [
                    (str(item["id"]), str(item.get("name") or item["id"]))
                    for item in items
                    if item.get("id")
                ]
        except Exception as err:  # noqa: BLE001 - optional; never block startup
            _LOGGER.warning(
                "Could not list your cloned voices, so Home Assistant will not "
                "offer them until the add-on restarts: %s",
                err or type(err).__name__,
            )
            return []

    async def synthesize(
        self, text: str, voice: str | None, language: str | None = None
    ) -> bytes:
        """Generate and fetch WAV on the event loop, once per leg with 60 s timeouts.

        Args:
            text (str): Text to speak.
            voice (str | None): Kokoro/gallery value; empty uses the configured default.
            language (str | None): Chatterbox language; empty uses stt_language,
                unsupported becomes Auto.

        Returns:
            bytes: Downloaded WAV; no retry even if a no-retain download is interrupted.

        Raises:
            WavenError: HTTP auth, quota, consent, retired model or other API refusal.
            aiohttp.ClientError: Transport or response decoding failure.
            TimeoutError: Either request exceeds 60 s.
            RuntimeError: Generate response omits the audio file reference.

        """
        model, speaker, gallery_id = parse_voice(voice, self._cfg.default_voice)
        form = aiohttp.FormData()
        form.add_field("model", model)
        form.add_field("text", text)
        form.add_field("format", TTS_FORMAT)  # always WAV → wav_to_pcm needs it
        # Chatterbox's Auto only guesses non-Latin scripts (else English), so a
        # Chatterbox voice gets the client's language when it is supported.
        form.add_field(
            "language",
            # Home Assistant names the voice but not the language. Auto already
            # recognises other scripts; for Latin text use the household's.
            clone_language(
                language or (self._cfg.stt_language if _mostly_latin(text) else None)
            )
            if model == "chatterbox"
            else "Auto",
        )
        if gallery_id:
            form.add_field("gallery_voice_id", gallery_id)
        elif speaker:
            form.add_field("speaker", speaker)
        # Left out at 1.0: an explicit speed would override an SSML rate.
        if self._cfg.speech_speed != DEFAULT_SPEECH_SPEED:
            form.add_field("speed", str(self._cfg.speech_speed))

        async with self._session.post(
            f"{self._cfg.host}/api/v1/generate",
            headers=self._headers(),
            data=form,
            timeout=aiohttp.ClientTimeout(total=60),
        ) as resp:
            if resp.status != 200:
                raise_for_waven_status(resp.status, await resp.text())
            meta = await resp.json()

        file_path = meta.get("file")
        if not file_path:
            raise RuntimeError("TTS response missing file reference")
        url = (
            file_path
            if file_path.startswith("http")
            else f"{self._cfg.host}{file_path}"
        )
        # Single-shot on purpose — there is nothing safe to retry here. The POST
        # above already billed the synthesis, and under retain_audio=False the
        # backend burns the clip once this GET's response has been sent, so a
        # transfer that dies part-way has already destroyed the file and a
        # second GET would only 404. Either way the exception reaches
        # `_do_tts`, which logs it and answers with an empty
        # AudioStart/AudioStop: Home Assistant receives an empty clip and stays
        # silent for that one utterance (there is no local-TTS fallback — HA
        # plays what this Wyoming service returns, and this returns nothing).
        async with self._session.get(
            url, headers=self._headers(), timeout=aiohttp.ClientTimeout(total=60)
        ) as resp:
            if resp.status != 200:
                raise_for_waven_status(resp.status, await resp.text())
            return await resp.read()


# --- Wyoming handler ---------------------------------------------------------
class WavenEventHandler(AsyncEventHandler):
    """Serve one Wyoming connection on the event loop with a shared daily cap.

    Args:
        wyoming_info (Info): Cached ASR/TTS discovery catalogue.
        cfg (Config): Shared settings; language overrides remain connection-local.
        api (WavenAPI): Shared asynchronous API client.
        cap (DailyCap): Shared tracker; each request holds its preflight seconds until charged.
        *args: Positional connection arguments forwarded to AsyncEventHandler.
        **kwargs: Keyword connection arguments forwarded to AsyncEventHandler.

    """

    def __init__(
        self,
        wyoming_info: Info,
        cfg: Config,
        api: WavenAPI,
        cap: DailyCap,
        *args,
        **kwargs,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._wyoming_info_event = wyoming_info.event()
        self._cfg = cfg
        self._api = api
        self._cap = cap
        self._audio = bytearray()
        self._rate = 16000
        self._width = 2
        self._channels = 1
        # Set when the buffer hit MAX_UTTERANCE_SECONDS and we answered early.
        self._overflowed = False
        # Per-connection (HA opens a fresh connection per STT request) — never
        # mutate the shared Config.
        self._language = cfg.stt_language
        # Streamed speech, between SynthesizeStart and SynthesizeStop.
        self._speech: SpeechSegmenter | None = None
        self._speech_voice: SynthesizeVoice | None = None
        self._speech_format: tuple[int, int, int] | None = None
        self._speech_failed = False

    @staticmethod
    def _today() -> str:
        # `date.today()` is the LOCAL date, so the cap resets at the container's
        # local midnight. As an HA add-on the Supervisor injects the household's
        # TZ, which is what we want. Under a plain `docker run` the container
        # defaults to UTC unless the operator passes `-e TZ=...` — documented in
        # the README, since a household several hours off UTC would otherwise
        # see the cap reset at a surprising hour.
        import datetime

        return datetime.date.today().isoformat()

    def _max_audio_bytes(self) -> int:
        """Byte ceiling for the current stream format (see MAX_UTTERANCE_SECONDS)."""
        per_second = self._rate * self._width * self._channels
        if per_second <= 0:
            per_second = 16000 * 2
        return int(MAX_UTTERANCE_SECONDS * per_second)

    async def handle_event(self, event: Event) -> bool:
        """Dispatch Wyoming events on the event loop, ignoring unknown event types.

        Buffers at most WAVEN_MAX_UTTERANCE_SECONDS (default 600), then transcribes
        once and ignores further chunks until AudioStop. WAV conversion runs here;
        completed usage saves run in asyncio.to_thread. STT API failures return an
        empty transcript; TTS API/decode failures return empty AudioStart/AudioStop.

        Args:
            event (Event): Describe, Transcribe, PCM audio or Synthesize protocol event.

        Returns:
            bool: True to continue the connection, including ignored events.

        Raises:
            OSError: Connection writes fail; malformed events/PCM may also propagate.

        """
        if Describe.is_type(event.type):
            await self.write_event(self._wyoming_info_event)
            return True

        # --- STT ---
        if Transcribe.is_type(event.type):
            transcribe = Transcribe.from_event(event)
            if transcribe.language:
                self._language = transcribe.language
            return True

        if AudioStart.is_type(event.type):
            start = AudioStart.from_event(event)
            self._rate, self._width, self._channels = (
                start.rate,
                start.width,
                start.channels,
            )
            self._audio = bytearray()
            self._overflowed = False
            return True

        if AudioChunk.is_type(event.type):
            chunk = AudioChunk.from_event(event)
            if self._overflowed:
                # Already transcribed and answered; the rest of the stream is
                # ignored wholesale (format included) until the next AudioStop.
                return True
            # Format is latched at AudioStart, or — for a client that streams
            # chunks without one — at the first chunk. Re-latching on EVERY
            # chunk is what we must not do: a stream whose format drifts
            # mid-utterance had its already-buffered bytes reinterpreted at the
            # new rate/width, so the WAV header we build disagrees with most of
            # its own payload — garbage transcript, wrong billed duration.
            #
            # With an empty buffer there is nothing to reinterpret and no
            # declared format to trust (self._rate/_width/_channels are only
            # the constructor's 16k/16-bit/mono guess), so adopting the chunk's
            # own format is strictly better than dropping every chunk of the
            # utterance as a "mismatch". Drift is only rejected once bytes are
            # buffered under a known format.
            if not self._audio:
                self._rate, self._width, self._channels = (
                    chunk.rate,
                    chunk.width,
                    chunk.channels,
                )
            elif (chunk.rate, chunk.width, chunk.channels) != (
                self._rate,
                self._width,
                self._channels,
            ):
                _LOGGER.warning(
                    "Ignoring audio chunk with format %s/%s/%s; this "
                    "utterance is already buffered as %s/%s/%s.",
                    chunk.rate,
                    chunk.width,
                    chunk.channels,
                    self._rate,
                    self._width,
                    self._channels,
                )
                return True
            self._audio.extend(chunk.audio)
            if len(self._audio) > self._max_audio_bytes():
                # Force-finish rather than keep growing: nothing guarantees an
                # AudioStop ever arrives, and an unbounded buffer OOM-kills the
                # add-on on Pi-class hardware. Truncate to the ceiling, answer
                # with what we have, and ignore the rest of the stream.
                self._overflowed = True
                del self._audio[self._max_audio_bytes() :]
                _LOGGER.warning(
                    "Utterance exceeded %.0f s without an AudioStop; "
                    "transcribing the first %.0f s and ignoring the rest.",
                    MAX_UTTERANCE_SECONDS,
                    MAX_UTTERANCE_SECONDS,
                )
                text = await self._finish_stt()
                await self.write_event(Transcript(text=text).event())
                self._audio = bytearray()
            return True

        if AudioStop.is_type(event.type):
            if self._overflowed:
                # Already answered when the buffer overflowed; a second
                # Transcript would confuse the client's state machine.
                self._overflowed = False
                return True
            text = await self._finish_stt()
            await self.write_event(Transcript(text=text).event())
            self._audio = bytearray()
            return True

        # --- TTS ---
        # Streaming: speak each sentence as soon as its text is complete. Events
        # are handled one at a time, so the pieces stay in order.
        if SynthesizeStart.is_type(event.type):
            self._speech_voice = SynthesizeStart.from_event(event).voice
            name = self._speech_voice.name if self._speech_voice else None
            model, _, _ = parse_voice(name, self._cfg.default_voice)
            self._speech = SpeechSegmenter(model)
            self._speech_format = None
            self._speech_failed = False
            return True

        if SynthesizeChunk.is_type(event.type):
            if self._speech is not None:
                text = SynthesizeChunk.from_event(event).text
                for piece in self._speech.feed(text):
                    await self._speak_piece(piece)
            return True

        if SynthesizeStop.is_type(event.type):
            if self._speech is not None:
                if rest := self._speech.flush():
                    await self._speak_piece(rest)
                self._speech = None
                if self._speech_format is not None:
                    await self.write_event(AudioStop().event())
                await self.write_event(SynthesizeStopped().event())
            return True

        if Synthesize.is_type(event.type):
            # Inside a stream this repeats the whole text for servers that
            # cannot stream.
            if self._speech is None:
                await self._do_tts(Synthesize.from_event(event))
            return True

        return True

    def _charge(self, seconds: float) -> None:
        """Count actual usage in memory and log any threshold crossed.

        Callers release the estimate immediately before charging and save
        off the event loop once the response is ready.
        """
        self._cap.add(self._today(), seconds, persist=False)
        for threshold in self._cap.newly_crossed():
            if threshold >= 100:
                _LOGGER.warning(
                    "Daily voice cap reached (%s min). Cloud voice is paused "
                    "until local midnight: Home Assistant receives an empty "
                    "clip and stays silent for each spoken response, and "
                    "speech-to-text returns an empty transcript. Nothing else "
                    "changes — automations keep running.",
                    self._cap.cap_minutes,
                )
            else:
                _LOGGER.warning(
                    "Daily voice cap %d%% used (%.1f of %s min).",
                    threshold,
                    self._cap.used_minutes,
                    self._cap.cap_minutes,
                )

    async def _finish_stt(self) -> str:
        if not self._audio:
            return ""
        # The whole utterance is buffered by now, so unlike the streaming
        # integration we can pre-flight against its REAL duration and decline
        # before spending the minute upstream.
        seconds = len(self._audio) / float(
            self._rate * self._width * self._channels or 1
        )
        if self._cap.would_exceed(self._today(), seconds):
            _LOGGER.warning("STT declined: daily cap reached")
            return ""
        wav_bytes = pcm_to_wav(
            bytes(self._audio), self._rate, self._width, self._channels
        )
        # Hold the utterance while it is transcribed, so a concurrent request
        # is admitted against what is left; any failure or cancel releases it.
        hold = self._cap.reserve(seconds)
        try:
            text = await self._api.transcribe(wav_bytes, language=self._language)
        except Exception as err:  # noqa: BLE001 - degrade gracefully, never crash the conn
            _log_api_failure("STT", err)
            return ""
        finally:
            self._cap.release(hold)
        self._charge(seconds)
        await asyncio.to_thread(self._cap.save)
        return text

    async def _synthesize(
        self, text: str, voice: SynthesizeVoice | None, *, check_cap: bool = True
    ) -> tuple[bytes, int, int, int] | None:
        """Generate and count one clip as PCM; None, once logged, on any refusal."""
        # Same rough speaking-rate estimate the integration uses for its
        # pre-flight; the real duration is charged after synthesis.
        chars_per_second = _CHARS_PER_SECOND * self._cfg.speech_speed
        estimate = max(1.0, len(text or "") / chars_per_second)
        if check_cap and self._cap.would_exceed(self._today(), estimate):
            _LOGGER.warning("TTS declined: daily cap reached")
            return None
        hold = self._cap.reserve(estimate)
        try:
            wav_bytes = await self._api.synthesize(
                text, voice.name if voice else None, voice.language if voice else None
            )
            clip = wav_to_pcm(wav_bytes)
        except Exception as err:  # noqa: BLE001
            _log_api_failure("TTS", err)
            return None
        finally:
            self._cap.release(hold)
        pcm, rate, width, channels = clip
        # Count the complete clip before playback, even if the client disconnects.
        self._charge(len(pcm) / float(rate * width * channels or 1))
        return clip

    async def _write_pcm(self, pcm: bytes, rate: int, width: int, channels: int):
        # Stream in ~50 ms frames so playback can start promptly.
        frame_bytes = max(1, rate // 20) * width * channels
        for offset in range(0, len(pcm), frame_bytes):
            await self.write_event(
                AudioChunk(
                    rate=rate,
                    width=width,
                    channels=channels,
                    audio=pcm[offset : offset + frame_bytes],
                ).event()
            )

    async def _speak_piece(self, text: str) -> None:
        """Speak one piece of a stream. After a failure the rest stays silent."""
        if self._speech_failed:
            return
        # The cap is checked once: a reply that has started is allowed to finish.
        clip = await self._synthesize(
            text, self._speech_voice, check_cap=self._speech_format is None
        )
        if clip is None:
            await self._fail_speech()
            return
        await asyncio.to_thread(self._cap.save)
        pcm, *audio_format = clip
        if self._speech_format is None:
            self._speech_format = tuple(audio_format)
            rate, width, channels = audio_format
            await self.write_event(
                AudioStart(rate=rate, width=width, channels=channels).event()
            )
        elif self._speech_format != tuple(audio_format):
            _LOGGER.error("TTS stopped: Waven changed audio format mid-reply")
            await self._fail_speech()
            return
        await self._write_pcm(pcm, *audio_format)

    async def _fail_speech(self) -> None:
        # Without an error Home Assistant caches the silent or cut-off clip and
        # replays it every time the same text is spoken.
        self._speech_failed = True
        await self.write_event(Error(text="Waven could not speak this reply").event())

    async def _do_tts(self, synth: Synthesize) -> None:
        clip = await self._synthesize(synth.text, synth.voice)
        if clip is None:
            # Emit an empty start/stop so the client isn't left hanging.
            await self.write_event(AudioStart(rate=22050, width=2, channels=1).event())
            await self.write_event(AudioStop().event())
            return
        pcm, rate, width, channels = clip
        try:
            await self.write_event(
                AudioStart(rate=rate, width=width, channels=channels).event()
            )
            await self._write_pcm(pcm, rate, width, channels)
            await self.write_event(AudioStop().event())
        finally:
            await asyncio.to_thread(self._cap.save)


def build_info(clones: list[tuple[str, str]] | None = None) -> Info:
    """Return Wyoming Info advertising every voice and the STT languages.

    The voice decides the model: ``kokoro:`` ids use Kokoro; Chatterbox's own
    voice and the account's ``clones`` use Chatterbox, in any TTS language.
    """
    voices = [
        TtsVoice(
            name=f"kokoro:{vid}",
            description=desc,
            attribution=_ATTRIBUTION,
            installed=True,
            version=None,
            languages=[lang],
        )
        for vid, desc, lang in _KOKORO_VOICES
    ]
    chatterbox = [(CHATTERBOX_VOICE_VALUE, CHATTERBOX_VOICE_LABEL)]
    chatterbox += [(f"gallery:{vid}", f"Clone: {name}") for vid, name in clones or []]
    voices += [
        TtsVoice(
            name=value,
            description=label,
            attribution=_ATTRIBUTION,
            installed=True,
            version=None,
            languages=_TTS_LANGUAGES,
        )
        for value, label in chatterbox
    ]
    return Info(
        asr=[
            AsrProgram(
                name="waven",
                description="Waven hosted speech-to-text",
                attribution=_ATTRIBUTION,
                installed=True,
                version=VERSION,
                models=[
                    AsrModel(
                        name="waven-stt",
                        description="Waven cloud STT (Parakeet / Cohere Transcribe)",
                        attribution=_ATTRIBUTION,
                        installed=True,
                        languages=_STT_LANGUAGES,
                        version=None,
                    )
                ],
            )
        ],
        tts=[
            TtsProgram(
                name="waven",
                description="Waven hosted text-to-speech",
                attribution=_ATTRIBUTION,
                installed=True,
                version=VERSION,
                voices=voices,
                supports_synthesize_streaming=True,
            )
        ],
    )


# --- Supervisor discovery ----------------------------------------------------
# Official Wyoming add-ons (wyoming-piper, wyoming-whisper, ...) announce
# themselves to Home Assistant through the Supervisor discovery API once their
# server is listening: `config.yaml` lists `discovery: [wyoming]` and the add-on
# POSTs `{"service": "wyoming", "config": {"uri": "tcp://<hostname>:<port>"}}`
# to http://supervisor/discovery with its SUPERVISOR_TOKEN. HA's Wyoming
# integration then shows a "Discovered" card that connects over the internal
# hassio network by the add-on's hostname, so no host port is needed.
#
# Only an add-on gets a SUPERVISOR_TOKEN, so a plain `docker run` skips this.
# A failed announcement is logged and never stops the server: the manual
# Wyoming Protocol setup still works.
SUPERVISOR_DISCOVERY_URL = "http://supervisor/discovery"
DISCOVERY_SERVICE = "wyoming"
_DISCOVERY_ATTEMPTS = 5
_DISCOVERY_READY_TIMEOUT = 30.0


def discovery_payload(uri: str, hostname: str) -> dict | None:
    """The Supervisor discovery body for a ``tcp://`` bind URI, else None.

    The bind host (usually 0.0.0.0) is not what HA should dial: the add-on is
    reachable on the hassio network by its container hostname, which is what
    the official add-ons advertise too.
    """
    parts = urlsplit(uri)
    if parts.scheme != "tcp" or parts.port is None:
        return None
    return {
        "service": DISCOVERY_SERVICE,
        "config": {"uri": f"tcp://{hostname}:{parts.port}"},
    }


async def _wait_until_listening(uri: str, timeout: float) -> bool:
    """Poll the bind address until it accepts a TCP connection."""
    parts = urlsplit(uri)
    host = parts.hostname or "127.0.0.1"
    if host in ("0.0.0.0", "::"):
        host = "127.0.0.1"
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        try:
            _reader, writer = await asyncio.open_connection(host, parts.port)
        except OSError:
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(0.25)
            continue
        writer.close()
        try:
            await writer.wait_closed()
        except OSError:  # pragma: no cover - peer already gone
            pass
        return True


async def announce_to_supervisor(
    session: aiohttp.ClientSession,
    uri: str,
    token: str,
    *,
    hostname: str | None = None,
    url: str = SUPERVISOR_DISCOVERY_URL,
    attempts: int = _DISCOVERY_ATTEMPTS,
    retry_delay: float = 2.0,
    ready_timeout: float = _DISCOVERY_READY_TIMEOUT,
) -> bool:
    """Tell the Supervisor (and so Home Assistant) where this Wyoming server is.

    Returns True once the Supervisor accepted the announcement. Never raises:
    discovery is a convenience on top of the manual setup, not a dependency.
    """
    payload = discovery_payload(uri, hostname or socket.gethostname())
    if payload is None:
        _LOGGER.info("Supervisor discovery skipped: %s is not a tcp:// URI", uri)
        return False
    if not await _wait_until_listening(uri, ready_timeout):
        _LOGGER.error(
            "Supervisor discovery skipped: the Wyoming server on %s never "
            "accepted a connection",
            uri,
        )
        return False

    headers = {"Authorization": f"Bearer {token}"}
    for attempt in range(1, attempts + 1):
        try:
            async with session.post(
                url,
                json=payload,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                if resp.status == 200:
                    _LOGGER.info(
                        "Sent Wyoming discovery to Home Assistant (%s)",
                        payload["config"]["uri"],
                    )
                    return True
                body = (await resp.text())[:200]
                if 400 <= resp.status < 500:
                    # A refusal (e.g. a manifest without `discovery: [wyoming]`)
                    # will not change on retry.
                    _LOGGER.error(
                        "Supervisor refused the Wyoming discovery (HTTP %s): %s",
                        resp.status,
                        body,
                    )
                    return False
                _LOGGER.warning(
                    "Supervisor discovery attempt %d/%d failed (HTTP %s): %s",
                    attempt,
                    attempts,
                    resp.status,
                    body,
                )
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            _LOGGER.warning(
                "Supervisor discovery attempt %d/%d failed: %s", attempt, attempts, err
            )
        if attempt < attempts:
            await asyncio.sleep(retry_delay * attempt)
    _LOGGER.error(
        "Could not send Wyoming discovery to Home Assistant; add the service "
        "manually (Wyoming Protocol, host = this add-on, port = %s)",
        urlsplit(uri).port,
    )
    return False


async def main() -> None:
    """Run the Wyoming server until cancelled, closing its owned HTTP session.

    Reads CLI/env/options and cap state synchronously at event-loop startup.
    Supervisor discovery waits up to 30 s for readiness, then tries at most
    five 10 s POSTs with 2/4/6/8 s delays; absence of a token skips discovery.

    Raises:
        SystemExit: CLI help/invalid arguments or a missing API key stops startup.
        OSError: Binding the server fails.
        ValueError: Configuration conversion or URI parsing fails.

    """
    parser = argparse.ArgumentParser(description="Waven Wyoming proxy")
    parser.add_argument("--uri", help="Wyoming bind URI (overrides config)")
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(level=logging.DEBUG if args.debug else logging.INFO)

    cfg = Config.load()
    if args.uri:
        cfg.uri = args.uri
    if not cfg.api_key:
        raise SystemExit("No Waven API key configured (set api_key / WAVEN_API_KEY).")

    # /data is the add-on's persistent volume; plain `docker run` users can point
    # WAVEN_STATE_PATH at a mounted file. Unset means /data/waven_cap.json (a
    # failed write is ignored); set it to an empty string for no persistence.
    cap = DailyCap(
        cfg.daily_cap_minutes,
        state_path=os.environ.get("WAVEN_STATE_PATH", "/data/waven_cap.json"),
    )
    cap.load()

    _LOGGER.info(
        "Waven Wyoming proxy %s listening on %s (host=%s, daily cap=%s)",
        VERSION,
        cfg.uri,
        cfg.host,
        f"{cfg.daily_cap_minutes} min" if cfg.daily_cap_minutes > 0 else "disabled",
    )
    async with aiohttp.ClientSession() as session:
        api = WavenAPI(session, cfg)
        info = build_info(await api.list_clones())
        server = AsyncServer.from_uri(cfg.uri)
        # SUPERVISOR_TOKEN is injected into every add-on and into nothing else,
        # so it doubles as "running under the Supervisor".
        token = os.environ.get("SUPERVISOR_TOKEN")
        discovery = (
            asyncio.create_task(announce_to_supervisor(session, cfg.uri, token))
            if token
            else None
        )
        try:
            await server.run(partial(WavenEventHandler, info, cfg, api, cap))
        finally:
            if discovery is not None:
                discovery.cancel()


if __name__ == "__main__":
    asyncio.run(main())
