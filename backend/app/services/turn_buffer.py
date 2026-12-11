# backend/app/services/turn_buffer.py
"""Waits for the customer to really finish speaking before the agent answers.

The speech engine (Sarvam VAD) closes a segment after a short silence (STT_SILENCE_MS, ~800 ms).
This buffer then decides how much LONGER to wait before the agent replies:

    clear short answer ("yes", "10 log hain.")      ~0.4 s
    finished-looking sentence                        ~0.7 s
    unfinished ("hamare team mein", "we use Excel and")   up to 5 s  (people who think mid-sentence)
    agent just asked for an email address            ~2.5 s  (spelling takes time)

A customer who pauses 2.5 s or more mid-answer is treated as a slow speaker, and the waits get
longer for the rest of the call. Segments that arrive while waiting are merged into ONE turn.
"""
import asyncio
import logging
import re
import time
from typing import Awaitable, Callable

logger = logging.getLogger(__name__)

HOLD_SHORT = 0.4       # "yes", "no", "10 log hain"
HOLD_SENTENCE = 0.7    # finished-looking sentence
HOLD_UNSURE = 1.4      # no punctuation, could go either way
HOLD_OPEN = 5.0        # clearly unfinished: wait for the rest
HOLD_EMAIL = 2.5       # spelling an email takes time
SLOW_GAP_S = 2.5       # a pause this long mid-answer = slow speaker
MAX_TOTAL_S = 15.0     # never wait longer than this for one turn

_OPEN_END = {
    # English: the sentence is clearly unfinished
    "and", "but", "so", "because", "or", "if", "then", "the", "a", "an", "to", "of", "for", "with",
    "that", "which", "like", "my", "our", "we", "i", "is", "are", "was", "have", "has", "in", "on",
    "at", "about", "around", "maybe", "almost", "total", "also", "actually", "basically", "wait",
    "let", "um", "uh", "umm",
    # Hindi / Hinglish
    "aur", "lekin", "par", "kyunki", "toh", "ki", "ke", "ka", "ko", "se", "mein", "me", "mera",
    "meri", "mere", "hamara", "hamari", "hamare", "matlab", "jaise", "agar", "yaani", "woh", "wo",
    "yeh", "ye", "main", "hum", "phir",
}


def hold_seconds(text: str, last_ai: str = "") -> float:
    """How long to keep waiting after the speech engine's own silence."""
    t = (text or "").strip()
    words = re.findall(r"[\w'\u0900-\u097F]+", t.lower())
    if not words:
        return HOLD_UNSURE
    if words[-1] in _OPEN_END or t.endswith((",", ":", ";", "-", "…", "...")):
        return HOLD_OPEN
    if re.search(r"best email|achha email", (last_ai or "").lower()) and "@" not in t:
        return HOLD_EMAIL
    if len(words) <= 3 or t.endswith("?"):
        return HOLD_SHORT
    if t.endswith((".", "!", "।")):
        return HOLD_SENTENCE
    return HOLD_UNSURE


class TurnBuffer:
    """Collects speech segments and hands ONE merged turn to the agent when the customer is done."""

    def __init__(self, dispatch: Callable[[str], Awaitable[None]],
                 hold_fn: Callable[[str], float]):
        self._dispatch = dispatch
        self._hold_fn = hold_fn
        self._parts: list[str] = []
        self._task: asyncio.Task | None = None
        self._t0 = 0.0
        self._last_final = 0.0
        self._seen_partial = False
        self.slow = False

    @property
    def pending(self) -> str:
        return " ".join(self._parts)

    def add(self, text: str) -> None:
        """A final transcript segment arrived."""
        now = time.monotonic()
        if not self._parts:
            self._t0 = now
        self._parts.append(text.strip())
        self._last_final, self._seen_partial = now, False
        self._arm()

    def still_speaking(self) -> None:
        """A new partial arrived: the customer is talking again, so push the reply back."""
        if not self._parts:
            return
        now = time.monotonic()
        if not self._seen_partial:
            self._seen_partial = True
            if now - self._last_final >= SLOW_GAP_S:
                self.slow = True
        self._arm()

    def close(self) -> None:
        if self._task:
            self._task.cancel()
        self._task, self._parts = None, []

    def _arm(self) -> None:
        if self._task:
            self._task.cancel()
        hold = self._hold_fn(self.pending)
        if self.slow:
            hold = min(hold * 1.8, HOLD_OPEN + 1.0)
        hold = max(0.0, min(hold, MAX_TOTAL_S - (time.monotonic() - self._t0)))
        self._task = asyncio.create_task(self._fire(hold))

    async def _fire(self, hold: float) -> None:
        await asyncio.sleep(hold)
        text, self._parts, self._task = self.pending, [], None
        if text:
            try:
                await self._dispatch(text)
            except Exception:
                logger.exception("turn dispatch failed")