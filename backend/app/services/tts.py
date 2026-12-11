# backend/app/services/tts.py
"""Sarvam AI Text-to-Speech (Bulbul).

  * `lang` ("hi" for Hinglish, anything else for English) picks the voice language. It is sent by the
    browser with every request, and it does NOT read SARVAM_LANGUAGE (that setting is for STT only).
  * Emails are spoken as "z at gmail dot com"; the text shown on screen is unchanged.
  * A little silence is added before and after each clip, so no first or last word is clipped.
"""
import base64
import io
import logging
import re
import wave
from functools import lru_cache

from sarvamai import SarvamAI

from app.config import settings

logger = logging.getLogger(__name__)

_EMAIL = re.compile(r"([A-Za-z0-9._%+-]+)@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")


@lru_cache(maxsize=1)
def _client() -> SarvamAI:
    if not settings.SARVAM_API_KEY:
        raise RuntimeError("SARVAM_API_KEY is missing in backend/.env")
    return SarvamAI(api_subscription_key=settings.SARVAM_API_KEY)


def _merge_wavs(chunks: list[bytes]) -> bytes:
    """Sarvam may split long text into several WAVs; join them into one valid WAV."""
    if len(chunks) == 1:
        return chunks[0]
    out = io.BytesIO()
    with wave.open(out, "wb") as w_out:
        for i, chunk in enumerate(chunks):
            with wave.open(io.BytesIO(chunk), "rb") as w_in:
                if i == 0:
                    w_out.setparams(w_in.getparams())
                w_out.writeframes(w_in.readframes(w_in.getnframes()))
    return out.getvalue()


def _spoken_email(m: re.Match) -> str:
    local = (m.group(1).replace(".", " dot ").replace("_", " underscore ")
             .replace("-", " dash ").replace("+", " plus "))
    domain = m.group(2).replace(".", " dot ")
    return f"{local} at {domain}"


def _speakable(text: str) -> str:
    """z@gmail.com -> 'z at gmail dot com' (only for the voice; the on-screen text is unchanged)."""
    return _EMAIL.sub(_spoken_email, text)


def _pad_wav(wav: bytes, lead_ms: int = 150, tail_ms: int = 300) -> bytes:
    """Add a little silence before and after, so no word is clipped at either end.

    If the audio is not plain PCM WAV, it is returned unchanged.
    """
    try:
        with wave.open(io.BytesIO(wav), "rb") as r:
            params, frames = r.getparams(), r.readframes(r.getnframes())
        unit = params.sampwidth * params.nchannels

        def silence(ms: int) -> bytes:
            return b"\x00" * (int(params.framerate * ms / 1000) * unit)

        out = io.BytesIO()
        with wave.open(out, "wb") as w:
            w.setparams(params)
            w.writeframes(silence(lead_ms) + frames + silence(tail_ms))
        return out.getvalue()
    except Exception:
        logger.warning("Could not pad TTS audio; sending it unchanged")
        return wav


def _tts_language(lang: str | None) -> str:
    """'hi' (Hinglish) -> Hindi voice settings, anything else -> Indian English."""
    return "hi-IN" if (lang or "").lower().startswith("hi") else "en-IN"


def _speaker(lang: str | None) -> str:
    """Optional SARVAM_TTS_SPEAKER_HI in .env for a different Hindi voice; else the normal speaker."""
    if (lang or "").lower().startswith("hi"):
        return getattr(settings, "SARVAM_TTS_SPEAKER_HI", None) or settings.SARVAM_TTS_SPEAKER
    return settings.SARVAM_TTS_SPEAKER


def synthesize(text: str, lang: str | None = None) -> bytes:
    """Synthesize text -> WAV audio bytes. `lang` is 'hi' or 'en' (sent by the browser)."""
    response = _client().text_to_speech.convert(
        language_code=_tts_language(lang),
        text=_speakable(text),
        model=settings.SARVAM_TTS_MODEL,
        speaker=_speaker(lang),
    )
    audios = getattr(response, "audios", None)
    if not audios:
        raise RuntimeError(f"Sarvam TTS returned no audio: {response!r}")
    return _pad_wav(_merge_wavs([base64.b64decode(a) for a in audios]))