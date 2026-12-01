"""Human-sounding phone audio for the secretary, cached so it plays at once.

Why: Twilio <Say> with a generative voice has to synthesize on every call
before the caller hears anything, and callers said the old voice sounded
like a robot. Here the fixed lines (greeting, voicemail prompt, goodbyes)
are rendered ONCE at startup with OpenAI TTS (gpt-4o-mini-tts, warm casual
voice) on the OPENAI_API_KEY the app already has, kept in memory, and
served as MP3 from GET /api/twilio/voice/audio/<key>.mp3 for <Play>.

Dynamic AI replies are rendered on the fly only when that finishes inside
a short budget (PHONE_TTS_REPLY_TIMEOUT, default 0 = off: the Dec 1
recorded test showed OpenAI TTS never finished inside 1.2 s, so it only
added dead air before the <Say> fallback). If it is slower,
the key is missing, or anything fails, the TwiML falls back to <Say> with
the MISSED_CALL_VOICE voice. A call never waits on this module.

Settings (all optional):
    PHONE_TTS             "openai" (default) or "off" (always <Say>)
    PHONE_TTS_MODEL       default gpt-4o-mini-tts
    PHONE_TTS_VOICE       default marin
    PHONE_TTS_STYLE       delivery instructions for the voice
    PHONE_TTS_REPLY_TIMEOUT  seconds to wait for a dynamic reply, 0-3 (default 0)

Cost: fixed lines are rendered once per deploy (a few hundred characters).
A <Play> of cached audio has no Twilio TTS charge.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import secrets
import threading
from collections import OrderedDict
from typing import Iterable, Optional

log = logging.getLogger("bloodhound.voice_audio")

AUDIO_PATH = "/api/twilio/voice/audio/"
DEFAULT_MODEL = "gpt-4o-mini-tts"
DEFAULT_VOICE = "marin"
DEFAULT_STYLE = (
    "You're a friendly, laid-back young woman answering the phone for a small "
    "New Orleans handyman business. Warm, easy, a touch of Southern charm. "
    "Talk like a real person at a front desk: relaxed, a little upbeat, natural "
    "conversational pace, slightly quick. Not salesy, not an announcer, no "
    "dramatic pauses."
)
MAX_ITEMS = 300
_KEY_RE = re.compile(r"^[a-f0-9]{32}$")
# Per-process salt: dynamic reply URLs (which can carry a caller's name)
# cannot be guessed from the text.
_SALT = secrets.token_hex(16)

_lock = threading.Lock()
_audio: "OrderedDict[str, bytes]" = OrderedDict()
_stats = {"rendered": 0, "failed": 0, "last_error": ""}


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def enabled() -> bool:
    return _env("PHONE_TTS", "openai").lower() != "off" and bool(_env("OPENAI_API_KEY"))


def _settings() -> tuple:
    return (
        _env("PHONE_TTS_MODEL", DEFAULT_MODEL) or DEFAULT_MODEL,
        _env("PHONE_TTS_VOICE", DEFAULT_VOICE) or DEFAULT_VOICE,
        _env("PHONE_TTS_STYLE", DEFAULT_STYLE) or DEFAULT_STYLE,
    )


def reply_timeout() -> float:
    try:
        value = float(_env("PHONE_TTS_REPLY_TIMEOUT", "0"))
    except ValueError:
        return 0.0
    return max(0.0, min(value, 3.0))


def _norm(text: str) -> str:
    return " ".join(str(text or "").split())


def key_for(text: str) -> str:
    model, voice, style = _settings()
    raw = "|".join((_SALT, model, voice, style, _norm(text)))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def get_audio(key: str) -> Optional[bytes]:
    if not _KEY_RE.fullmatch(key or ""):
        return None
    with _lock:
        data = _audio.get(key)
        if data is not None:
            _audio.move_to_end(key)
        return data


def _store(key: str, data: bytes) -> None:
    with _lock:
        _audio[key] = data
        _audio.move_to_end(key)
        while len(_audio) > MAX_ITEMS:
            _audio.popitem(last=False)


def reset() -> None:
    with _lock:
        _audio.clear()


def audio_url(text: str) -> Optional[str]:
    """Absolute URL of cached audio for this exact line, or None."""
    if not enabled() or not _norm(text):
        return None
    key = key_for(text)
    with _lock:
        if key not in _audio:
            return None
    from services.missed_call_service import public_origin
    origin = public_origin()
    if not origin:
        return None
    return f"{origin}{AUDIO_PATH}{key}.mp3"


async def _synthesize(text: str) -> bytes:
    from openai import AsyncOpenAI

    model, voice, style = _settings()
    client = AsyncOpenAI(api_key=_env("OPENAI_API_KEY"), max_retries=0, timeout=10.0)
    kwargs = {"model": model, "voice": voice, "input": _norm(text)[:600],
              "response_format": "mp3"}
    if model.startswith("gpt-"):
        # extra_body works on every openai>=1.x; `instructions=` needs a newer SDK.
        kwargs["extra_body"] = {"instructions": style}
    resp = await client.audio.speech.create(**kwargs)
    data = resp.content if hasattr(resp, "content") else await resp.aread()
    if not data or len(data) < 200:
        raise ValueError("empty audio")
    return bytes(data)


async def render(text: str) -> bool:
    """Make sure this line is cached. True when audio is ready."""
    if not enabled() or not _norm(text):
        return False
    key = key_for(text)
    if get_audio(key) is not None:
        return True
    try:
        data = await _synthesize(text)
    except Exception as exc:  # noqa: BLE001 - <Say> is the fallback
        _stats["failed"] += 1
        _stats["last_error"] = type(exc).__name__
        log.warning("Phone TTS failed, using <Say>: %s", type(exc).__name__)
        return False
    _store(key, data)
    _stats["rendered"] += 1
    return True


async def render_within(text: str, seconds: Optional[float] = None) -> bool:
    """Render a dynamic reply only if it is quick. Never raises."""
    budget = reply_timeout() if seconds is None else seconds
    if budget <= 0 or not enabled():
        return False
    try:
        return await asyncio.wait_for(asyncio.shield(render(text)), budget)
    except Exception:  # noqa: BLE001 - timeout: the render keeps going, call uses <Say>
        return False


async def prerender(lines: Iterable[str]) -> int:
    """Render the fixed lines in parallel. Returns how many are ready."""
    if not enabled():
        return 0
    unique = list(dict.fromkeys(_norm(line) for line in lines if _norm(line)))
    results = await asyncio.gather(*(render(line) for line in unique), return_exceptions=True)
    ready = sum(1 for r in results if r is True)
    log.info("Phone TTS: %s of %s fixed lines ready", ready, len(unique))
    return ready


def status(lines: Iterable[str] = ()) -> dict:
    model, voice, _ = _settings()
    lines = [line for line in lines if _norm(line)]
    with _lock:
        cached = len(_audio)
    return {
        "engine": "openai" if enabled() else "say",
        "model": model,
        "voice": voice,
        "cached_items": cached,
        "fixed_ready": sum(1 for line in lines if audio_url(line)),
        "fixed_total": len(lines),
        "rendered": _stats["rendered"],
        "failed": _stats["failed"],
        "last_error": _stats["last_error"],
    }
