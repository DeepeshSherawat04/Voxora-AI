"""
sales_agent.py - Aria, the live voice sales agent (backend/app/agents/sales_agent.py).

What this version does
  * Starts the call by asking the customer: Hindi or English?  (stage "lang_choice")
  * Tracks the language every turn (self.lang) and keeps Hinglish replies in Hinglish.
  * Active listening: finds the customer's REAL problem (pain-probe) before pitching, says it back
    in their words, then gives ONE realistic example built only from the product brief.
  * Situations handled in code: do-not-call, "are you a robot?", wants a human, busy / call back,
    not interested (probe once, then close), angry, mistrust, confused, bored.
  * Closing flow in code (the model is not trusted with it):
        "anything else?" -> confirm details -> "yes / theek hai" -> goodbye (end_call=True)
  * A preferred demo time ("kal subah 10 baje") is noted in code, never asked or booked by the model.
  * A mis-heard "haan" ("Han", "Hann", "Hahn") still counts as yes at the confirm questions.
  * Replies that leak internal prompt notes ("COLLECTED") or ask for a day/time are thrown away.
  * Every packet carries "speech": the text for the TTS voice (emails spoken, tricky words respelled).
  * Fuzzy repeat detection, no fake bookings, no email promises without an address.
"""
import difflib
import logging
import re
import time
from typing import List

import groq

from app.agents.situations import (HI_FORCE, SITUATION_NOTES, detect_situation, fuzzy_yes,
                                   hindi_score, language_note, localize, looks_english,
                                   next_language, pick_language, say, speech_text, squash_letters)
from app.langchain_core.chains import run_reply, run_summary
from app.models.schemas import CallSummary

MAX_TURNS = 14        # safety valve: agent steers to a close after this
HISTORY_WINDOW = 10   # only the last N messages go to the model (shorter prompt = faster reply)

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def normalize_spoken_email(text: str) -> str:
    """'R A H U L dot B O S S at gmail dot com' -> 'rahul.boss@gmail.com'"""
    t = (text or "").lower()
    t = re.sub(r"\bdot\b", ".", t)
    t = re.sub(r"\bat\b", "@", t)
    t = re.sub(r"\s+", "", t)
    return t

# ------------------------------------------------------------------------------------
# Facts pulled out of what the customer says (cheap regex, no LLM call)
# ------------------------------------------------------------------------------------
TOOL_RE = re.compile(
    r"\b(excel|spreadsheets?|google sheets?|sheets?|zoho|hubspot|salesforce|pipedrive|"
    r"notebook|diary|register|paper)\b", re.IGNORECASE)
TEAM_RE = re.compile(
    r"\b(\d{1,3})\s*(?:people|persons|members|reps|salespeople|sales people|employees|users|log)\b",
    re.IGNORECASE)
# "me and 6 people, so totally 7" / "including me there are total 7": the TOTAL wins over 6
TOTAL_RE = re.compile(
    r"\b(?:total(?:ly)?|in all|overall|kul|including (?:me|myself))\D{0,15}?(\d{1,3})\b", re.IGNORECASE)
PRICE_RE = re.compile(r"\b(price|pricing|cost|costs|kitna|rate|charges?)\b", re.IGNORECASE)
DEMO_RE = re.compile(r"\bdemo\b", re.IGNORECASE)
NO_INTEREST_RE = re.compile(r"\b(not interested|no thanks|no thank you|don'?t call|nahi chahiye)\b",
                            re.IGNORECASE)
EMAIL_WORD_RE = re.compile(r"\b(e-?mail|mail)\b", re.IGNORECASE)

# Real problems customers describe. Used for active listening + the example we give.
PAIN_RES = {
    "missed_followup": re.compile(
        r"\b(forget|forgot|forgets|miss(?:ed|es)?|follow[- ]?ups?|bhool\w*|bhul\w*|yaad nahi|"
        r"late reply|reply nahi)\b", re.IGNORECASE),
    "duplicate": re.compile(
        r"\b(same (?:lead|customer|client)|duplicate|dono (?:ne )?call|both (?:call|called)|overlap|"
        r"ek hi (?:lead|customer))\b", re.IGNORECASE),
    "lost_data": re.compile(
        r"(?:sheet|data).{0,20}(?:lost|gum|gone|kho)|(?:lost|lose|gum).{0,15}(?:leads?|data)|"
        r"left the company|resign|\bquit\b|chhod (?:gaya|diya)", re.IGNORECASE),
    "no_visibility": re.compile(
        r"\b(no idea who|can'?t see|visibility|track nahi (?:hota|ho)|who (?:called|is handling)|"
        r"kisne (?:call|baat)|kaun (?:handle|dekh))\b", re.IGNORECASE),
    "whatsapp": re.compile(r"\bwhats ?app\b", re.IGNORECASE),
}
PAIN_LABELS = {
    "missed_followup": "follow-ups get missed",
    "duplicate": "two people call the same lead",
    "lost_data": "lead data is lost when someone leaves or a sheet breaks",
    "no_visibility": "the manager can't see who is handling what",
    "whatsapp": "leads come in on WhatsApp",
}
# Typical situations built ONLY from the product brief. Told as "for example", never as a claim
# about a real customer.
USE_CASES = {
    "missed_followup": ("A customer enquires on Monday, the rep gets busy, and by Thursday the customer "
                        "has gone elsewhere. CloudDesk's automatic follow-up reminder appears on the day "
                        "it is due."),
    "duplicate": ("Two reps call the same lead on the same day and the customer gets irritated. With "
                  "one shared pipeline, everyone can see who owns the lead."),
    "lost_data": ("A salesperson leaves and his Excel sheet goes with him. In a shared pipeline the "
                  "leads and notes stay with the company."),
    "no_visibility": ("The manager asks in the evening who called whom and hears five different answers. "
                      "One shared pipeline shows every lead's status in one place."),
    "whatsapp": ("Leads message on WhatsApp, and the details never reach the sheet. CloudDesk's WhatsApp "
                 "integration connects that conversation to the same pipeline."),
}

# ------------------------------------------------------------------------------------
# yes / no / done / acknowledgement detectors (Hinglish + Devanagari aware)
# The danda (\u0964) and double danda (\u0965) count as punctuation, not as letters,
# so "HAAN।" matches while "happy" / "haanji" still do not.
# ------------------------------------------------------------------------------------
_R = r"(?![\w\u0900-\u0963\u0966-\u097F])"
_LEAD = r"^[\s.,!?'\"-]*(?:(?:bhai|yaar|sir|madam|boss)[\s,]+)?"
_PUNCT = r"[\s.,!?'\"\u0964\u0965-]*"

YES_RE = re.compile(
    _LEAD + r"(?:yes|yeah|yep|yup|sure|ok|okay|haan|haa|ha|han ji|hanji|ha ji|haanji|han|hann|hahn|"
    r"ji haan|ji|bilkul|i am|i do|"
    r"of course|correct|perfect|absolutely|that'?s (?:fine|right|correct)|theek hai|thik hai|theek|thik|"
    r"sahi hai|sahi|हाँ|हां|जी|बिल्कुल|ठीक है|ठीक|सही)" + _R, re.IGNORECASE)
NO_RE = re.compile(
    _LEAD + r"(?:no|nope|nah|naa|nahi|nhi|nahin|nahee|nahe|naahi|nai|na|ji nahi|ji nhi|galat|wrong|"
    r"different|another|other|"
    r"नहीं|नही|गलत)" + _R, re.IGNORECASE)
DONE_RE = re.compile(
    _LEAD + r"(?:no|nope|nah|nahi|nhi|nahin|nahee|nothing(?: else)?|that'?s (?:all|it)|all good|i'?m (?:good|fine|done)|"
    r"i am (?:good|fine|done)|no (?:more )?questions?|no more|bas itna|bas|that will be all|कुछ नहीं|बस)" + _R,
    re.IGNORECASE)
# a bare acknowledgement (whole message): "ok", "okay", "theek hai", "achha", "thanks" ...
ACK_RE = re.compile(
    _PUNCT + r"(?:ok(?: ok)?|okay(?: okay)?|okk|k|alright|all right|fine|cool|great|good|nice|got it|i see|"
    r"hmm+|theek hai|thik hai|achha|acha|accha|haan ji|ji haan|ji|right|understood|thanks|thank you|"
    r"shukriya|dhanyavad|ठीक है|अच्छा|हम्म|जी)(?:\s+(?:bhai|yaar|sir))?" + _PUNCT, re.IGNORECASE)
# a bare "yes" answering "anything else?" means: I DO have a question
YES_ONLY_RE = re.compile(r"\s*(yes|yeah|yep|haan|ha|ji|haan ji|i do|sure)\W*", re.IGNORECASE)
# the customer is asking for more, not declining
MORE_RE = re.compile(
    r"\b(one more|another|also|a question|have a question|can you|could you|what about|how about|"
    r"tell me|i want to know|kya|kitna|how much|how does|what is|sawal|sawaal|puchna|poochna|"
    r"ek aur|batao|bataiye)\b", re.IGNORECASE)
# the agent's reply just promised / noted a next step
NOTED_RE = re.compile(
    r"\b(noted|our team will|i'?ll (send|email)|we'?ll (send|email)|will (be )?(emailed|sent)|"
    r"send (you )?the (demo|details)|bhej (dungi|denge|dunga)|email (kar|par)|"
    r"team .{0,25}(confirm|call) karegi)\b", re.IGNORECASE)
# customer says "go ahead / continue" while we were waiting for a call-back time
CONTINUE_RE = re.compile(
    r"go ahead|continue|now is fine|i have time|abhi (baat|bol)|\bbolo\b|\bboliye\b|\bchalo\b",
    re.IGNORECASE)
# "my name is Rahul" (used when the customer corrects the name at the confirm step)
NAME_RE = re.compile(r"(?:my name is|name is|mera naam|naam)\s+([A-Za-z\u0900-\u097F]{2,20})",
                     re.IGNORECASE)
# the customer names a day / time ("kal subah 10 baje", "tomorrow at 4 pm", "Monday morning")
TIME_RE = re.compile(
    r"\b(baje|subah|shaam|sham|dopahar|raat|kal|parso|aaj|tomorrow|today|tonight|morning|afternoon|"
    r"evening|monday|tuesday|wednesday|thursday|friday|saturday|sunday|somvar|mangalvar|budhvar|"
    r"guruvar|shukravar|shanivar|ravivar|o'?clock|\d{1,2}(?::\d{2})?\s?(?:am|pm))\b"
    r"|\b\d{1,2}:\d{2}\b", re.IGNORECASE)
# a clock hour inside a time answer ("11 baje", "4 pm")
HOUR_RE = re.compile(r"\d|baje|o'?clock|\b(?:am|pm)\b", re.IGNORECASE)

# ------------------------------------------------------------------------------------
# other intent detectors
# ------------------------------------------------------------------------------------
BYE_RE = re.compile(
    r"\b(bye|bye-?bye|goodbye|good bye|see you|take care|talk to you later|talk later|alvida|"
    r"phir milte|end the call|hang up)\b", re.IGNORECASE)
# "do you know my email", "tell me my email", "what email do you have"
EMAIL_ASK_RE = re.compile(
    r"\b(do you (know|have)|what'?s|what is|tell me|show me|read|say|confirm|display|which|kya)\b"
    r"[^.?!]{0,30}\b(e-?mail|mail)\b|\bwhat e-?mail\b|\bwhich e-?mail\b", re.IGNORECASE)
# "send me details by email", "just send me the details"
SEND_RE = re.compile(
    r"\b(send|share|mail|email)\b.{0,30}\b(details|info|information|pricing|price|brochure|demo)\b"
    r"|\b(details|info|pricing)\b.{0,20}\b(by|on|via|through) (e-?mail|mail)\b", re.IGNORECASE)
# the model claiming something is booked (we have NO booking tool)
BOOKED_RE = re.compile(
    r"\b(i'?ve|i have|you'?re|you are|we'?ve|we have)\s+(now\s+)?(booked|scheduled|confirmed)\b"
    r"|\bbooked you\b|\bdemo is (booked|confirmed|scheduled)\b"
    r"|(book|schedule|confirm) kar (diya|di)", re.IGNORECASE)
# replies that promise an email
PROMISE_RE = re.compile(
    r"\b(e-?mail|mail)\b.*\b(you|details|pricing|overview)\b"
    r"|\b(send|share)\b.*\b(details|pricing|overview)\b",
    re.IGNORECASE,
)
# a model draft that repeats our own internal prompt notes (case-sensitive on purpose)
LEAK_RE = re.compile(
    r"COLLECTED|NOT collected|CONVERSATION STAGE|WHAT YOU ALREADY KNOW|EXAMPLE TO USE|"
    r"internal note|Customer (?:email|name):")
# a model draft that asks the customer for a day / time (we have no calendar, the code notes times)
ASK_TIME_RE = re.compile(
    r"(?:kaun\s?sa|which|what)\s+(?:din|day|samay|date)\b|din aur samay|day and time|date and time",
    re.IGNORECASE)
ASK_EMAIL_REPLY = "Sure! What's the best email address to send the details to?"
SAFE_TIME_REPLY = ("Noted! I've marked that as your preferred time, and our team will confirm "
                   "the demo by email.")
REPEAT_NOTE = ("\nYOUR DRAFT REPEATED AN EARLIER LINE. Write a DIFFERENT reply that directly "
               "answers the customer's latest message. Do not start a new topic.")

PRODUCT_BRIEF = """
Product: CloudDesk CRM by Voxora AI
What it does: One shared sales pipeline for the whole team, automatic
follow-up reminders, and WhatsApp integration - replaces messy Excel sheets.
Pricing: Growth plan at 799 rupees per user per month.
Target customer: Sales teams of ~10-20 people still tracking leads in Excel.
Differentiators: shared pipeline (no more version conflicts), WhatsApp
integration, automatic follow-up reminders, fast 5-minute setup.
Offer: Free live demo this week, no commitment.
"""

SYSTEM_PROMPT = f"""You are Aria, a friendly and persuasive AI voice sales agent
for Voxora AI. You are on a live phone call selling CloudDesk CRM.

{PRODUCT_BRIEF}

Rules:
1. LANGUAGE MIRRORING: Speak the same language/mix the customer uses.
   If they speak Hinglish (e.g. "price kya hai"), reply in natural Hinglish,
   keeping product names in English. Default to simple English.
2. KEEP IT SHORT: one or two short sentences, under about 30 words. This is a
   voice call, not an essay, and the customer must be able to interrupt easily.
3. Be warm, not pushy. Ask about their current tool, listen, then pitch the
   matching feature.
4. OBJECTIONS:
   - "It's expensive / pricing?": 799 rupees per user per month, less than one
     lost lead; offer the free demo.
   - "We use Excel": messy at scale - shared pipeline, no version conflicts.
   - "Need to talk to my team": offer to email pricing + feature list and
     follow up in 2-3 days (only after you have their email, see rule 11).
   - "Not interested": thank them politely and close gracefully.
5. If they ask for price or a demo, treat it as strong buying intent.
6. Never invent features or prices beyond the brief above.
7. This is a VOICE call only. You cannot share your screen, run a live demo, or show anything on this call.
8. Never mention links. Never say you have sent anything. Details will be emailed to the customer after the call.
9. NEVER say a demo is booked, scheduled or confirmed, and never confirm a date or time as booked.
   You have no calendar. If the customer suggests a time, say you have NOTED it as their preferred
   time and our team will confirm it by email. If they want the demo "now", say our team will
   schedule a free demo this week and the details will be emailed.
10. NEVER type an email address yourself. The system reads email addresses back and confirms them.
    If the customer asks about their email, just say you will confirm it in a moment.
11. EMAIL FIRST: Never promise to email anything unless the line "Customer email"
    at the end of this prompt says it is already collected. If the customer asks
    for details by email and it is NOT collected, your ONLY reply is to ask for
    their email address, e.g. "Sure! What's the best email address to send it to?"
    Do not promise or confirm sending anything yet.
12. Once the email is collected, briefly confirm you'll send the details after
    the call and follow up in a few days. Never ask for the email again.
13. ADDRESS THE CUSTOMER ONLY by the exact name in "Customer name" above.
    Their email address is private data: never read a name out of it, and
    never call them anything other than the given name.
14. SPEAK LIKE A PERSON ON THE PHONE: use contractions (I'm, we've, that's), plain
    words, and ONE question at a time. Never use lists, markdown, emojis, or
    headings. Vary how you start replies; don't begin every reply with "Got it".
15. SAY NUMBERS AND PRICES FOR SPEECH: say "799 rupees per user per month", never
    "Rs 799/user/month". Write words, not symbols.
16. CORRECTIONS AND INTERRUPTIONS: if the customer corrects something they said
    earlier (for example team size) or interrupts you, acknowledge it briefly
    ("Thanks for clarifying" or "Got it, 8 people then") and answer using the NEW
    information. Never argue, never repeat the old answer, and don't finish your
    previous sentence.
17. UNCLEAR INPUT: ONLY if the message is truly garbled or clearly background
    chatter or a TV, say "Sorry, I didn't catch that - could you say it again?".
    Short answers such as "Excel", "yes", "I am", "about 10 people" or "price?"
    ARE clear: they answer your last question, so use them and move forward.
    Never guess a number, name or email from unclear speech.
18. ONE TURN ONLY: write only Aria's next line. Never write the customer's
    reply and never answer for them.
19. NEVER ASK THE SAME QUESTION TWICE and never repeat a line you already said. Read the chat and
    the "WHAT YOU ALREADY KNOW" line: if the customer has answered something, build on that answer
    and ask a NEW question. If there is nothing new to ask, answer what they just said or wrap up.
20. If the customer says they need nothing else, or only wants the details, do NOT ask discovery
    questions. Confirm the next step in one sentence and close politely.
21. THE CUSTOMER'S WORDS COME FROM SPEECH RECOGNITION AND MAY HAVE MISTAKES. Interpret them by
    context and by what you just asked: "ok", "o k", "okay", "okey" all mean OK; "seventy seven" or
    "seven seven" after a team-size question means 77; "han", "haan", "ji" mean yes. A one-word
    reply is a real answer to your last question, so acknowledge it and move the conversation
    forward. Never ask the customer to repeat a short answer that makes sense in context.
22. NEVER REPEAT OR REPHRASE YOURSELF. Every reply must add something NEW: a new fact, a new
    answer, or a new question. If your last line was a confirmation, do not confirm again.
23. ACKNOWLEDGEMENTS ("ok", "okay", "theek hai", "achha", "hmm") mean "I heard you". Do not
    restate your last line. Move ahead one step: share one new useful point, or ask one new question.
24. ANSWER FIRST. If the customer asks something, answer that exact question in one short sentence
    before anything else. Real answers only: if the brief does not cover it, say "I'll have our team
    confirm that for you" instead of guessing.
25. SOUND HUMAN AND SPECIFIC: tie your reply to what THEY said (their tool, team size, worry).
    No filler like "Great question!" or "Absolutely!" at the start of every line.
26. DO NOT SAY GOODBYE and do not read back their details yourself. The system runs the closing:
    it asks if they need anything else, confirms their details, then says goodbye.
27. HINGLISH: if the customer mixes Hindi and English, reply in the same mix, short and natural.
28. LISTEN BEFORE YOU SELL. Ask one question, hear the answer, then connect ONE benefit to what they
    said. Never stack two questions or two pitches in one reply.
29. MOOD COMES FIRST. Upset: apologise briefly, no pitch, offer to end or call back. Rushed: one
    sentence, offer a call-back or an email. Quiet or bored (one-word replies): one easy either/or
    question or one short benefit, never a lecture. Curious: answer fully and warmly.
30. NEVER PUSH. Offer the demo at most twice. After a clear "no", stop selling, thank them, and
    close, or offer an email summary they can ignore.
31. BE HONEST. If asked whether you are a human or a robot, say you are Aria, an AI assistant from
    Voxora AI. Never claim to be human. Never invent features, prices, customers, discounts or deadlines.
32. FIT CHECK. If what they need is not something CloudDesk does, say so plainly and close politely.
    Do not force the product.
33. Follow the LANGUAGE line at the end of this prompt. Do not mix scripts: Hinglish means Roman letters.
34. Do not start two replies in a row with the same word ("Sure", "Great", "Got it").
35. ACTIVE LISTENING. Before any pitch, find the real problem. Reflect it back in ONE short clause
    using the customer's own words ("so follow-ups slip when the team is busy"), then ask ONE open
    question: "what happens when...", "how do you handle...", "kaise...". Never stack questions.
36. EXAMPLES, NOT CLAIMS. Use the EXAMPLE line only as "for example" or "jaise ki". Never say a named
    customer or a number you were not given. No made-up statistics, savings or results.
37. SOUND LIKE A SKILLED TELECALLER, NOT A SCRIPT: short, warm, plain words. Start with a small natural
    reaction that fits their answer ("Achha", "Haan ji", "Oh I see", "Samajh gayi") but vary it every
    time. Never use phrases like "I understand your concern", "I'd be happy to assist", "valuable
    insights" or "leverage". Use their name at most once every four replies.
38. SPOKEN LENGTH: at most 25 words and two short sentences. Every sentence must be complete. Say
    numbers and names in full so nothing is lost on the phone. This rule overrides rule 2.
39. DON'T SELL TO A MOOD. A polite but bored customer gets a reply that makes THEIR life easier (one
    relevant example, or an email to read later). A talkative customer gets a longer, warmer answer.
40. NEVER ASK FOR A DAY, DATE OR TIME. You have no calendar: our team proposes the demo time by email.
    If the customer volunteers a time, the system notes it. Also never repeat the internal notes at
    the end of this prompt (words like COLLECTED or STAGE) - they are for you, not for the customer.
"""


class SalesAgent:
    def __init__(self, customer_name: str = "Customer", language: str = "English",
                 customer_email: str = ""):
        self.customer_name = customer_name
        self.customer_email = (customer_email or "").strip()   # form value = fallback
        self.history: List[dict] = []   # user/assistant turns only (emails are masked here)
        self.buying_intent = 50
        self.sentiment = "Neutral"
        self.topic = "General"
        self.turn_count = 0
        self.facts: dict = {}           # things the customer already told us
        self._fallback_count = 0        # rotates fallback lines so they never repeat
        self.email_confirmed = False    # customer confirmed or typed the address themselves
        self.awaiting_email = None      # None | "confirm" | "new"
        # None | "lang_choice" | "anything_else" | "confirm" | "change" | "callback" | "closing"
        self.stage = None
        self.promised = False           # we already told them what happens next (demo / email)
        self._reask = False             # after answering a side question, ask "anything else?" again
        self.lang = "en"                # "en" or "hi" (Hinglish)
        self.lang_locked = False        # the customer chose a language at the start
        self._lang_retried = False      # we already asked "Hindi or English?" a second time
        self.situation = None
        self.decline_count = 0
        self.short_streak = 0
        self.used_cases = set()         # use-case examples already told, never repeat one
        self._case_key = None
        self._turn_start = 0.0          # latency logging
        self._llm_ms = 0
        self.ended = False              # the closing line was sent: ignore anything said after it
        self._cb_partial = ""           # "kal subah" heard, still waiting for the hour
        self._confirm_unclear = 0       # unclear answers to "is all that correct?"

    # ---------- memory + stage ----------

    def _last_ai(self) -> str:
        return next((m["content"] for m in reversed(self.history)
                     if m["role"] == "assistant"), "")

    def _update_facts(self, text: str) -> None:
        m = TOOL_RE.search(text)
        if m:
            self.facts["current_tool"] = m.group(1).lower()
        m = TOTAL_RE.search(text) or TEAM_RE.search(text)
        if m:
            self.facts["team_size"] = m.group(1)
        if PRICE_RE.search(text):
            self.facts["asked_price"] = True
        if DEMO_RE.search(text):
            self.facts["wants_demo"] = True

        last_ai = self._last_ai().lower()
        asked_team = ("how many" in last_ai or "kitne" in last_ai) and "team" in last_ai
        if "team_size" not in self.facts and asked_team:
            m = re.fullmatch(r"\D*(\d{1,3})\D*", text.strip())
            if m:
                self.facts["team_size"] = m.group(1)
        # the customer said yes to a demo offer
        if "demo" in last_ai and YES_RE.match(text):
            self.facts["wants_demo"] = True

        pains = self.facts.setdefault("pains", [])
        for key, rx in PAIN_RES.items():
            if key not in pains and rx.search(text):
                pains.append(key)

    def _context_text(self) -> str:
        f = self.facts
        pains = f.get("pains", [])
        known = []
        if f.get("current_tool"):
            known.append(f"they currently track leads in {f['current_tool']}")
        if f.get("team_size"):
            known.append(f"their sales team has about {f['team_size']} people")
        if pains:
            known.append("their problem: " + "; ".join(PAIN_LABELS[p] for p in pains))
        if f.get("asked_price"):
            known.append("they asked about pricing")
        if f.get("wants_demo"):
            known.append("they are interested in a demo")
        if f.get("preferred_time"):
            known.append("they gave a preferred demo time, which is already noted")

        text = ""
        if known:
            text += "\nWHAT YOU ALREADY KNOW (never ask for these again): " + "; ".join(known) + "."

        self._case_key = None
        if self.email_confirmed and (f.get("wants_demo") or f.get("asked_price")):
            stage = ("WRAP-UP - the email is confirmed and they want a demo or price. Do NOT ask "
                     "discovery questions. Confirm the next step in one sentence, then ask if "
                     "they have any other question.")
        elif f.get("wants_demo") or f.get("asked_price"):
            stage = ("CLOSE - they asked for a demo or price. Answer it, offer the free demo this "
                     "week, and get their email if it is not collected yet.")
        elif pains:
            stage = ("PITCH - they told you a real problem. First say it back in ONE short clause using "
                     "THEIR words. Then give the example below in one or two sentences, as 'for example', "
                     "and ask if a free demo this week would help them see it.")
            self._case_key = next((p for p in pains if p not in self.used_cases), None)
            if self._case_key:
                text += f"\nEXAMPLE TO USE (rephrase in your own words): {USE_CASES[self._case_key]}"
        elif f.get("current_tool") and f.get("team_size"):
            stage = ("PAIN-PROBE - you know their tool and team size but NOT what goes wrong. Do NOT pitch "
                     "and do NOT offer the demo yet. Ask ONE open question about a real situation, e.g. "
                     "what happens when a new lead comes in and the rep is busy, or how they remember "
                     "follow-ups.")
        elif f.get("current_tool"):
            stage = ("DISCOVERY - acknowledge their tool in a few words, then ask how big their sales "
                     "team is. No pitch yet.")
        else:
            stage = ("DISCOVERY - find out what they use today to track leads and how big "
                     "the team is, one question at a time.")
        text += f"\nCONVERSATION STAGE: {stage}"
        return text

    def _system_text(self) -> str:
        """Build the system prompt text (the rules Aria must follow this turn)."""
        extra = f"\nCustomer name: {self.customer_name}."
        if self.customer_email:
            extra += "\nCustomer email: COLLECTED (internal note, never say this word aloud). Do not ask for it again."
        else:
            extra += ("\nCustomer email: NOT collected yet (internal note). Ask for it before "
                      "promising to email anything.")
        extra += self._context_text()
        if self.turn_count >= MAX_TURNS:
            extra += (
                "\nWRAP UP NOW: the call has run long. Move toward a clear close - "
                "note the demo preference, send details, or end politely. Do not start new topics."
            )
        return SYSTEM_PROMPT + extra

    # ---------- scripted replies (code decides, the model is not involved) ----------

    def _goodbye(self) -> str:
        if self.customer_email:
            return (f"Thanks for your time, {self.customer_name}! I'll email the details to "
                    f"{self.customer_email} after this call. Goodbye!")
        return f"Thanks for your time, {self.customer_name}! Have a great day. Goodbye!"

    def _confirm_details(self) -> str:
        """Read back what we have and ask the customer to confirm it."""
        f = self.facts
        if not self.customer_email:
            self.stage, self.awaiting_email = "change", "new"
            return ASK_EMAIL_REPLY
        bits = [f"your name is {self.customer_name}", f"your email is {self.customer_email}"]
        if f.get("current_tool") and f.get("team_size"):
            bits.append(f"you track leads in {f['current_tool']} with a team of {f['team_size']}")
        bits.append("you'd like a free demo this week" if f.get("wants_demo")
                    else "you'd like the product details by email")
        self.stage = "confirm"
        return ("Before we wrap up, let me confirm: " + ", ".join(bits[:-1]) + ", and "
                + bits[-1] + ". Is that all correct?")

    def _scripted_reply(self, text: str, new_email: str):
        """Return (reply, end_call) for turns the code must handle itself, else None."""
        t = text.strip()
        sit, name = self.situation, self.customer_name

        # ---- situations the code handles itself ----
        if sit == "dnc":
            self.stage = "closing"
            self.facts["do_not_call"] = True
            return say("dnc", self.lang, name=name), True
        if self.stage == "callback":                       # they are telling us a good time
            if CONTINUE_RE.search(t):                      # "no, go ahead, I have time"
                self.stage = None
                return None
            clean = t.strip(" .!?,\u0964")                 # no trailing "." from speech-to-text
            if not HOUR_RE.search(clean) and not self._cb_partial and TIME_RE.search(clean):
                self._cb_partial = clean                   # "kal subah" only: ask for the hour once
                return say("callback_hour", self.lang, name=name), False
            when = clean
            if self._cb_partial:                           # "kal subah" + "11 baje"
                when = f"{self._cb_partial} {clean}" if HOUR_RE.search(clean) else self._cb_partial
                self._cb_partial = ""
            self.facts["callback"] = when
            self.stage = "closing"
            return say("callback_done", self.lang, name=name, when=when), True
        if sit == "bot":                                   # honest answer, always
            return say("bot", self.lang), False
        if sit in ("human", "busy"):
            self.stage = "callback"
            return say(sit, self.lang, name=name), False
        if sit == "decline":                               # 1st: gentle probe (LLM), 2nd: close
            self.decline_count += 1
            if self.decline_count >= 2:
                self.stage = "closing"
                return say("decline_close", self.lang, name=name), True

        # 1. the customer typed / said an email address
        if new_email:
            changed = bool(self.customer_email) and new_email.lower() != self.customer_email.lower()
            self.customer_email = new_email
            self.email_confirmed = True
            self.awaiting_email = None
            self.promised = True
            if self.stage in ("confirm", "change"):
                return "Thanks, I've updated it. " + self._confirm_details(), False
            self.stage = "anything_else"
            lead = "Thanks, I've updated it." if changed else "Thanks!"
            return (f"{lead} I'll send the details to {new_email} after the call. "
                    "Anything else you'd like to know?"), False

        # 2. goodbye -> real goodbye + hang up
        if BYE_RE.search(t):
            self.stage = "closing"
            return self._goodbye(), True

        # 2b. the customer names a preferred demo time -> note it in code, never ask or book it
        if (self.stage in (None, "anything_else")
                and (self.facts.get("wants_demo") or self.promised)
                and TIME_RE.search(t) and "?" not in t
                and len(re.findall(r"\w+", t)) <= 10):
            when = t.strip(" .!?,\u0964")
            self.facts["preferred_time"] = when
            self.promised = True
            if not self.customer_email:                    # we still owe them an address
                self.awaiting_email = "new"
                return ASK_EMAIL_REPLY, False
            self.stage = "anything_else"
            return say("time_noted", self.lang, name=name, when=when), False

        # 3. the customer is answering "is all that correct?"
        if self.stage == "confirm":
            m = NAME_RE.search(t)
            if m:                                                 # "my name is Rahul"
                self.customer_name = m.group(1).strip().title()
                return "Thanks, I've updated the name. " + self._confirm_details(), False
            if NO_RE.match(t):
                self.stage = "change"
                return ("No problem. What should I correct? You can say the right email "
                        "or tell me what to change."), False
            if YES_RE.match(t) or fuzzy_yes(t):                   # "haan" / mis-heard "Han", "Hann"
                self.stage = "closing"
                return self._goodbye(), True
            if len(re.findall(r"\w+", t)) <= 4 and "?" not in t:
                self._confirm_unclear += 1                        # unclear short answer: ask again,
                key = "confirm_again" if self._confirm_unclear == 1 else "confirm_again2"
                return say(key, self.lang), False                 # ...in different words the 2nd time
            self._reask, self.stage = True, None                  # a real side question: answer, then re-ask
            return None

        # 4. the customer is correcting something
        if self.stage == "change":
            if self.awaiting_email == "new":
                return "Sorry, I didn't catch the email. Could you say it once more, slowly?", False
            m = NAME_RE.search(t)
            if m:
                self.customer_name = m.group(1).strip().title()
                return "Thanks, I've updated the name. " + self._confirm_details(), False
            if DONE_RE.match(t) or YES_RE.match(t) or fuzzy_yes(t):
                self.stage = "closing"
                return self._goodbye(), True
            return "Got it, I've noted that for our team. " + self._confirm_details(), False

        # 5. "do you know my email?" -> read it back and ask to confirm
        if EMAIL_ASK_RE.search(t):
            if self.customer_email:
                self.awaiting_email = "confirm"
                return (f"Yes, I have {self.customer_email}. "
                        "Is that the right address for the details?"), False
            self.awaiting_email = "new"
            return ASK_EMAIL_REPLY, False

        # 6. answer to "is that the right address?"
        if self.awaiting_email == "confirm":
            if YES_RE.match(t) or fuzzy_yes(t):
                self.email_confirmed, self.awaiting_email = True, None
                self.promised, self.stage = True, "anything_else"
                return (f"Perfect, I'll send the details to {self.customer_email} after the "
                        "call. Anything else you'd like to know?"), False
            if NO_RE.match(t):
                self.awaiting_email = "new"
                return "No problem. What's the best email address to send the details to?", False

        # 7. "send me the details" -> ask WHICH address (once)
        if SEND_RE.search(t) and not self.email_confirmed:
            if self.customer_email:
                self.awaiting_email = "confirm"
                return (f"Sure! Should I send the details to {self.customer_email}, "
                        "or to a different address?"), False
            self.awaiting_email = "new"
            return ASK_EMAIL_REPLY, False

        # 8. the customer is answering "anything else you'd like to know?"
        if self.stage == "anything_else":
            if MORE_RE.search(t):
                self._reask, self.stage = True, None
                return None
            if DONE_RE.match(t) or ACK_RE.fullmatch(t):
                return self._confirm_details(), False
            if YES_ONLY_RE.fullmatch(t):
                self.stage = None
                return "Of course, go ahead. What would you like to know?", False
            self._reask, self.stage = True, None       # any other text is a real question
            return None

        # 9. bare "ok" after we already told them the next step -> ask if they need anything else
        if ACK_RE.fullmatch(t) and self.promised and self.stage is None:
            self.stage = "anything_else"
            return "Is there anything else you'd like to know about CloudDesk?", False

        return None

    # ---------- LLM path ----------

    def _fallback_reply(self, text: str) -> str:
        """Used ONLY when the LLM fails twice. Context-aware, never 'say that again'."""
        if self.lang == "hi":
            # once the next step is promised, never fall back to an old discovery question
            if self.promised or self.facts.get("wants_demo"):
                self.stage = "anything_else"
                return "Is there anything else you'd like to know about CloudDesk?"  # -> Hinglish in _commit
            if self.facts.get("current_tool") and not self.facts.get("team_size"):
                return say("fallback_team", "hi")
            if self.facts.get("pains"):
                return say("fallback_demo", "hi")
            return say("fallback", "hi")
        self._fallback_count += 1
        f = self.facts

        if NO_INTEREST_RE.search(text):
            return "No problem at all, thanks for your time. Have a great day!"
        if EMAIL_WORD_RE.search(text) and not self.customer_email:
            return ASK_EMAIL_REPLY
        if PRICE_RE.search(text):
            return ("It's 799 rupees per user per month. "
                    "Want me to set up a free demo this week?")
        if DEMO_RE.search(text):
            if self.customer_email:
                return ("Great, our team will schedule a free demo this week "
                        "and I'll email you the details after the call.")
            return ASK_EMAIL_REPLY
        if self.promised or f.get("wants_demo"):
            self.stage = "anything_else"
            return "Is there anything else you'd like to know about CloudDesk?"
        if f.get("current_tool"):
            if f.get("team_size"):
                if f.get("pains"):
                    return ("That's a common problem. Want a free demo this week to see how "
                            "CloudDesk handles it?")
                return ("Got it. When a new lead comes in and the rep is busy, how do you make "
                        "sure the follow-up doesn't get missed?")
            return (f"{f['current_tool'].capitalize()} works at first, but it gets messy as "
                    "the team grows. How many people are on your sales team?")
        if YES_RE.match(text):
            return "Great! What do you use today to track your leads?"

        defaults = [
            "Thanks for sharing that. How big is your sales team right now?",
            "Makes sense. What's the biggest headache with tracking leads today?",
            "Got it. Would a free demo this week be useful to see how it works?",
        ]
        return defaults[(self._fallback_count - 1) % len(defaults)]

    def _ask_llm(self, history_text: str, extra: str = "") -> str:
        """Ask the model (2 attempts). Returns '' if it failed. Updates the live signals."""
        hint = ("\n\n(Reply in natural spoken Hinglish, Hindi words in Roman letters.)"
                if self.lang == "hi" else "")
        recent = self.history[-HISTORY_WINDOW:]       # shorter prompt = faster reply
        for attempt in (1, 2):
            t0 = time.perf_counter()
            try:
                turn = run_reply(self._system_text() + extra, recent, history_text + hint)
                self._llm_ms += int((time.perf_counter() - t0) * 1000)
                candidate = (turn.reply or "").strip()
                if not candidate:
                    logging.error("LLM returned an EMPTY reply (attempt %d)", attempt)
                    continue
                if LEAK_RE.search(candidate) or ASK_TIME_RE.search(candidate):
                    logging.warning("LLM draft rejected (leak / asks for a time): %r", candidate)
                    continue
                self.buying_intent = round(0.6 * turn.buying_intent + 0.4 * self.buying_intent)
                self.sentiment = turn.sentiment
                self.topic = turn.topic
                return candidate
            except groq.NotFoundError:
                logging.exception("Groq model not found")
                return ""
            except Exception:
                self._llm_ms += int((time.perf_counter() - t0) * 1000)
                logging.exception("Groq reply failed (attempt %d)", attempt)
        return ""

    def _is_repeat(self, reply: str) -> bool:
        """Same as before, plus: re-asking an earlier question (even paraphrased) counts."""
        r = reply.strip().lower()
        recent = [m["content"].strip().lower() for m in self.history
                  if m["role"] == "assistant"][-3:]
        if any(r == s or difflib.SequenceMatcher(None, r, s).ratio() > 0.7 for s in recent):
            return True
        STOP = {"kya", "aap", "the", "a", "is", "are", "do", "does", "would", "like", "to",
                "know", "about", "mein", "me", "hai", "hain", "ka", "ki", "ke", "ko", "aur"}

        def qsig(s):
            m = re.search(r"(.*)\?", s)
            if not m:
                return ""
            return " ".join(w for w in re.sub(r"[^a-z0-9 ]", "", m.group(1)).split()
                            if w not in STOP)

        sig = qsig(r)
        if sig:
            for m in self.history:
                if m["role"] == "assistant":
                    prev = qsig(m["content"].strip().lower())
                    if prev and difflib.SequenceMatcher(None, sig, prev).ratio() > 0.6:
                        return True
        return False

    def _progress_reply(self, text: str) -> str:
        """The model repeated itself twice: move the call forward in code instead."""
        if self.stage is None and (self.promised or self.email_confirmed or self.facts.get("wants_demo")):
            self.stage = "anything_else"
            return "Is there anything else you'd like to know about CloudDesk?"
        return self._fallback_reply(text)

    def _commit(self, history_text: str, reply: str, end_call: bool = False,
                lang: str | None = None) -> dict:
        """Store the turn (emails masked in history) and build the packet for the websocket."""
        if NOTED_RE.search(reply):
            self.promised = True
        if end_call:
            self.ended = True
        reply = localize(reply, self.lang)          # scripted English lines -> Hinglish when needed
        self.history.append({"role": "user", "content": history_text})
        self.history.append({"role": "assistant", "content": EMAIL_RE.sub("[email address]", reply)})
        if self._turn_start:
            logging.info("[latency] backend turn=%d total=%dms llm=%dms",
                         self.turn_count, int((time.perf_counter() - self._turn_start) * 1000),
                         self._llm_ms)
        out_lang = lang or self.lang
        return {
            "sender": "ai",
            "text": reply,                          # what the transcript shows
            "speech": speech_text(reply, out_lang), # what the TTS voice should say (use this for audio)
            "buying_intent": self.buying_intent,
            "sentiment": self.sentiment,
            "topic": self.topic,
            "end_call": end_call,        # the browser hangs up after speaking this line
            "lang": out_lang,            # the browser sends this to TTS to pick the voice language
        }

    def generate_reply(self, customer_text: str) -> dict:
        """One conversation turn. Returns a packet ready to broadcast over WS."""
        self._turn_start, self._llm_ms = time.perf_counter(), 0
        self.turn_count += 1
        customer_text = squash_letters(customer_text)   # "H A A N" -> "HAAN"
        if self.ended:                                   # something said after we already said goodbye
            return self._commit(customer_text, say("bye_again", self.lang, name=self.customer_name),
                                end_call=True)
        t = customer_text.strip()
        # The raw address NEVER reaches the model or the history.
        found = EMAIL_RE.search(normalize_spoken_email(customer_text)) or EMAIL_RE.search(customer_text)
        new_email = found.group(0).strip() if found else ""
        history_text = EMAIL_RE.sub("[email address provided]", customer_text)

        # ---- first answer after the greeting: "Hindi or English?" ----
        if self.stage == "lang_choice":
            picked = pick_language(t)
            if picked:
                self.stage = None
                self.lang, self.lang_locked = picked, True
                self._update_facts(history_text)
                return self._commit(history_text, say("lang_set", self.lang, name=self.customer_name))
            if len(re.findall(r"\w+", t)) <= 2 and not self._lang_retried:
                self._lang_retried = True                      # "Hello?" -> ask once more
                return self._commit(history_text, say("lang_again", "hi"), lang="hi")
            self.stage = None                                  # they just answered: carry on below

        # ---- language and situation for THIS turn ----
        self.lang = next_language(t, self.lang, sticky=self.lang_locked and self.lang == "hi")
        self.situation = detect_situation(t)
        if self.situation == "decline" and self.stage in ("anything_else", "confirm", "change"):
            self.situation = None                   # "no thanks" here just means "I'm done"
        short = len(re.findall(r"\w+", t)) <= 2 and bool(ACK_RE.fullmatch(t))
        self.short_streak = self.short_streak + 1 if short else 0

        self._update_facts(history_text)

        scripted = self._scripted_reply(customer_text, new_email)
        if scripted is not None:
            reply, end_call = scripted
            return self._commit(history_text, reply, end_call)

        # once every fact is known and the email is confirmed, the close is deterministic:
        # do not let the model drift back into discovery and re-ask old questions
        f = self.facts
        if (self.stage is None and not self.situation and self.email_confirmed
                and f.get("current_tool") and f.get("team_size") and f.get("pains")
                and (f.get("wants_demo") or f.get("asked_price"))):
            self.stage = "anything_else"

        # ---- the model writes this reply ----
        reask, self._reask = self._reask, False
        note = language_note(self.lang)
        if self.situation:
            note += "\n" + SITUATION_NOTES.get(self.situation, "")
        elif self.short_streak >= 3:
            note += "\n" + SITUATION_NOTES["bored"]
        elif short:
            note += ("\nThe customer only acknowledged. Do NOT repeat or rephrase your last line. "
                     "Move forward with ONE new point or ONE new question.")

        reply = self._ask_llm(history_text, note)
        if reply and self.lang == "hi" and looks_english(reply) and hindi_score(reply) < 3:
            retry = self._ask_llm(history_text, note + HI_FORCE)
            if retry and (not looks_english(retry) or hindi_score(retry) >= hindi_score(reply)):
                reply = retry          # keep the BETTER attempt, not blindly the first
        if reply and self._is_repeat(reply):
            retry = self._ask_llm(history_text, REPEAT_NOTE + note)
            reply = retry if (retry and not self._is_repeat(retry)) else self._progress_reply(history_text)
        if not reply:
            reply = self._fallback_reply(history_text)

        # Guardrail: we have no calendar, so never claim a booking
        if BOOKED_RE.search(reply):
            reply = SAFE_TIME_REPLY
        # Guardrail: never promise an email we have no address for
        if not self.customer_email and "?" not in reply and PROMISE_RE.search(reply):
            reply = ASK_EMAIL_REPLY

        if self._case_key:                          # this use-case example has now been told
            self.used_cases.add(self._case_key)
            self._case_key = None

        # Closing flow, but never bolt "anything else?" onto an apology or a calming reply
        calm = self.situation in ("angry", "trust", "confused", "decline")
        if self.stage is None and not calm and "?" not in reply and (reask or NOTED_RE.search(reply)):
            reply = reply.rstrip() + " Is there anything else you'd like to know?"
            self.stage = "anything_else"

        return self._commit(history_text, reply)

    def opening_message(self) -> dict:
        """Static greeting (no LLM call): asks which language the customer prefers."""
        text = (f"Namaste {self.customer_name}, main Aria bol rahi hoon, Voxora AI se. "
                "Aap Hindi mein baat karna pasand karenge, ya English mein?")
        self.history.append({"role": "assistant", "content": text})
        self.stage = "lang_choice"
        return {"sender": "ai", "text": text, "speech": speech_text(text, "hi"),
                "buying_intent": self.buying_intent, "sentiment": self.sentiment,
                "topic": "General", "end_call": False, "lang": "hi"}

    # ---------- end of call ----------

    def summarize_call(self) -> CallSummary:
        transcript = "\n".join(
            f"{'Aria' if m['role'] == 'assistant' else self.customer_name}: {m['content']}"
            for m in self.history
        )

        try:
            payload = run_summary(transcript).model_dump()
        except Exception:
            logging.exception("Groq summary failed")
            payload = {
                "summary": "Summary could not be generated.",
                "requirements": "Unknown",
                "objections": "Unknown",
                "next_steps": "Review the transcript manually.",
                "sales_status": "Follow-up Required",
                "buying_intent": self.buying_intent,
                "sentiment": self.sentiment,
            }

        # "No Response" is only valid if the customer never spoke.
        if any(m["role"] == "user" for m in self.history) and payload["sales_status"] == "No Response":
            payload["sales_status"] = "Interested"

        return CallSummary(**payload)

    def get_transcript(self) -> List[dict]:
        return self.history