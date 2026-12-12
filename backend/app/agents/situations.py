# situations.py
"""Language + situation handling for Aria (backend/app/agents/situations.py).

Cheap regex only, no LLM calls. Provides:
  - language tracking:   next_language(), pick_language(), looks_english(), language_note()
  - situation detection: detect_situation(), SITUATION_NOTES
  - scripted lines:      say()            (English + Hinglish)
  - localisation:        localize()       (known English scripted sentences -> Hinglish)
  - speech helpers:      fuzzy_yes(), speech_text()   (mis-heard "haan", TTS pronunciation)
"""
import difflib
import re

_L = r"(?<![\w\u0900-\u097F])"
_R = r"(?![\w\u0900-\u097F])"


def _rx(parts):
    return re.compile(_L + "(?:" + "|".join(parts) + ")" + _R, re.IGNORECASE)


# =====================================================================================
# Language: "en" or "hi" (Hinglish = Hindi in Roman letters)
# =====================================================================================
_HI_STRONG = {
    "nahi", "nhi", "nahin", "haan", "kya", "hai", "hain", "mein", "aap", "aapka", "aapki", "aapke",
    "aapko", "mujhe", "chahiye", "samajh", "theek", "thik", "achha", "acha", "kitna", "kitne", "baat",
    "krte", "karte", "batao", "bataiye", "bolo", "boliye", "karo", "kijiye", "dijiye", "abhi", "baad",
    "zarurat", "jarurat", "paisa", "bhejo", "bhej", "dikhao", "dikhaiye", "chalega", "chalo",
}
_HI_WEAK = {
    "ka", "ki", "ke", "ko", "se", "toh", "lekin", "aur", "bhi", "sirf", "kal", "aaj", "bhai", "yaar",
    "ji", "hum", "humara", "mera", "meri", "mere", "tum", "kab", "kahan", "kaise", "kyun", "kuch",
    "koi", "raha", "rahi", "rahe", "tha", "thi", "hoga", "hogi", "wala", "wali", "kar", "log", "sabhi",
    "sab",
}
_DEVANAGARI = re.compile(r"[\u0900-\u097F]")
_ASK_HI = re.compile(
    r"hindi\s*(me|mein|mai|main)\b|in hindi|speak hindi|hindi (bolo|boliye|please|plz)"
    r"|hindi\s+baat|baat\s+hindi", re.I)
_ASK_EN = re.compile(
    r"in english|speak english|english\s*(me|mein|please|plz)|english (bolo|boliye)"
    r"|english\s+baat", re.I)


def _strip_emails(t: str) -> str:
    """Typed or spoken email addresses are jargon, not a language choice:
    'rahul dot boss at gmail dot com' must never read as 'switched to English'."""
    t = re.sub(r"\S*@\S*", " ", t)                                    # typed email
    t = re.sub(r"\b(?:[\w-]+\s+){1,5}dot\s+[\w-]+(?:\s+at\s+[\w-]+(?:\s+dot\s+[\w-]+){0,2})?\b", " ", t)  # spoken email
    return t


def next_language(text: str, current: str, sticky: bool = False) -> str:
    """Language for this turn. Short answers never flip the language.

    A 5+ word sentence with zero Hindi words IS a genuine switch (even when the
    customer locked Hindi) - but "yes", "ok", "7", "haan" never flip anything,
    and neither does the implicit English inside a mixed sentence, nor an
    email address (typed or spoken), which is jargon and not a language choice.
    """
    t = _strip_emails((text or "").lower())
    if _ASK_HI.search(t):
        return "hi"
    if _ASK_EN.search(t):
        return "en"
    if _DEVANAGARI.search(t):
        return "hi"
    words = re.findall(r"[a-z']+", t)
    strong = sum(w in _HI_STRONG for w in words)
    weak = sum(w in _HI_WEAK for w in words)
    if strong >= 2 or (strong >= 1 and strong + weak >= 2):
        return "hi"
    if current == "hi" and len(words) >= 5 and strong + weak == 0:
        return "en"                      # clearly back to English
    return current


def language_note(lang: str) -> str:
    if lang == "hi":
        return ("\nLANGUAGE: the customer speaks Hindi/Hinglish. Reply in natural spoken Hinglish "
                "(Hindi in Roman letters; keep CloudDesk, demo, pipeline, Excel, email in English). "
                "Always say 'aap', never 'tum'. You are female: 'bata sakti hoon', 'bhej dungi'. "
                "Short phone-call sentences. Example: 'Samajh gayi, Excel mein version conflict kaafi "
                "hota hai. Aapki team mein kitne log hain?'")
    return "\nLANGUAGE: reply in simple, natural English."


# ---------------- language choice at the start of the call ----------------
_PICK_HI = re.compile(r"hindi|hinglish|हिंदी|हिन्दी|dono|दोनों|koi bhi|kuch bhi|mix", re.I)
_PICK_EN = re.compile(r"english|इंग्लिश|अंग्रेज", re.I)
_NEG_HI = re.compile(r"hindi\s*(?:nahi|nhi|no|not)\b|(?:no|not)\s+hindi|english\s+only|sirf english|only english", re.I)
_NEG_EN = re.compile(r"english\s*(?:nahi|nhi|no|not)\b|(?:no|not)\s+english|hindi\s+only|sirf hindi|only hindi", re.I)


def _fuzzy_has(text: str, target: str, cutoff: float) -> bool:
    """True if any word of `text` looks like `target` ("Shinde" ~ "hindi")."""
    for w in re.findall(r"[a-z]+", (text or "").lower()):
        if len(w) >= 4 and difflib.SequenceMatcher(None, w, target).ratio() >= cutoff:
            return True
    return False


def pick_language(text: str):
    """'hi', 'en', or None if the answer doesn't say. 'Hindi and English' counts as Hinglish.

    Speech recognition often mangles the word "Hindi" ("Shinde", "Indi", "Hendi"), so after the
    exact checks we also accept a close-sounding word."""
    t = text or ""
    if _NEG_HI.search(t):
        return "en"
    if _NEG_EN.search(t):
        return "hi"
    hi, en = bool(_PICK_HI.search(t)), bool(_PICK_EN.search(t))
    if hi:
        return "hi"
    if en:
        return "en"
    if _DEVANAGARI.search(t):
        return "hi"
    if _fuzzy_has(t, "hindi", 0.7):
        return "hi"
    if _fuzzy_has(t, "english", 0.75):
        return "en"
    return None


# ---------------- a "haan" that arrives spelled out ----------------
def squash_letters(text: str) -> str:
    """'H A A N' -> 'HAAN', 'N A H I' -> 'NAHI'.

    Some speech recognizers spell a short word out letter by letter. Only runs of 2+ single
    letters are joined, so 'I am busy' and 'a lead' are left alone."""
    return re.sub(r"(?<![A-Za-z'])(?:[A-Za-z]\s+)+[A-Za-z](?![A-Za-z'])",
                  lambda m: re.sub(r"\s+", "", m.group(0)), text or "")


# ---------------- a mis-heard "haan" ----------------
_YES_WORDS = {"haan", "han", "hann", "hahn", "haa", "ha", "haanji", "hanji", "hun", "hon", "haam",
              "yes", "yeah", "yep", "yup", "ji", "jee", "hmm"}
_NOT_YES = {"nahi", "nhi", "nahin", "no", "nope", "nah", "na", "nai", "galat", "wrong"}


def fuzzy_yes(text: str) -> bool:
    """Short answer that sounds like 'haan' ("Han.", "Hann", "Hahn", "Hang").

    Use ONLY where a yes/no is expected (the confirm questions). Never use it on free speech."""
    words = re.findall(r"[a-z\u0900-\u097F]+", squash_letters(text).lower())
    if not words or len(words) > 3 or any(w in _NOT_YES for w in words):
        return False
    for w in words:
        if w in _YES_WORDS:
            return True
        if re.fullmatch(r"[a-z]{2,6}", w) and difflib.SequenceMatcher(None, w, "haan").ratio() >= 0.75:
            return True
    return False


# Words that show a reply is really Hinglish. NOTE: no plain English words in here ("is", "me", ...).
_HI_REPLY_WORDS = _HI_STRONG | _HI_WEAK | {
    "liye", "karna", "karenge", "karegi", "sakte", "sakti", "dungi", "denge", "jayega", "jayenge",
    "chahenge", "chahte", "chahta", "jaanna", "bahut", "aasan", "naam", "shukriya", "zaroor", "bilkul",
    "gayi", "hoon", "apne", "iss", "wo", "woh", "yeh", "ye", "aapse", "samjha", "samjhe", "dekhna",
    "dekhenge", "kaam", "kaafi", "wahi", "isliye", "agar", "matlab", "jaise", "poochhiye", "bataiye",
    "main", "hun", "apka", "apki", "apke", "karta", "karti", "hote", "hoti",
    "jaata", "jaati", "bolta", "bolti", "rehta", "rehti", "rehte"}


def looks_english(reply: str) -> bool:
    """True if a reply of 4+ words contains no Hindi/Hinglish word at all."""
    words = re.findall(r"[a-z']+", (reply or "").lower())
    return len(words) >= 4 and not any(w in _HI_REPLY_WORDS for w in words)


def hindi_score(text: str) -> int:
    """How many Hindi/Hinglish words a reply contains (for picking the better draft)."""
    words = re.findall(r"[a-z']+", (text or "").lower())
    return sum(w in _HI_REPLY_WORDS for w in words)


HI_FORCE = ("\nYOUR LAST DRAFT WAS IN ENGLISH. Rewrite it now in natural spoken Hinglish "
            "(Hindi words in Roman letters, product names in English). Not one full English sentence.")


# =====================================================================================
# Situations (first match wins)
# =====================================================================================
SITUATIONS = [
    ("dnc", _rx([r"do not call", r"don'?t call (me )?(again|anymore)", r"stop calling",
                 r"remove my number", r"take me off", r"dobara call mat", r"call mat karo",
                 r"number hata"])),
    ("bot", _rx([r"are you (a |an )?(real|human|robot|bot|ai|machine|computer|person)",
                 r"is this (a )?(robot|bot|recording|ai)", r"(robot|machine|insaan|real|ai) ho\b",
                 r"robot hai", r"\brobot\b"])),
    ("human", _rx([r"(talk|speak) to (a |an |some )?(human|person|manager|someone|executive|agent)",
                   r"human se", r"manager se", r"kisi insaan"])),
    ("trust", _rx([r"scam", r"fraud", r"fake", r"how did you get my (number|details|name)",
                   r"number kahan se", r"kahan se (mila|number)", r"who gave you"])),
    ("angry", _rx([r"waste of (my )?time", r"fed up", r"annoy(ed|ing)", r"irritat(ed|ing)", r"angry",
                   r"how many times", r"why (are|do) you (keep )?call", r"keep calling",
                   r"stop (this|it)", r"shut up", r"idiot", r"stupid", r"nonsense", r"useless",
                   r"harass", r"complain", r"spam", r"bakwas", r"pareshan", r"gussa", r"kitni baar",
                   r"time waste", r"faltu", r"bewakoof", r"disturb"])),
    ("busy", _rx([r"(i'?m|i am|main) (very |a bit |bit )?busy", r"busy hoon", r"in (a )?meeting",
                  r"i'?m driving", r"not a good time", r"bad time", r"call (me )?(back )?(later|tomorrow)",
                  r"abhi (time|waqt) nahi", r"baad (mein|me)", r"kal call", r"meeting (mein|me)",
                  r"free nahi"])),
    ("decline", _rx([r"not interested", r"no thanks", r"no thank you", r"don'?t need", r"no need",
                     r"(nahi|nhi) chahiye", r"(zarurat|jarurat) nahi", r"interest(ed)? nahi"])),
    ("has_tool", _rx([r"already (have|use|using|got)",
                      r"we (have|use) (zoho|hubspot|salesforce|a crm|our own)",
                      r"happy with (our|my|the)", r"pehle se", r"already hai"])),
    ("confused", _rx([r"who (is this|are you|am i speaking)", r"what is this (about|call)",
                      r"(what|which) company", r"why (did you|are you) call", r"kaun (bol|ho)",
                      r"kaun si company", r"kis liye call", r"samajh nahi aaya",
                      r"didn'?t (get|understand)", r"i don'?t understand", r"kya bol (rahe|rhe)"])),
]


def detect_situation(text: str):
    for name, rx in SITUATIONS:
        if rx.search(text or ""):
            return name
    return None


SITUATION_NOTES = {
    "angry": ("SITUATION: the customer is ANGRY or irritated. Do not pitch and do not defend yourself. "
              "In ONE short, calm sentence apologise and name what upset them (the repeated calls, the "
              "timing, the offer). Then give them control: end the call now, or a short call-back at a "
              "time they choose. No exclamation marks, no 'but', no selling. If they are still angry "
              "after your apology, apologise once more and close politely."),
    "decline": ("SITUATION: the customer says they are not interested. Respect it and do NOT pitch again. "
                "Ask ONE light, non-pushy question to understand why (already have a tool, bad timing, "
                "no need), or offer to email a short summary they can ignore. One short sentence."),
    "has_tool": ("SITUATION: the customer already has a tool. Never criticise it. Ask what they like about "
                 "it and what ONE thing still annoys them. Only then connect ONE matching CloudDesk feature. "
                 "If they are fully happy, thank them and offer to email details for later."),
    "trust": ("SITUATION: the customer doubts the call (scam, how you got their number). Stay calm and "
              "transparent: you are Aria, an AI assistant calling for Voxora AI about a business CRM. Do NOT "
              "invent how their number was obtained; say our team can check that. Offer to end the call "
              "or have a person contact them."),
    "confused": ("SITUATION: the customer is confused about who is calling or why. Explain in ONE very "
                 "simple sentence who you are, what Voxora AI does and why you called, then ask if they "
                 "have a minute. No sales details yet."),
    "bored": ("SITUATION: the customer gives one-word, low-energy replies. Do not lecture. Either ask ONE "
              "easy either/or question tied to their work, or give ONE short benefit, or offer to send "
              "details by email so they can read later. Keep it under 20 words."),
}


# =====================================================================================
# Scripted lines (code decides, the model is not involved)
# =====================================================================================
_SCRIPTS = {
    "dnc": {
        "en": "I'm sorry for the disturbance, {name}. I've noted that you don't want more calls, and our team will remove your number. Have a good day. Goodbye!",
        "hi": "Disturb karne ke liye maaf kijiye, {name}. Maine note kar liya hai ki aap aur calls nahi chahte, hamari team aapka number hata degi. Aapka din achha rahe. Goodbye!"},
    "bot": {
        "en": "Yes, I'm Aria, an AI assistant from Voxora AI. I can answer your questions about CloudDesk, or I can have a team member call you instead. What would you prefer?",
        "hi": "Ji, main Aria hoon, Voxora AI ki AI assistant. Main CloudDesk ke baare mein aapke sawaal ka jawab de sakti hoon, ya hamari team ka koi member aapko call kar sakta hai. Aap kya pasand karenge?"},
    "human": {
        "en": "Of course, {name}. I'll note that you'd like a call from a team member. What time suits you best?",
        "hi": "Bilkul, {name}. Main note kar leti hoon ki aap hamari team ke member se baat karna chahte hain. Aapke liye kaun sa time theek rahega?"},
    "busy": {
        "en": "No problem at all, {name}. When would be a better time for a quick call back?",
        "hi": "Koi baat nahi, {name}. Quick call back ke liye kaun sa time theek rahega?"},
    "callback_done": {
        "en": "Thank you, {name}. I've noted: {when}. Our team will call you then. Goodbye!",
        "hi": "Shukriya, {name}. Maine note kar liya: {when}. Hamari team tab aapko call karegi. Goodbye!"},
    "time_noted": {
        "en": "Noted, {name}! I've marked {when} as your preferred time, and our team will confirm the demo by email. Anything else you'd like to know?",
        "hi": "Note kar liya, {name}! Maine {when} aapka preferred time mark kar diya hai, hamari team email par demo confirm karegi. Aur kuch jaanna chahenge?"},
    "callback_hour": {
        "en": "Sure, {name}. At what time tomorrow, roughly?",
        "hi": "Theek hai, {name}. Kitne baje ke aaspaas call karein?"},
    "bye_again": {
        "en": "Thank you, {name}. Goodbye!",
        "hi": "Shukriya, {name}. Goodbye!"},
    "confirm_again2": {
        "en": "No worries. If everything is right just say yes, or tell me what to change.",
        "hi": "Koi baat nahi. Agar sab sahi hai toh bas yes bol dijiye, ya bataiye kya badalna hai."},
    "fallback_team": {
        "en": "Got it. How many people are on your sales team?",
        "hi": "Samajh gayi. Aapki sales team mein kitne log hain?"},
    "fallback_demo": {
        "en": "That's a common problem. Would you like to see a free demo this week?",
        "hi": "Yeh kaafi common problem hai. Kya aap is hafte ek free demo dekhna chahenge?"},
    "decline_close": {
        "en": "Understood, {name}, thank you for your time. If you ever want to look at it again, we're here. Goodbye!",
        "hi": "Samajh gayi, {name}, aapke samay ke liye shukriya. Kabhi zarurat ho toh hum yahin hain. Goodbye!"},
    "confirm_again": {
        "en": "Sorry, just to be sure: are those details correct? Please say yes or no.",
        "hi": "Maaf kijiye, bas confirm karna tha: kya yeh details sahi hain? Haan ya nahi bata dijiye."},
    "fallback": {
        "en": "Got it. What do you use today to track your leads, and how big is your team?",
        "hi": "Samajh gayi. Jab koi naya lead aata hai aur rep busy ho, toh follow-up kaise yaad rakhte hain?"},
    "lang_set": {
        "en": "Sure, {name}, we'll continue in English. How are you managing your customer leads today?",
        "hi": "Zaroor, {name}! Main aapse Hindi mein hi baat karungi. Aap apne customer leads abhi kaise manage karte hain?"},
    "lang_again": {
        "en": "Sorry, I missed that. Would you like to talk in Hindi or in English?",
        "hi": "Maaf kijiye, aap Hindi mein baat karna chahenge ya English mein? Hindi or English, whichever you prefer."},
}


def say(key: str, lang: str, **kw) -> str:
    return _SCRIPTS[key]["hi" if lang == "hi" else "en"].format(**kw)


# =====================================================================================
# Localisation: known English scripted sentences -> Hinglish (model-written replies untouched)
# =====================================================================================
def _p(pattern):
    return re.compile(pattern.replace("'", "['’]"), re.IGNORECASE)


_HI_PATTERNS = [(_p(a), b) for a, b in [
    (r"Thanks for your time, (.+?)! I'll email the details to (\S+) after this call\. Goodbye!",
     r"Aapke samay ke liye shukriya, \1! Main call ke baad details \2 par email kar dungi. Goodbye!"),
    (r"Thanks for your time, (.+?)! Have a great day\. Goodbye!",
     r"Aapke samay ke liye shukriya, \1! Aapka din achha rahe. Goodbye!"),
    (r"Is there anything else you'd like to know about CloudDesk\?",
     "CloudDesk ke baare mein aur kuch jaanna chahenge?"),
    (r"Is there anything else you'd like to know\?", "Kya aur kuch jaanna chahenge?"),
    (r"Anything else you'd like to know\?", "Aur kuch jaanna chahenge?"),
    (r"Before we wrap up, let me confirm: ", "Call khatam karne se pehle ek baar confirm kar lein: "),
    (r"your name is ([^,]+)", r"aapka naam \1 hai"),
    (r"your email is ([^,\s]+)", r"aapka email \1 hai"),
    (r"you track leads in (.+?) with a team of (\d+)",
     r"aap \1 mein leads track karte hain aur team mein \2 log hain"),
    (r"and you'd like a free demo this week", "aur aap is hafte free demo chahte hain"),
    (r"and you'd like the product details by email", "aur aap product details email par chahte hain"),
    (r"Is that all correct\?", "Kya yeh sab sahi hai?"),
    (r"Should I send the details to ([^\s,]+), or to a different address\?",
     r"Kya main details \1 par bhej doon, ya kisi aur address par?"),
    (r"Yes, I have (\S+?)\.(?=\s|$)", r"Ji, mere paas \1 hai."),
    (r"Is that the right address for the details\?", "Kya details ke liye yahi sahi address hai?"),
    (r"I'll send the details to (\S+?) after the call\.", r"Main call ke baad details \1 par bhej dungi."),
    (r"What's the best email address to send the details to\?",
     "Details bhejne ke liye sabse achha email address kaun sa hai?"),
    (r"No problem\. What should I correct\? You can say the right email or tell me what to change\.",
     "Koi baat nahi. Kya sahi karna hai? Aap sahi email bata dijiye ya jo badalna hai woh bataiye."),
    (r"Sorry, I didn't catch the email\. Could you say it once more, slowly\?",
     "Maaf kijiye, email samajh nahi aaya. Kya aap ek baar aaram se dobara bol sakte hain?"),
    (r"Got it, I've noted that for our team\. ", "Theek hai, maine hamari team ke liye note kar liya hai. "),
    (r"Thanks, I've updated the name\. ", "Shukriya, maine naam update kar diya hai. "),
    (r"Of course, go ahead\. What would you like to know\?", "Ji zaroor, poochhiye. Aap kya jaanna chahte hain?"),
    (r"Noted! I've marked that as your preferred time, and our team will confirm the demo by email\.",
     "Note kar liya! Maine ise aapka preferred time mark kar diya hai, hamari team email par demo confirm karegi."),
    (r"Thanks, I've updated it\.", "Shukriya, maine update kar diya hai."),
    (r"Thanks!", "Shukriya!"),
    (r"Perfect, ", "Bilkul, "),
    (r"Sure! ", "Zaroor! "),
    (r"No problem\. ", "Koi baat nahi. "),
]]


def localize(text: str, lang: str) -> str:
    """Known English scripted sentences become Hinglish. Model-written replies are untouched."""
    if lang != "hi":
        return text
    for rx, repl in _HI_PATTERNS:
        text = rx.sub(repl, text)
    return text


# =====================================================================================
# Speech text: what the TTS voice should SAY (the transcript keeps the readable text)
# =====================================================================================
# Roman Hinglish is read with English letter sounds ("maaf" -> "muf"). Devanagari is read correctly.
# Add a word here whenever you hear the voice mispronounce one.
_SPEECH_WORDS_HI = [
    (re.compile(r"\bmaaf\s+kijiye\b", re.I), "माफ़ कीजिए"),
    (re.compile(r"\bmaafi\b", re.I), "माफ़ी"),
    (re.compile(r"\bmaaf\b", re.I), "माफ़"),
    (re.compile(r"\bshukriya\b", re.I), "शुक्रिया"),
    (re.compile(r"\bmain\b", re.I), "मैं"),            # "main" = I (not the English word)
    (re.compile(r"\bis hafte\b", re.I), "इस हफ़्ते"),
]
_EMAIL_IN_TEXT = re.compile(r"([A-Za-z0-9._%+-]+)@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")


def _spoken_email(m) -> str:
    local = m.group(1).replace(".", " dot ").replace("_", " underscore ").replace("-", " dash ")
    domain = m.group(2).replace(".", " dot ")
    return f"{local} at {domain}"


def speech_text(text: str, lang: str) -> str:
    """Text for the TTS engine: emails are spelled the way people say them, and Hinglish
    words the voice gets wrong are written in Devanagari."""
    t = _EMAIL_IN_TEXT.sub(_spoken_email, text or "")
    if lang == "hi":
        for rx, repl in _SPEECH_WORDS_HI:
            t = rx.sub(repl, t)
    return t