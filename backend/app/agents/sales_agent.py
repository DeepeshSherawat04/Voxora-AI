"""
sales_agent.py - Aria, the live voice sales agent (powered by LangChain).

CHANGES IN THIS VERSION (all from the Dec 3 chat tests)
    1. REMOVED the context-blind "duplicate reply" swap. When the model repeated a line, the old code
       replaced it with a canned line ("What's the biggest headache...", "Would a quick free demo...",
       "Anything else about CloudDesk?") that ignored what the customer just said. That caused the
       off-topic replies after "ok", "no", "do you know my email". Now the model is asked ONCE more
       for a different reply, and the canned swap is gone.
    2. GOODBYE: "bye", "goodbye", "see you"... get a real goodbye and the packet carries
       end_call=True so the browser hangs up after the line is spoken.
    3. EMAIL READ-BACK: "do you know my email / tell me my email" is answered in code with the real
       address (the model never sees raw emails, so it can't leak or misuse them).
    4. EMAIL CONFIRMATION: when the customer asks for details by email, Aria asks WHICH address
       ("d@gmail.com or a different one?"). A spoken/typed new address replaces the form one and is
       read back.
    5. NO FAKE BOOKINGS: Aria may not say a demo is "booked/scheduled/confirmed"; such a reply is
       rewritten to "noted as your preferred time, our team will confirm by email".
    6. WRAP-UP STAGE: once the email is confirmed and the customer wants a demo/price, Aria stops
       asking discovery questions.
"""
import logging
import re
from typing import List

import groq

from app.langchain_core.chains import run_reply, run_summary
from app.models.schemas import CallSummary

MAX_TURNS = 14  # safety valve: agent steers to a close after this

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")

# Facts we pull out of what the customer says (cheap regex, no LLM call)
TOOL_RE = re.compile(
    r"\b(excel|spreadsheets?|google sheets?|sheets?|zoho|hubspot|salesforce|pipedrive|"
    r"notebook|diary|register|paper)\b", re.IGNORECASE)
TEAM_RE = re.compile(
    r"\b(\d{1,3})\s*(?:people|persons|members|reps|salespeople|sales people|employees|users)\b",
    re.IGNORECASE)
PRICE_RE = re.compile(r"\b(price|pricing|cost|costs|kitna|rate|charges?)\b", re.IGNORECASE)
DEMO_RE = re.compile(r"\bdemo\b", re.IGNORECASE)
NO_INTEREST_RE = re.compile(r"\b(not interested|no thanks|no thank you|don'?t call|nahi chahiye)\b",
                            re.IGNORECASE)
EMAIL_WORD_RE = re.compile(r"\b(e-?mail|mail)\b", re.IGNORECASE)
YES_RE = re.compile(
    r"^\s*(yes|yeah|yep|yup|sure|ok|okay|haan|ha|i am|i do|of course|correct|right|same|this one|"
    r"that'?s (fine|right|correct)|theek hai|sahi)\b", re.IGNORECASE)
NO_RE = re.compile(r"^\s*(no|nope|nahi|wrong|different|another|other)\b", re.IGNORECASE)

# --- new intent detectors -----------------------------------------------------
BYE_RE = re.compile(
    r"\b(bye|bye-?bye|goodbye|good bye|see you|take care|talk to you later|talk later|alvida|"
    r"phir milte|end the call|hang up)\b", re.IGNORECASE)
DONE_RE = re.compile(
    r"^\s*(no|nope|nahi|nothing|that'?s (all|it)|all good|i'?m good|i am good)\b", re.IGNORECASE)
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
    r"|\bbooked you\b|\bdemo is (booked|confirmed|scheduled)\b", re.IGNORECASE)

# Replies that promise an email
PROMISE_RE = re.compile(
    r"\b(e-?mail|mail)\b.*\b(you|details|pricing|overview)\b"
    r"|\b(send|share)\b.*\b(details|pricing|overview)\b",
    re.IGNORECASE,
)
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

    # ---------- memory + stage ----------

    def _last_ai(self) -> str:
        return next((m["content"] for m in reversed(self.history)
                     if m["role"] == "assistant"), "")

    def _update_facts(self, text: str) -> None:
        m = TOOL_RE.search(text)
        if m:
            self.facts["current_tool"] = m.group(1).lower()
        m = TEAM_RE.search(text)
        if m:
            self.facts["team_size"] = m.group(1)
        if PRICE_RE.search(text):
            self.facts["asked_price"] = True
        if DEMO_RE.search(text):
            self.facts["wants_demo"] = True

        last_ai = self._last_ai().lower()
        if "team_size" not in self.facts and "how many" in last_ai and "team" in last_ai:
            m = re.fullmatch(r"\D*(\d{1,3})\D*", text.strip())
            if m:
                self.facts["team_size"] = m.group(1)
        # the customer said yes to a demo offer
        if "demo" in last_ai and YES_RE.match(text):
            self.facts["wants_demo"] = True

    def _context_text(self) -> str:
        f = self.facts
        known = []
        if f.get("current_tool"):
            known.append(f"they currently track leads in {f['current_tool']}")
        if f.get("team_size"):
            known.append(f"their sales team has about {f['team_size']} people")
        if f.get("asked_price"):
            known.append("they asked about pricing")
        if f.get("wants_demo"):
            known.append("they are interested in a demo")

        text = ""
        if known:
            text += "\nWHAT YOU ALREADY KNOW (never ask for these again): " + "; ".join(known) + "."

        if self.email_confirmed and (f.get("wants_demo") or f.get("asked_price")):
            stage = ("WRAP-UP - the email is confirmed and they want a demo or price. Do NOT ask "
                     "discovery questions. Confirm the next step in one sentence, then ask if "
                     "they have any other question.")
        elif f.get("wants_demo") or f.get("asked_price") or self.buying_intent >= 70:
            stage = ("CLOSE - they show buying interest. Offer the free demo this week and "
                     "get their email if it is not collected yet.")
        elif f.get("current_tool") and f.get("team_size"):
            stage = ("CLOSE - you know their tool and team size. Pitch the one best-matching "
                     "feature and offer the free demo this week.")
        elif f.get("current_tool"):
            stage = ("PITCH - connect the pain of their current tool to ONE matching feature, "
                     "then ask how big their sales team is.")
        else:
            stage = ("DISCOVERY - find out what they use today to track leads and how big "
                     "the team is, one question at a time.")
        text += f"\nCONVERSATION STAGE: {stage}"
        return text

    def _system_text(self) -> str:
        """Build the system prompt text (the rules Aria must follow this turn)."""
        extra = f"\nCustomer name: {self.customer_name}."
        if self.customer_email:
            extra += "\nCustomer email: COLLECTED. Do not ask for it again."
        else:
            extra += ("\nCustomer email: NOT collected yet. Ask for it before "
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

    def _scripted_reply(self, text: str, new_email: str):
        """Return (reply, end_call) for turns the code must handle itself, else None."""
        # 1. the customer typed / said an email address
        if new_email:
            changed = bool(self.customer_email) and new_email.lower() != self.customer_email.lower()
            self.customer_email = new_email
            self.email_confirmed = True
            self.awaiting_email = None
            lead = "Thanks, I've updated it." if changed else "Thanks!"
            return (f"{lead} I'll send the details to {new_email} after the call. "
                    "Anything else you'd like to know?"), False

        # 2. goodbye -> real goodbye + hang up
        if BYE_RE.search(text):
            return self._goodbye(), True

        # 3. "do you know my email?" -> read it back and ask to confirm
        if EMAIL_ASK_RE.search(text):
            if self.customer_email:
                self.awaiting_email = "confirm"
                return (f"Yes, I have {self.customer_email}. "
                        "Is that the right address for the details?"), False
            self.awaiting_email = "new"
            return ASK_EMAIL_REPLY, False

        # 4. answer to "is that the right address?"
        if self.awaiting_email == "confirm":
            if YES_RE.match(text):
                self.email_confirmed = True
                self.awaiting_email = None
                return (f"Perfect, I'll send the details to {self.customer_email} after the "
                        "call. Anything else you'd like to know?"), False
            if NO_RE.match(text):
                self.awaiting_email = "new"
                return "No problem. What's the best email address to send the details to?", False

        # 5. "send me the details" -> ask WHICH address (once)
        if SEND_RE.search(text) and not self.email_confirmed:
            if self.customer_email:
                self.awaiting_email = "confirm"
                return (f"Sure! Should I send the details to {self.customer_email}, "
                        "or to a different address?"), False
            self.awaiting_email = "new"
            return ASK_EMAIL_REPLY, False

        # 6. "no / nothing" after "anything else?" -> close politely
        if re.search(r"anything else|any other question|any questions", self._last_ai().lower()) \
                and DONE_RE.match(text):
            return self._goodbye(), True

        return None

    # ---------- LLM path ----------

    def _fallback_reply(self, text: str) -> str:
        """Used ONLY when the LLM fails twice. Context-aware, never 'say that again'."""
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
        if f.get("current_tool"):
            if f.get("team_size"):
                return ("That's a good size for a shared pipeline. "
                        "Want a free demo this week to see it?")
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
        for attempt in (1, 2):
            try:
                turn = run_reply(self._system_text() + extra, self.history, history_text)
                candidate = (turn.reply or "").strip()
                if not candidate:
                    logging.error("LLM returned an EMPTY reply (attempt %d)", attempt)
                    continue
                self.buying_intent = round(0.6 * turn.buying_intent + 0.4 * self.buying_intent)
                self.sentiment = turn.sentiment
                self.topic = turn.topic
                return candidate
            except groq.NotFoundError:
                logging.exception("Groq model not found")
                return ""
            except Exception:
                logging.exception("Groq reply failed (attempt %d)", attempt)
        return ""

    def _is_repeat(self, reply: str) -> bool:
        seen = {m["content"].strip().lower() for m in self.history if m["role"] == "assistant"}
        return reply.strip().lower() in seen

    def _commit(self, history_text: str, reply: str, end_call: bool = False) -> dict:
        """Store the turn (emails masked in history) and build the packet for the websocket."""
        self.history.append({"role": "user", "content": history_text})
        self.history.append({"role": "assistant", "content": EMAIL_RE.sub("[email address]", reply)})
        return {
            "sender": "ai",
            "text": reply,
            "buying_intent": self.buying_intent,
            "sentiment": self.sentiment,
            "topic": self.topic,
            "end_call": end_call,        # the browser hangs up after speaking this line
        }

    def generate_reply(self, customer_text: str) -> dict:
        """One conversation turn. Returns a packet ready to broadcast over WS."""
        self.turn_count += 1

        # The raw address NEVER reaches the model or the history.
        found = EMAIL_RE.search(customer_text)
        new_email = found.group(0).strip() if found else ""
        history_text = EMAIL_RE.sub("[email address provided]", customer_text)
        self._update_facts(history_text)

        scripted = self._scripted_reply(customer_text, new_email)
        if scripted is not None:
            reply, end_call = scripted
            return self._commit(history_text, reply, end_call)

        reply = self._ask_llm(history_text)
        if reply and self._is_repeat(reply):
            retry = self._ask_llm(history_text, REPEAT_NOTE)   # ask once more, no canned swap
            if retry:
                reply = retry
        if not reply:
            reply = self._fallback_reply(history_text)

        # Guardrail: we have no calendar, so never claim a booking
        if BOOKED_RE.search(reply):
            reply = SAFE_TIME_REPLY
        # Guardrail: never promise an email we have no address for
        if not self.customer_email and "?" not in reply and PROMISE_RE.search(reply):
            reply = ASK_EMAIL_REPLY

        return self._commit(history_text, reply)

    def opening_message(self) -> dict:
        # Static text (no LLM call) and short, so the first words are heard quickly.
        text = (
            f"Hi {self.customer_name}, this is Aria from Voxora AI. "
            "Quick question - how are you managing your customer leads today?"
        )
        self.history.append({"role": "assistant", "content": text})
        return {"sender": "ai", "text": text, "buying_intent": self.buying_intent,
                "sentiment": self.sentiment, "topic": "General", "end_call": False}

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