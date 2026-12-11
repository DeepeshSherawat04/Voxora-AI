# backend/app/services/transcript_clean.py
"""Cleans up common speech-to-text quirks before text reaches the agent."""
import re

_OK_FORMS = {"ok", "okk", "okay", "okayy", "okey", "okie", "oky", "ohkay", "okkay"}

_DIGITS = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4,
           "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9}
_TEENS = {"ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
          "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19}
_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
         "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90}


def _words_to_number(tokens):
    if len(tokens) >= 2 and all(t in _DIGITS for t in tokens):      # "seven seven" -> 77
        return "".join(str(_DIGITS[t]) for t in tokens)
    if len(tokens) == 1:
        t = tokens[0]
        if t in _TEENS:
            return str(_TEENS[t])
        if t in _TENS:
            return str(_TENS[t])
        if t in _DIGITS and t != "one":
            return str(_DIGITS[t])
    if len(tokens) == 2 and tokens[0] in _TENS and tokens[1] in _DIGITS and _DIGITS[tokens[1]] > 0:
        return str(_TENS[tokens[0]] + _DIGITS[tokens[1]])           # "seventy seven" -> 77
    return None


def normalize_transcript(text: str) -> str:
    t = (text or "").strip()
    if not t:
        return t
    letters = re.sub(r"[^a-z]", "", t.lower())      # "O.K.." / "o k" / "Oh kay" -> ok
    if letters in _OK_FORMS:
        return "ok"
    tokens = re.findall(r"[a-z]+", t.lower())
    if tokens and re.fullmatch(r"[A-Za-z\s.,!?-]+", t):
        num = _words_to_number(tokens)
        if num:
            return num
    return t