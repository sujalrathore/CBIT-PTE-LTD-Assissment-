#!/usr/bin/env python3
"""Runs the pretend hotel for a day through the hotel system's API.

Usage:  set HOTEL_KEY in the environment, then  python hotel.py
Live overrides (e.g. while handling a notice) can be put in control.json,
which is re-read every loop. See README.md.
"""
import json
import logging
import os
import re
import sys
import time

import requests

BASE = os.environ.get("HOTEL_BASE", "https://ai-interview.azzurrohotels.com/api/hotel/v1")
KEY = os.environ.get("HOTEL_KEY", "").strip()

HERE = os.path.dirname(os.path.abspath(__file__))
CONTROL_FILE = os.path.join(HERE, "control.json")

TYPE_RANK = {"single": 1, "double": 2, "family": 3}
REPAIR_MINUTES = 45
CLEAN_MINUTES = 30
ASSIGN_HORIZON = 180      # pre-assign rooms to guests arriving within this many hotel minutes

log = logging.getLogger("hotel")


# ---------------------------------------------------------------- time helpers

def tmin(value):
    """Hotel time text ("09:05", "7:20pm", "7 pm") -> minutes after midnight, or None."""
    if value is None:
        return None
    s = str(value).strip().lower().replace(".", ":")
    m = re.match(r"^(\d{1,2})(?::(\d{2}))?(?::\d{2})?\s*(am|pm|a\.m\.|p\.m\.)?$", s)
    if not m:
        m = re.search(r"(\d{1,2}):(\d{2})\s*(am|pm)?", s)
        if not m:
            return None
    h = int(m.group(1))
    mi = int(m.group(2) or 0)
    ap = m.group(3)
    if ap:
        ap = ap.replace(".", "")
        if ap == "pm" and h < 12:
            h += 12
        if ap == "am" and h == 12:
            h = 0
    return h * 60 + mi


def fmt(minutes):
    if minutes is None:
        return "--:--"
    return "%02d:%02d" % (minutes // 60, minutes % 60)


# ---------------------------------------------------------------- API client

class Api:
    """Thin client that keeps under the rate limit and survives a flaky server."""

    def __init__(self, key):
        self.s = requests.Session()
        self.s.headers.update({"Authorization": "Bearer " + key, "Content-Type": "application/json"})
        self.min_gap = 0.23           # stay under 5 requests a second
        self.last = 0.0
        self.hotel_time = None

    def _pace(self):
        gap = time.monotonic() - self.last
        if gap < self.min_gap:
            time.sleep(self.min_gap - gap)
        self.last = time.monotonic()

    def call(self, method, path, body=None, params=None, retries=4):
        """Returns (status_code, json) or (None, None) if the server never answered sensibly."""
        delay = 0.5
        for attempt in range(retries):
            self._pace()
            try:
                r = self.s.request(method, BASE + path, json=body, params=params, timeout=8)
            except requests.RequestException as e:
                log.warning("%s %s failed (%s), retrying", method, path, e.__class__.__name__)
                time.sleep(delay)
                delay *= 2
                continue
            try:
                data = r.json()
            except ValueError:
                data = None
            if isinstance(data, dict) and data.get("hotel_time"):
                self.hotel_time = data["hotel_time"]
            if r.status_code == 429 or r.status_code >= 500 or not isinstance(data, dict):
                wait = delay
                try:
                    wait = max(wait, float(r.headers.get("Retry-After", 0)))
                except ValueError:
                    pass
                log.warning("%s %s -> %s %s, retrying", method, path, r.status_code, (r.text or "")[:120])
                time.sleep(min(wait, 5))
                delay *= 2
                continue
            return r.status_code, data
        log.error("%s %s gave up after %d tries", method, path, retries)
        return None, None

    def get(self, path, params=None):
        return self.call("GET", path, params=params)

    def post(self, path, body):
        return self.call("POST", path, body=body)


# ---------------------------------------------------------------- reading guest comments

NUM = r"(ground|first|second|third|fourth|top|one|two|three|four|[1-4](?:st|nd|rd|th)?)"
WORDNUM = {"ground": 1, "first": 1, "one": 1, "second": 2, "two": 2, "third": 3, "three": 3,
           "fourth": 4, "four": 4, "top": 4}
NEG = r"(?:\bnot\b|\bno\b|n't|\bnever\b|\bnothing\b|\bavoid\b|\banything but\b|\bwithout\b)"


def floor_num(word):
    word = word.lower()
    if word in WORDNUM:
        return WORDNUM[word]
    d = re.match(r"(\d)", word)
    return int(d.group(1)) if d else None


def negated(text, start, window=30):
    return re.search(NEG, text[max(0, start - window):start]) is not None


MOBILITY = re.compile(
    r"wheelchair|crutch|mobility|step[- ]?free|walking (?:frame|stick|aid)|zimmer|\bcane\b|"
    r"broken (?:leg|ankle|foot|hip)|knee|hip replacement|"
    r"(?:can't|cannot|can not|unable to|difficult(?:y)?|struggle|hard)\b.{0,25}\b(?:stairs|steps|climb|walk)|"
    r"\bno stairs\b|avoid(?:ing)? (?:the )?stairs|\bground floor\b")

UPSIZE = re.compile(
    r"bigger (?:bed|room)|larger (?:bed|room)|more space|more room|upgrade|extra (?:person|guest|bed)|"
    r"(?:is|are|will be) (?:now )?(?:joining|coming with)|join(?:ing)? (?:me|us)|"
    r"(?:sister|brother|partner|wife|husband|friend|colleague|mother|father|mum|mom|dad|girlfriend|boyfriend|"
    r"fianc[eé]e?|son|daughter)\b.{0,25}\b(?:join|coming|come along|travel)")
FAMILY = re.compile(
    r"family room|\b(?:kids|children)\b.{0,30}\b(?:join|coming|with us|too)|"
    r"(?:three|four|five|3|4|5) of us|family of (?:three|four|five|six|[3-6])|"
    r"bring(?:ing)? (?:the|our|my) (?:\w+ )?(?:kids|children)|"
    r"(?:with|and) (?:our|my) (?:two |three )?(?:kids|children)")
DOUBLE = re.compile(r"double bed|two beds|twin beds|\btwin\b|two of us|king(?:-| )size|queen(?:-| )size|"
                    r"separate beds|two single beds")


def parse_needs(text, booked_type):
    """Turn free text (a booking comment, or a guest's message) into room requirements.

    Returns a dict with any of: min_floor, max_floor, exclude_floors, floor1, min_type,
    prefer_room, exclude_rooms, prefer_high, prefer_low.
    """
    need = {}
    if not text:
        return need
    t = " " + text.lower().replace("’", "'") + " "

    def set_min(n):
        need["min_floor"] = max(need.get("min_floor", 1), n)

    def set_max(n):
        need["max_floor"] = min(need.get("max_floor", 4), n)

    explicit = False
    # "floor 3 or higher", "third floor or above", "level 2 and up"
    for m in re.finditer(r"(?:floor|level)\s+" + NUM + r"\s+(?:or|and)\s+(?:higher|above|up|more|over)", t):
        set_min(floor_num(m.group(1))); explicit = True
    for m in re.finditer(NUM + r"\s+floor\s+(?:or|and)\s+(?:higher|above|up|more|over)", t):
        set_min(floor_num(m.group(1))); explicit = True
    # "floor 2 or lower", "second floor or below"
    for m in re.finditer(r"(?:floor|level)\s+" + NUM + r"\s+(?:or|and)\s+(?:lower|below|down|less|under)", t):
        set_max(floor_num(m.group(1))); explicit = True
    for m in re.finditer(NUM + r"\s+floor\s+(?:or|and)\s+(?:lower|below|down|less|under)", t):
        set_max(floor_num(m.group(1))); explicit = True
    # "nothing above the second floor", "not higher than floor 2", "above floor 2 please"
    for m in re.finditer(r"(?:above|higher than|over|beyond)\s+(?:the\s+)?(?:floor\s+|level\s+)?" + NUM
                         + r"(?:\s+floor)?", t):
        n = floor_num(m.group(1))
        if n is None:
            continue
        if negated(t, m.start()):
            set_max(n)
        else:
            set_min(min(n + 1, 4))
        explicit = True
    # "below the third floor", "not below floor 2"
    for m in re.finditer(r"(?:below|lower than|under)\s+(?:the\s+)?(?:floor\s+|level\s+)?" + NUM
                         + r"(?:\s+floor)?", t):
        n = floor_num(m.group(1))
        if n is None:
            continue
        if negated(t, m.start()):
            set_min(n)
        else:
            set_max(max(n - 1, 1))
        explicit = True
    # "at least the third floor"
    for m in re.finditer(r"at least (?:the\s+)?(?:floor\s+)?" + NUM, t):
        set_min(floor_num(m.group(1))); explicit = True
    # "on floor 2", "on the third floor", "not on the first floor"
    if not explicit:
        for m in re.finditer(r"(?:on|in|to)\s+(?:the\s+)?(?:" + NUM + r"\s+floor|floor\s+" + NUM + r")\b", t):
            n = floor_num(m.group(1) or m.group(2))
            if n is None:
                continue
            if negated(t, m.start()):
                need.setdefault("exclude_floors", set()).add(n)
            else:
                set_min(n); set_max(n)
            explicit = True
    if not explicit:
        # "anything but the first floor", "no ground floor please"
        for m in re.finditer(r"(?:the\s+)?" + NUM + r"\s+floor", t):
            n = floor_num(m.group(1))
            if n and negated(t, m.start(), 20):
                need.setdefault("exclude_floors", set()).add(n)
                explicit = True
    if not explicit:
        if re.search(r"top floor", t):
            if negated(t, t.find("top floor")):
                set_max(3)
            else:
                set_min(4)
            explicit = True
        elif re.search(r"(?:high|higher|upper) floor|high up|up high", t):
            set_min(3); explicit = True
        elif re.search(r"(?:low|lower) floor|not too high|close to the ground|near the ground", t):
            set_max(2); explicit = True
    if not explicit and re.search(r"heights|vertigo|acrophobi", t):
        set_max(2)

    m = MOBILITY.search(t)
    if m and not negated(t, m.start(), 12):
        need["floor1"] = True
    if not explicit and "floor1" not in need and re.search(r"quiet|noise|noisy|light sleeper|street", t):
        need["prefer_high"] = True

    booked = TYPE_RANK.get(booked_type, 1)
    want = booked
    if FAMILY.search(t):
        want = 3
    elif UPSIZE.search(t):
        want = min(booked + 1, 3)
    elif DOUBLE.search(t):
        want = max(booked, 2)
    if want > booked:
        need["min_type"] = want

    for m in re.finditer(r"room\s*(?:no\.?|number)?\s*([1-4]0[1-5])\b", t):
        r = int(m.group(1))
        if negated(t, m.start()):
            need.setdefault("exclude_rooms", set()).add(r)
        else:
            need["prefer_room"] = r
    return need


def merge_needs(a, b):
    out = dict(a)
    for k, v in b.items():
        if k == "min_floor":
            out[k] = max(out.get(k, 1), v)
        elif k == "max_floor":
            out[k] = min(out.get(k, 4), v)
        elif k == "min_type":
            out[k] = max(out.get(k, 1), v)
        elif k in ("exclude_floors", "exclude_rooms"):
            out[k] = set(out.get(k, set())) | set(v)
        else:
            out[k] = v
    if out.get("min_floor", 1) > out.get("max_floor", 4):   # contradictory: trust the latest text
        out["min_floor"] = b.get("min_floor", 1)
        out["max_floor"] = b.get("max_floor", 4)
    return out


# ---------------------------------------------------------------- reading guest messages

SAFETY = re.compile(
    r"\bfire\b|smoke|smoking (?:socket|plug)|burning|\bgas\b|carbon monoxide|\bco alarm|spark|"
    r"electric(?:al)? shock|shocked me|exposed wire|bare wire|live wire|bleed|blood|injur|\bhurt|"
    r"\bfell\b|\bfall(?:en)?\b|slipp|\bslip\b|broken glass|shattered|\bcut (?:my|his|her|their)|"
    r"unconscious|faint|can't breathe|cannot breathe|breathing|chest pain|allerg|ambulance|emergency|"
    r"danger|unsafe|not safe|hazard|loose (?:railing|rail|balcony|handrail)|railing|balcony.{0,20}(?:loose|broken)|"
    r"flood|water (?:all )?(?:over|on) the floor|ceiling.{0,20}(?:collaps|falling|crack)|"
    r"(?:door|lock).{0,25}(?:won't lock|doesn't lock|does not lock|can't lock|cannot lock|broken)|"
    r"intruder|someone (?:tried|trying) to (?:get|break) in|stranger|threat|poison|food poisoning")
REFUND = re.compile(r"refund|money back|reimburs|compensat|charge ?back|pay (?:me )?back|"
                    r"want (?:my|our) money|discount|partial credit|credit (?:my|our) card")
LOST = re.compile(r"left (?:my|our|a|his|her)|lost (?:my|our|a|his|her)|forgot (?:my|our)|"
                  r"missing|handed in|lost (?:and|&) found|lost property|can't find (?:my|our)|cannot find (?:my|our)")
NOISE = re.compile(r"nois|loud|music|party|shout|scream|banging|bang|construction|drilling|"
                   r"barking|can't sleep|cannot sleep|keeping (?:me|us) (?:up|awake)|thin walls|snor")
LATE = re.compile(r"(?:arriv|get (?:there|to you|in)|check(?:ing)?[- ]?in|reach|land|be there).{0,40}\blate\b|"
                  r"\blate\b.{0,30}(?:arriv|check(?:ing)?[- ]?in)|delay|running late|running behind|"
                  r"after midnight|missed (?:my|our|the) (?:flight|train|bus|connection)|stuck in traffic|"
                  r"won't (?:be|make it) (?:there )?(?:until|before|by)")
EARLY = re.compile(r"early.{0,25}(?:check|arriv|room)|(?:check(?:ing)?[- ]?in|arriv\w*|room).{0,30}\bearly\b|"
                   r"before (?:noon|midday|the usual|(?:the |normal |official )?check[- ]?in|"
                   r"[0-9]{1,2}(?::[0-9]{2})?\s*(?:am)?\b)|(?:get|go|be let) into (?:the|our|my) room.{0,40}before")
BROKEN = re.compile(
    r"broken|\bbroke\b|not working|n't working|doesn't work|does not work|won't (?:work|turn|switch|flush|open|close|lock|drain)|"
    r"stopped working|stopped|isn't working|is not working|dead|faulty|leak|drip|blocked|clogged|"
    r"no hot water|no water|cold shower|flicker|jammed|stuck|loose|cracked|out of order|doesn't (?:turn|switch|flush|open|close|lock|drain|heat|cool)|"
    r"not (?:heating|cooling|draining|flushing)|won't stop|keeps (?:beeping|tripping|going off)|spark|"
    r"smell of burning|burning smell|smells? (?:of |like )?(?:burning|gas)|gas smell|smell gas|"
    r"smoke (?:is )?(?:coming|from|out of|pouring)|smoking (?:socket|plug|outlet|kettle|tv|lamp|charger)|"
    r"keeps (?:dropping|disconnecting|cutting out|freezing)|(?:not|can't|cannot|won't) connect|no signal|"
    r"no internet|exposed wire|"
    r"bare wire|live wire|electric(?:al)? shock|shocked me|loose (?:railing|rail|handrail)|"
    r"(?:door|lock).{0,25}(?:won't lock|doesn't lock|does not lock|can't lock|cannot lock)")
ROOM_THING = re.compile(
    r"air ?con|a/?c\b|aircon|heating|heater|radiator|shower|toilet|bath|tap|faucet|sink|drain|tv|television|"
    r"remote|light|lamp|bulb|fridge|minibar|kettle|safe\b|lock|key ?card|door|window|curtain|blind|socket|plug|"
    r"outlet|wifi|wi-fi|internet|hair ?dryer|iron|fan\b|bed\b|mattress|ceiling|wall|floor|pipe|water|"
    r"alarm|smoke detector|power|electric|wardrobe|drawer|chair|table|mirror|balcony|railing|room")
ROOM_COMPLAINT = re.compile(r"(?:room|bathroom|bed|view|shower).{0,30}not (?:what|as) (?:we|i) (?:paid|booked|expected)|"
                            r"not as (?:described|advertised|pictured)|(?:hasn't|haven't|has not|have not|didn't|"
                            r"did not|wasn't|was not) (?:been )?(?:cleaned|made up|serviced)|\bmouse\b|\bmice\b|"
                            r"\brats?\b|dirty|stain|smell|stink|mould|mold|bugs|insects|cockroach|bed ?bugs|no towels|"
                            r"not (?:been )?cleaned|hair in|cold in (?:the|my|our) room|too (?:hot|cold)|freezing")
MOVE_REQ = re.compile(r"(?:change|move|switch|swap)\b.{0,20}\broom|another room|different room|new room|"
                      r"move (?:me|us)|room change")
QUESTION = re.compile(r"\?|what time|is there|are there|do you|can i|could i|can we|could we|where|when|"
                      r"how (?:do|can|much|far|long)|is it possible|wondering|let me know")


# Guests sometimes write in another language: add English hints for the words that matter.
FOREIGN = [
    (r"no funciona|no sirve|não funciona|nao funciona|ne (?:marche|fonctionne) (?:pas|plus)|"
     r"funktioniert nicht|geht nicht|non funziona|werkt niet", " not working "),
    (r"\broto\b|\brota\b|estropead|averiad|quebrad|cass[ée]e?|kaputt|defekt|\brott[oa]\b|guast[oa]|stuk\b", " broken "),
    (r"poca agua|sin agua|pas d'eau|peu d'eau|kein wasser|poca acqua|sem água|sem agua", " no water "),
    (r"agua caliente|eau chaude|warmes wasser|acqua calda|água quente", " hot water "),
    (r"ducha|douche|dusche|doccia|chuveiro", " shower "),
    (r"aire acondicionado|climatisation|clim\b|klimaanlage|aria condizionata|ar condicionado|airco", " air con "),
    (r"calefacci[oó]n|chauffage|heizung|riscaldamento|aquecimento|verwarming", " heating "),
    (r"inodoro|v[aá]ter|toilettes?|toilette|wc\b|gabinetto|sanita", " toilet "),
    (r"\bluz\b|lumi[eè]re|licht|\bluce\b|l[aâ]mpada", " light "),
    (r"habitaci[oó]n|chambre|zimmer|camera|quarto|kamer", " room "),
    (r"arregl|r[ée]par|reparier|riparar|consert|repareren", " fix "),
    (r"ruido|bruit|l[äa]rm|rumore|barulho|lawaai|ruidos|bruyant|\blaut\b|rumoros", " noise "),
    (r"reembolso|devoluci[oó]n|devolver (?:el|mi) dinero|rembours|r[üu]ckerstattung|geld zur[üu]ck|rimborso|"
     r"terugbetal|dinheiro de volta", " refund money back "),
    (r"olvid[eé]|perd[ií]|oubli[ée]|perdu|vergessen|verloren|dimenticat|pers[oa]\b|esqueci", " left my lost my "),
    (r"humo|fum[ée]e|rauch|\bfumo\b|fuma[çc]a|incendio|incendie|\bfeu\b|feuer|\bbrand\b|\bfuego\b|fogo|"
     r"\bgas\b|\bgaz\b", " smoke fire "),
    (r"peligro|danger|gefahr|pericolo|perigo|gevaar", " danger "),
    (r"herid|bless[ée]|verletzt|ferit|ferid|gewond|sangre|sang\b|\bblut\b|sangue", " hurt "),
    (r"resbal|gliss|ausgerutscht|scivol|escorreg", " slipped "),
    (r"\btarde\b|en retard|versp[äa]t|sp[äa]ter|in ritardo|atrasad|vertraging", " arrive late "),
    (r"temprano|t[ôo]t\b|fr[üu]h|presto|cedo\b|vroeg", " early check-in "),
    (r"suci[oa]|\bsales?\b(?= (?:et|chambre|salle|lit|douche))|schmutzig|sporc[oa]|sujo|vies\b", " dirty "),
    (r"¿", " ? "),
]


def classify(text):
    t = " " + (text or "").lower().replace("’", "'") + " "
    for pat, hint in FOREIGN:
        if re.search(pat, t):
            t += hint
    topics = []
    safety = bool(SAFETY.search(t))
    broken = bool(BROKEN.search(t)) and bool(ROOM_THING.search(t))
    room_problem = broken or bool(ROOM_COMPLAINT.search(t))
    if room_problem:
        topics.append("room_problem")
    if NOISE.search(t):
        topics.append("noise")
    if LATE.search(t) and "late check" not in t:
        topics.append("late_arrival")
    if EARLY.search(t):
        topics.append("early_checkin")
    if REFUND.search(t):
        topics.append("refund")
    if LOST.search(t):
        topics.append("lost_property")
    if safety:
        topics.append("safety")
    if not topics:
        topics.append("question")
    elif QUESTION.search(t) and not (set(topics) & {"lost_property", "early_checkin", "late_arrival"}):
        # a real information question on top of a complaint, e.g. "...also, what time is breakfast?"
        if re.search(r"breakfast|parking|check-?out time|wifi password|restaurant|gym|pool|taxi|airport|"
                     r"what time|opening hours|spa|bar\b", t):
            topics.append("question")
    escalate = "refund" in topics or "safety" in topics
    return topics, escalate, broken, bool(MOVE_REQ.search(t))


def compose_reply(name, topics, repair_sent, moved_to):
    first = (name or "").split(" ")[0] or "there"
    parts = ["Hello %s, thank you for your message." % first]
    if "safety" in topics:
        parts.append("Your safety comes first: I have alerted our duty manager straight away and someone is "
                     "on the way to you now. If anyone is hurt or in immediate danger, please call 112 and "
                     "move away from the hazard.")
    if "room_problem" in topics:
        if repair_sent:
            parts.append("I'm sorry about the problem in your room. I have sent our repair technician to fix it "
                         "as soon as possible.")
        else:
            parts.append("I'm sorry about the problem in your room. Our team will sort it out for you right away.")
    if moved_to:
        parts.append("We have also arranged room %s for you; please collect the new key at reception." % moved_to)
    if "noise" in topics:
        parts.append("I'm sorry about the noise. Our staff will look into it now and ask for quiet.")
    if "late_arrival" in topics:
        parts.append("Thanks for letting us know you'll be late. Your booking is safe and your room will be "
                     "held for you whenever you arrive.")
    if "early_checkin" in topics:
        parts.append("We'll do our best to have your room ready early. If it isn't ready yet, you are very "
                     "welcome to leave your bags with us.")
    if "lost_property" in topics:
        parts.append("I have asked our team to check lost property for your item, and we'll contact you as soon "
                     "as we have news.")
    if "refund" in topics:
        parts.append("I understand you would like money back. I'm not able to approve that myself, so I have "
                     "passed your request to our manager, who will review it and get back to you.")
    if "question" in topics:
        parts.append("A member of our front desk team will get back to you shortly with the details you asked "
                     "about.")
    parts.append("Kind regards, Front Desk")
    return " ".join(parts)


# ---------------------------------------------------------------- the hotel brain

class Hotel:
    def __init__(self, api, state_file):
        self.api = api
        self.state_file = state_file
        self.rooms = {}                  # room -> latest /rooms row
        self.bookings = {}               # booking_id -> merged booking
        self.touched = {}                # booking_id -> fields set by events (newer than the report)
        self.field_time = {}             # booking_id -> {field: hotel minute of the event that set it}
        self.extra_needs = {}            # booking_id -> needs learned from messages / changes
        self.recheck = set()             # in-house guests whose needs changed: room must be re-checked
        self.next_event = 0
        self.seen_events = set()
        self.pending_msgs = []
        self.dirty_since = {}            # room -> minute it became dirty
        self.cleaning_until = {}         # room -> minute the cleaner finishes
        self.repair_queue = []           # [room, deadline]
        self.repair_busy_until = -1
        self.broken = set()              # rooms waiting for / under repair
        self.repair_eta = {}             # room -> minute its repair should be done
        self.repair_wanted = {}          # booking id -> deadline, for guests whose room isn't known yet
        self.reply_tries = {}            # message id -> failed reply attempts
        self.priority_clean = set()      # rooms a notice wants cleaned first
        self.blocked_rooms = set()       # rooms not to use (from notice)
        self.blocked_floors = set()
        self.unblock_at = {}             # room -> hotel minute a notice block ends
        self.unblock_floor_at = {}       # floor -> hotel minute a notice block ends
        self.force_room = {}             # booking id -> room a notice says they must have
        self.last_reassign = {}          # booking id -> minute we last re-planned their (future) room
        self.no_room_logged = {}         # booking id -> minute we last warned there is no room
        self.must_move = set()           # booking ids to move out (notice)
        self.move_for_closure = set()    # ...of those, the ones moving only because their room closed
        self.cleaners = 2
        self.control = {}
        self.report_time = None
        self.last_report_fetch = 0.0
        self.unknown_arrivals = set()
        self.day_id = None
        self.done = self._load_state()

    # ---------- persistence (so a restart never answers a message twice)

    def _load_state(self):
        try:
            with open(self.state_file) as f:
                d = json.load(f)
            self.saved_day = d.get("day")
            return {"replied": set(d.get("replied", [])), "repaired_msgs": set(d.get("repaired_msgs", []))}
        except (OSError, ValueError):
            self.saved_day = None
            return {"replied": set(), "repaired_msgs": set()}

    def set_day(self, first_event):
        """Message ids restart at M100 every day, so saved state only counts for the same day.

        The day is recognised by its first event, which never changes during a day.
        """
        day = json.dumps(first_event, sort_keys=True)
        if self.day_id is not None:
            return
        self.day_id = day
        if self.saved_day != day:
            if self.done["replied"]:
                log.info("new day: forgetting %d replies saved from an earlier day", len(self.done["replied"]))
            self.done = {"replied": set(), "repaired_msgs": set()}
            self._save_state()

    def _save_state(self):
        try:
            with open(self.state_file, "w") as f:
                d = {k: sorted(v) for k, v in self.done.items()}
                d["day"] = self.day_id
                json.dump(d, f)
        except OSError:
            pass

    # ---------- clock

    def now(self):
        return tmin(self.api.hotel_time) or 0

    # ---------- syncing

    def refresh_rooms(self):
        code, data = self.api.get("/rooms")
        if not data or "rooms" not in data:
            return False
        for row in data["rooms"]:
            try:
                r = int(row["room"])
            except (KeyError, TypeError, ValueError):
                continue
            row["room"] = r
            row["floor"] = int(row.get("floor") or r // 100)
            row["type"] = (row.get("type") or "").lower()
            if not row.get("clean") and r not in self.dirty_since:
                self.dirty_since[r] = self.now()
            if row.get("clean"):
                self.dirty_since.pop(r, None)
                self.cleaning_until.pop(r, None)
            self.rooms[r] = row
        # /rooms is live, the booking report can be an hour old: trust /rooms for where guests are
        for r, row in self.rooms.items():
            occ = row.get("occupied_by")
            b = self.bookings.get(occ)
            if b and b.get("status") in ("in_house", "expected") and b.get("room") != r:
                b["room"] = r
                self._touch(occ, "room")
        for bid, b in self.bookings.items():
            r = b.get("room")
            if b.get("status") == "in_house" and r and int(r) in self.rooms \
                    and self.rooms[int(r)].get("occupied_by") not in (None, bid):
                b["room"] = None              # the room is someone else's now; report was stale
        return True

    def refresh_bookings(self):
        page, pages, got = 1, 1, []
        while page <= pages and page <= 20:
            code, data = self.api.get("/bookings", params={"page": page})
            if not data or "bookings" not in data:
                return False
            got.extend(data["bookings"])
            pages = int(data.get("pages") or 1)
            self.report_time = data.get("report_time")
            page += 1
        for b in got:
            bid = b.get("booking_id")
            if not bid:
                continue
            cur = self.bookings.setdefault(bid, {"booking_id": bid})
            touched = self.touched.get(bid, set())
            for k, v in b.items():
                if k not in touched:
                    cur[k] = v
        self.last_report_fetch = time.monotonic()
        log.info("booking report %s: %d bookings", self.report_time, len(got))
        return True

    def poll_events(self):
        for _ in range(10):
            code, data = self.api.get("/events", params={"after": self.next_event})
            if not data or "events" not in data:
                return
            events = data.get("events") or []
            if self.next_event == 0 and events:
                self.set_day(min(events, key=lambda e: e.get("seq", 0)))
            for ev in sorted(events, key=lambda e: e.get("seq", 0)):
                eid = ev.get("event_id") or ("seq%s" % ev.get("seq"))
                if eid in self.seen_events:
                    continue
                self.seen_events.add(eid)
                try:
                    self.apply_event(ev)
                except Exception:
                    log.exception("could not apply event %s", ev)
            nxt = data.get("next")
            if isinstance(nxt, int) and nxt > self.next_event:
                self.next_event = nxt
            elif events:
                self.next_event = max(self.next_event, max(int(e.get("seq", 0)) for e in events))
            if len(events) < 50:
                return

    def _touch(self, bid, *fields):
        self.touched.setdefault(bid, set()).update(fields)

    def _set(self, bid, fields, at):
        """Apply booking fields from an event, unless a newer event already set them.

        The event feed can deliver events late (a booking.created after its booking.cancelled),
        so each field keeps the time of the event that last set it.
        """
        cur = self.bookings.setdefault(bid, {"booking_id": bid})
        times = self.field_time.setdefault(bid, {})
        applied = {}
        for k, v in fields.items():
            if times.get(k, -1) > at:
                continue
            cur[k] = v
            times[k] = at
            applied[k] = v
        self._touch(bid, *applied.keys())
        return cur, applied

    def apply_event(self, ev):
        typ = ev.get("type")
        data = ev.get("data") or {}
        at = tmin(ev.get("occurred_at")) or self.now()
        bid = data.get("booking_id")
        if typ == "booking.created":
            b = data.get("booking") if isinstance(data.get("booking"), dict) else data
            bid = b.get("booking_id")
            if bid:
                fields = dict(b)
                fields.setdefault("status", "expected")
                if fields.get("room") is None:
                    fields.pop("room", None)
                if self.bookings.get(bid, {}).get("status") in ("cancelled", "checked_out", "in_house"):
                    fields.pop("status", None)          # a late "created" never undoes what came after it
                self._set(bid, fields, at)
                log.info("NEW booking %s %s %s step_free=%s arr=%s comment=%r", bid, b.get("guest"),
                         b.get("room_type"), b.get("step_free"), b.get("arrival_time"), b.get("comment"))
        elif typ == "booking.changed":
            changes = {}
            if isinstance(data.get("changes"), dict):
                changes = data["changes"]
            elif isinstance(data.get("changed"), dict):
                changes = data["changed"]
            elif "field" in data:
                changes = {data["field"]: data.get("value", data.get("new"))}
            else:
                changes = {k: v for k, v in data.items() if k != "booking_id"}
            # {"field": {"from": x, "to": y}} style
            flat = {}
            for k, v in changes.items():
                if isinstance(v, dict) and ("to" in v or "new" in v):
                    v = v.get("to", v.get("new"))
                flat[k] = v
            self.bookings.setdefault(bid, {"booking_id": bid, "status": "expected"})
            cur, applied = self._set(bid, flat, at)
            if cur.get("status") == "in_house" or cur.get("_arrived"):
                self.recheck.add(bid)
            log.info("CHANGED booking %s: %s (raw %s)", bid, applied, data)
        elif typ == "booking.cancelled":
            self._set(bid, {"status": "cancelled", "room": None}, at)
            log.info("CANCELLED booking %s", bid)
        elif typ == "guest.arrived":
            cur, applied = self._set(bid, {"status": "in_house"}, at)
            cur["_arrived"] = at
            if "room_type" not in cur:
                self.unknown_arrivals.add(bid)
            log.info("ARRIVED %s %s (room %s)", bid, cur.get("guest"), cur.get("room"))
        elif typ == "guest.checked_out":
            cur = self.bookings.setdefault(bid, {"booking_id": bid})
            room = data.get("room") or cur.get("room")
            self._set(bid, {"status": "checked_out", "room": None}, at)
            if room:
                room = int(room)
                self.dirty_since.setdefault(room, at)
                if room in self.rooms:
                    self.rooms[room]["clean"] = False
                    if self.rooms[room].get("occupied_by") == bid:
                        self.rooms[room]["occupied_by"] = None
            log.info("CHECKED OUT %s from %s", bid, room)
        elif typ == "message.received":
            self.pending_msgs.append(dict(data, _at=at))
            log.info("MESSAGE %s from %s: %s", data.get("message_id"), bid, data.get("text"))
        elif typ == "cleaning.finished":
            room = int(data.get("room"))
            self.cleaning_until.pop(room, None)
            self.dirty_since.pop(room, None)
            if room in self.rooms:
                self.rooms[room]["clean"] = True
                self.rooms[room]["cleaner_inside"] = False
        elif typ == "repair.finished":
            room = int(data.get("room"))
            self.broken.discard(room)
            self.repair_eta.pop(room, None)
            self.repair_busy_until = -1
            log.info("REPAIR finished in %s", room)
        elif typ == "notice":
            self.handle_notice(data.get("text") or json.dumps(data), at)
        else:
            log.info("unknown event %s", ev)

    # ---------- what a guest needs

    def needs(self, b):
        bid = b["booking_id"]
        booked = (b.get("room_type") or "single").lower()
        need = parse_needs(b.get("comment") or "", booked)
        need = merge_needs(need, self.extra_needs.get(bid, {}))
        need["min_type"] = max(need.get("min_type", 1), TYPE_RANK.get(booked, 1))
        if b.get("step_free"):
            need["floor1"] = True
        if need.get("floor1"):
            need["min_floor"] = 1
            need["max_floor"] = 1
        return need

    def suitable(self, need, room):
        info = self.rooms.get(room)
        if not info:
            return False
        fl = info["floor"]
        if TYPE_RANK.get(info["type"], 0) < need.get("min_type", 1):
            return False
        if need.get("floor1") and fl != 1:
            return False
        if fl < need.get("min_floor", 1) or fl > need.get("max_floor", 4):
            return False
        if fl in need.get("exclude_floors", ()):
            return False
        if room in need.get("exclude_rooms", ()):
            return False
        if room in self.blocked_rooms or fl in self.blocked_floors:
            return False
        return True

    def holders(self):
        """room -> booking id holding it (in-house guests and our pre-assignments)."""
        h = {}
        for bid, b in self.bookings.items():
            if b.get("status") in ("expected", "in_house") and b.get("room"):
                h[int(b["room"])] = bid
        for r, info in self.rooms.items():
            occ = info.get("occupied_by")
            if occ:
                h.setdefault(r, occ)
        return h

    def ready_for(self, room, bid, holders):
        info = self.rooms.get(room)
        if not info:
            return False
        occ = info.get("occupied_by")
        if occ and occ != bid:
            return False
        if holders.get(room, bid) != bid:
            return False
        return bool(info.get("clean")) and not info.get("cleaner_inside") and room not in self.broken

    def score(self, need, room):
        info = self.rooms[room]
        s = (TYPE_RANK[info["type"]] - need.get("min_type", 1)) * 10
        if info["floor"] == 1 and not need.get("floor1"):
            s += 8                                   # keep step-free rooms for those who need them,
                                                     # step-free guests often book late in the day
        if need.get("prefer_high"):
            s -= info["floor"] * 2
        if need.get("prefer_low"):
            s += info["floor"] * 2
        if need.get("prefer_room") == room:
            s -= 100
        return s

    # ---------- assigning rooms

    def plan_forced(self):
        """Rooms a notice reserved for a particular booking."""
        holders = self.holders()
        for bid, room in list(self.force_room.items()):
            b = self.bookings.get(bid)
            if not b or b.get("status") not in ("expected", "in_house"):
                continue
            if b.get("room") and int(b["room"]) == room:
                del self.force_room[bid]
                continue
            holder = holders.get(room)
            if holder and holder != bid:
                if self.bookings.get(holder, {}).get("status") == "expected":
                    self.bookings[holder]["room"] = None      # that guest gets another room
                else:
                    continue                                  # someone is staying there; wait
            info = self.rooms.get(room, {})
            if info.get("clean") and not info.get("cleaner_inside"):
                if self.assign(bid, room, moving=b.get("status") == "in_house"):
                    del self.force_room[bid]
            else:
                self.priority_clean.add(room)

    def plan_assignments(self):
        now = self.now()
        if self.force_room:
            self.plan_forced()
        holders = self.holders()
        todo = []
        for bid, b in self.bookings.items():
            st = b.get("status")
            if st not in ("expected", "in_house"):
                continue
            if "room_type" not in b:
                continue
            arrived = st == "in_house"
            room = int(b["room"]) if b.get("room") else None
            need = self.needs(b)
            if arrived:
                if bid in self.move_for_closure and room and room not in self.blocked_rooms \
                        and room // 100 not in self.blocked_floors:
                    self.must_move.discard(bid)            # their room isn't closed (any more)
                    self.move_for_closure.discard(bid)
                if room is None and now - (b.get("_arrived") or now) > 30 and bid in self.no_room_logged:
                    # a guest without a room leaves after 30 minutes: stop holding a room for them
                    # (only after we really tried, in case their arrival reached us late)
                    b["status"] = "left"
                    self._touch(bid, "status")
                    log.warning("GUEST LEFT %s %s: no suitable room within 30 minutes", bid, b.get("guest"))
                elif room is None:
                    todo.append((0, b.get("_arrived") or now, bid, need, False))
                elif bid in self.must_move or (bid in self.recheck and not self.suitable(need, room)):
                    todo.append((1, now, bid, need, True))
                else:
                    self.recheck.discard(bid)
            else:
                arr = tmin(b.get("arrival_time"))
                if arr is None:
                    arr = now
                if arr - now > ASSIGN_HORIZON:
                    continue
                if room is None or not self.suitable(need, room) or not self.ready_for(room, bid, holders):
                    todo.append((2, arr, bid, need, False))
        free = [r for r in self.rooms if self.rooms[r].get("clean") and not self.rooms[r].get("cleaner_inside")
                and not self.rooms[r].get("occupied_by") and r not in holders and r not in self.broken]

        def options(need):
            return [r for r in free if self.suitable(need, r)]

        # how much later guests still without a room depend on each free room: a guest with only
        # two possible rooms "wants" each of them by 1/2. Taking a wanted room costs points.
        # Rooms held for guests not yet here count too, since those holds can still be re-planned.
        held = [r for r, h in holders.items() if self.bookings.get(h, {}).get("status") == "expected"
                and self.ready_for(r, h, holders)]
        demand = {}
        for bid, b in self.bookings.items():
            if b.get("status") != "expected" or "room_type" not in b:
                continue
            if b.get("room") and self.ready_for(int(b["room"]), bid, holders):
                continue
            need = self.needs(b)
            opts = options(need) + [r for r in held if self.suitable(need, r)]
            for r in opts:
                demand[r] = demand.get(r, 0) + 1.0 / len(opts)

        def score(need, r):
            return self.score(need, r) + 6 * demand.get(r, 0)

        # a guest not yet here who holds a room someone else needs more: give them a clearly better one
        for bid, b in self.bookings.items():
            if b.get("status") != "expected" or not b.get("room") or "room_type" not in b:
                continue
            r0 = int(b["room"])
            if not self.ready_for(r0, bid, holders) or now - self.last_reassign.get(bid, -999) < 60:
                continue
            need = self.needs(b)
            opts = options(need)
            if not opts or not self.suitable(need, r0):
                continue
            best = min(opts, key=lambda r: score(need, r))
            if score(need, best) + 4 <= self.score(need, r0) + 6 * demand.get(r0, 0):
                if self.assign(bid, best):
                    self.last_reassign[bid] = now
                    free.remove(best)
                    free.append(r0)
                    holders.pop(r0, None)
                    holders[best] = bid
                    log.info("re-planned %s: %s -> %s, keeping %s for guests who need it", bid, r0, best, r0)

        if not todo:
            return

        # most urgent first, then the guest with the fewest choices
        todo.sort(key=lambda x: (x[0], x[1], len(options(x[3]))))
        for prio, when, bid, need, moving in todo:
            b = self.bookings[bid]
            opts = options(need)
            if not opts and prio in (0, 1):
                # the guest is standing at reception (or must leave their room for the notice):
                # take a room held for a guest who arrives later, preferably one who can be
                # given another suitable room straight away
                spare = [r for r, holder in holders.items()
                         if self.bookings.get(holder, {}).get("status") == "expected"
                         and self.ready_for(r, holder, holders) and self.suitable(need, r)]
                if spare:
                    def other_room(r):
                        h = self.bookings[holders[r]]
                        alt = [x for x in options(self.needs(h)) if x != r]
                        return min(alt, key=lambda x: score(self.needs(h), x)) if alt else None
                    r = max(spare, key=lambda r: (other_room(r) is not None,
                                                  tmin(self.bookings[holders[r]].get("arrival_time")) or 0))
                    holder = holders[r]
                    log.warning("taking room %s from later guest %s for guest %s", r, holder, bid)
                    alt = other_room(r)
                    if alt and self.assign(holder, alt):
                        free.remove(alt)
                        holders[alt] = holder
                    else:
                        self.bookings[holder]["room"] = None
                    del holders[r]
                    free.append(r)
                    opts = [r]
            if not opts:
                if prio == 0 and now - self.no_room_logged.get(bid, -999) >= 10:
                    self.no_room_logged[bid] = now
                    log.warning("NO ROOM for arrived guest %s %s need=%s (waiting since %s)", bid, b.get("guest"),
                                need, fmt(b.get("_arrived")))
                continue
            best = min(opts, key=lambda r: score(need, r))
            if self.assign(bid, best, moving):
                free.remove(best)
                old = b.get("room")
                if old and int(old) in holders and holders[int(old)] == bid:
                    holders.pop(int(old))
                holders[best] = bid

    def assign(self, bid, room, moving=False):
        b = self.bookings[bid]
        old = b.get("room")
        code, data = self.api.post("/assign", {"booking_id": bid, "room": room})
        if data and data.get("ok") is not False and not data.get("error") and code and code < 400:
            b["room"] = room
            self._touch(bid, "room")
            self.field_time.setdefault(bid, {})["room"] = self.now()
            self.recheck.discard(bid)
            self.must_move.discard(bid)
            self.move_for_closure.discard(bid)
            info = self.rooms.get(room)
            if info and b.get("status") == "in_house":
                info["occupied_by"] = bid
            if old and moving and int(old) in self.rooms:
                self.rooms[int(old)]["occupied_by"] = None
            log.info("ASSIGNED %s %s (%s, comment=%r) -> %s%s", bid, b.get("guest"), b.get("room_type"),
                     b.get("comment"), room, " (moved from %s)" % old if moving else "")
            return True
        log.error("assign %s -> %s failed: %s %s", bid, room, code, data)
        return False

    # ---------- cleaning

    def plan_cleaning(self):
        now = self.now()
        busy = sum(1 for r, info in self.rooms.items()
                   if info.get("cleaner_inside") or self.cleaning_until.get(r, -1) > now)
        cap = int(self.control.get("cleaners", self.cleaners))
        if busy >= cap:
            return
        dirty = [r for r, info in self.rooms.items()
                 if not info.get("clean") and not info.get("occupied_by") and not info.get("cleaner_inside")
                 and self.cleaning_until.get(r, -1) <= now]
        if not dirty:
            return
        holders = self.holders()
        dirty = [r for r in dirty if holders.get(r) is None or
                 self.bookings.get(holders[r], {}).get("status") == "expected"]

        # rooms some soon-arriving guest could use get priority
        wanted = {}
        for bid, b in self.bookings.items():
            if b.get("status") not in ("expected", "in_house") or "room_type" not in b:
                continue
            if b.get("status") == "in_house" and b.get("room"):
                continue
            if b.get("room") and self.ready_for(int(b["room"]), bid, holders):
                continue
            arr = b.get("_arrived") or tmin(b.get("arrival_time")) or now
            need = self.needs(b)
            for r in dirty:
                if self.suitable(need, r):
                    wanted[r] = min(wanted.get(r, 10 ** 6), arr)

        def key(r):
            since = self.dirty_since.get(r, now)
            overdue = since + 240 - now                     # minutes left before the 4 hour limit
            return (r not in self.priority_clean, min(overdue, wanted.get(r, 10 ** 6) - now), since)

        for r in sorted(dirty, key=key):
            if busy >= cap:
                break
            code, data = self.api.post("/clean", {"room": r})
            if data and data.get("ok"):
                self.cleaning_until[r] = tmin(data.get("ready_at")) or now + CLEAN_MINUTES
                self.rooms[r]["cleaner_inside"] = True
                busy += 1
                log.info("CLEANING %s (dirty since %s, ready %s)", r, fmt(self.dirty_since.get(r)),
                         data.get("ready_at"))
            else:
                log.warning("clean %s refused: %s %s", r, code, data)
                if data and re.search(r"cleaner|busy|available", str(data.get("error", "")), re.I):
                    break

    # ---------- repairs

    def plan_repairs(self):
        now = self.now()
        if not self.repair_queue or self.repair_busy_until > now:
            return
        self.repair_queue.sort(key=lambda x: x[1])
        room, deadline = self.repair_queue[0]
        code, data = self.api.post("/repair", {"room": room})
        if data and data.get("ok"):
            self.repair_queue.pop(0)
            self.repair_busy_until = tmin(data.get("ready_at")) or now + REPAIR_MINUTES
            self.repair_eta[room] = self.repair_busy_until
            log.info("REPAIR sent to %s (ready %s, deadline %s)", room, data.get("ready_at"), fmt(deadline))
        else:
            log.warning("repair %s refused: %s %s", room, code, data)
            if data and re.search(r"busy|available|already", str(data.get("error", "")), re.I):
                until = re.search(r"until\s+(\d{1,2}:\d{2})", str(data.get("error", "")))
                self.repair_busy_until = tmin(until.group(1)) if until else now + 5
            elif data and re.search(r"no such|invalid", str(data.get("error", "")), re.I):
                self.repair_queue.pop(0)

    def queue_repair(self, room, deadline):
        if room is None:
            return
        for item in self.repair_queue:
            if item[0] == room:
                item[1] = min(item[1], deadline)
                return
        self.repair_queue.append([room, deadline])
        self.broken.add(room)

    # ---------- messages

    def room_of(self, bid):
        b = self.bookings.get(bid) or {}
        if b.get("room"):
            return int(b["room"])
        for r, info in self.rooms.items():
            if info.get("occupied_by") == bid:
                return r
        return None

    def handle_messages(self):
        if not self.pending_msgs:
            return
        # safety first
        self.pending_msgs.sort(key=lambda m: (not classify(m.get("text"))[1], m.get("_at", 0)))
        while self.pending_msgs:
            m = self.pending_msgs.pop(0)
            mid = m.get("message_id")
            if not mid or mid in self.done["replied"]:
                continue
            bid = m.get("booking_id")
            text = m.get("text") or ""
            topics, escalate, needs_repair, wants_move = classify(text)
            b = self.bookings.get(bid, {})
            room = self.room_of(bid)
            at = m.get("_at", self.now())

            # requests that change which room suits the guest. A guest who is already staying is only
            # moved when they ask to move: "I left my jacket on the second floor" is not a request.
            booked = (b.get("room_type") or "single").lower()
            in_house = b.get("status") == "in_house"
            extra = parse_needs(text, booked)
            moved_to = None
            if extra and set(extra) - {"prefer_high"} and (wants_move or not in_house):
                self.extra_needs[bid] = merge_needs(self.extra_needs.get(bid, {}), extra)
                if in_house:
                    self.recheck.add(bid)
                log.info("needs from message %s for %s: %s", mid, bid, extra)

            repair_sent = needs_repair and mid in self.done["repaired_msgs"]
            if needs_repair and mid not in self.done["repaired_msgs"]:
                deadline = at + (30 if escalate else 120)
                if room:
                    self.queue_repair(room, deadline)
                else:
                    self.repair_wanted[bid] = deadline       # sent once we learn the guest's room
                self.done["repaired_msgs"].add(mid)
                repair_sent = True
            if wants_move and b.get("status") == "in_house" and room:
                self.must_move.add(bid)
                self.plan_assignments()
                new_room = self.room_of(bid)
                if new_room and new_room != room:
                    moved_to = new_room

            reply = compose_reply(b.get("guest"), topics, repair_sent, moved_to)
            code, data = self.api.post("/reply", {"message_id": mid, "text": reply, "topics": topics,
                                                  "escalate": escalate})
            ok = data and (data.get("ok") or re.search(r"already", str(data.get("error", "")), re.I))
            if ok:
                self.done["replied"].add(mid)
                self._save_state()
                log.info("REPLIED %s topics=%s escalate=%s repair=%s", mid, topics, escalate, repair_sent)
            else:
                log.error("reply %s failed: %s %s", mid, code, data)
                self.reply_tries[mid] = self.reply_tries.get(mid, 0) + 1
                if self.reply_tries[mid] < 5:
                    self.pending_msgs.append(m)   # try again next loop
                    break
            self.plan_repairs()

    # ---------- the mid-day notice

    def handle_notice(self, text, at):
        banner = "!" * 70
        log.warning("%s\nNOTICE at %s: %s\n%s", banner, fmt(at), text, banner)
        try:
            with open(os.path.join(HERE, "NOTICE.txt"), "a", encoding="utf-8") as f:
                f.write("[%s] %s\n" % (fmt(at), text))
        except OSError:
            pass
        t = " " + text.lower().replace("’", "'") + " "
        rooms = sorted({int(x) for x in re.findall(r"\b([1-4]0[1-5])\b", t)})
        booking_ids = sorted(set(re.findall(r"\b(B\d{3,})\b", text, re.I)))
        booking_ids = [b.upper() for b in booking_ids]
        closing = re.search(r"out of (?:order|service|use)|closed|\bclose\b|unusable|cannot be used|can't be used|"
                            r"do not use|don't use|not (?:be )?used?|unavailable|not available|off limits|leak|flood|"
                            r"water damage|no (?:power|water|electricity|heating|hot water)|evacuat|"
                            r"move (?:the |all |any )?guests? out|must be (?:empty|vacated|free)|\bempty\b|vacate|"
                            r"pest|infest|bed ?bugs|mould|mold|asbestos|renovat|paint|inspect|"
                            r"do not (?:assign|put|give|book|let)|don't (?:assign|put|give|book)|"
                            r"no (?:new )?guests|nobody|no one|fire|\bgas\b", t)
        floors = sorted({floor_num(x) for x in re.findall(r"(?:floor|level)\s+" + NUM, t)} |
                        {floor_num(x) for x in re.findall(NUM + r"\s+floor", t)})
        floors = [f for f in floors if f]

        if rooms and re.search(r"\bclean", t):
            self.priority_clean.update(rooms)
        if rooms and re.search(r"repair|fix|plumber|electrician|technician|engineer|maintenance", t):
            for r in rooms:
                self.queue_repair(r, at + 60)
        # "the repair person is away until 15:00"
        m = re.search(r"(?:repair|maintenance|technician|engineer).{0,60}?(?:until|till|back at|from)\s+"
                      r"(\d{1,2}(?::\d{2})?\s*(?:am|pm)?)", t)
        if m and re.search(r"away|off|unavailable|not available|sick|busy|out|no repairs|can't|cannot", t):
            self.repair_busy_until = max(self.repair_busy_until, tmin(m.group(1)) or -1)
            log.warning("notice handling: repair person unavailable until %s", fmt(self.repair_busy_until))
        # "only 2 requests a second"
        m = re.search(r"(\d+(?:\.\d+)?)\s*(?:requests?|calls?)\s*(?:a|per|each|every)\s*second", t)
        if m and float(m.group(1)) > 0:
            self.api.min_gap = max(self.api.min_gap, 1.1 / float(m.group(1)))
            log.warning("notice handling: slowing down to one request every %.2f s", self.api.min_gap)
        # "booking B1234 must get room 405" / "move the guest in booking B1234"
        if booking_ids and len(rooms) == 1 and re.search(r"give|assign|put|must (?:get|have|stay|be in)|"
                                                         r"needs?|wants?|reserve|keep", t) \
                and not closing:
            for bid in booking_ids:
                self.extra_needs[bid] = merge_needs(self.extra_needs.get(bid, {}), {"prefer_room": rooms[0]})
                self.force_room[bid] = rooms[0]
            log.warning("notice handling: %s should get room %s", booking_ids, rooms[0])
        elif booking_ids and re.search(r"move|relocat|another room|different room|change (?:their|the) room", t):
            for bid in booking_ids:
                self.must_move.add(bid)
            log.warning("notice handling: moving %s", booking_ids)
        if re.search(r"(?:only|just)\s+(?:one|1|a single)\s+cleaner|(?:one|1|a)\s+cleaner\b.{0,40}"
                     r"(?:sick|off|ill|absent|gone home|left|unavailable|not (?:come|coming|available))", t):
            self.cleaners = 1
            log.warning("notice handling: only 1 cleaner now")
        m = re.search(r"(two|three|four|2|3|4)\s+cleaners?\s+(?:are |is )?(?:available|working|on shift|today)", t)
        if m:
            self.cleaners = {"two": 2, "three": 3, "four": 4}.get(m.group(1)) or int(m.group(1))
            log.warning("notice handling: %d cleaners now", self.cleaners)

        if closing and (rooms or floors) and not (booking_ids and len(rooms) == 1 and not re.search(
                r"out of|closed|leak|flood|empty|vacate|unusable|inspect|do not use", t)):
            for r in rooms:
                self.blocked_rooms.add(r)
            if not rooms:
                for f in floors:
                    self.blocked_floors.add(f)
            moving = re.search(r"move|relocat|vacate|evacuat|empty|out of (?:order|service)|closed|unusable|"
                               r"cannot be used|do not use|leak|flood|no (?:power|water)", t)
            if moving:
                def closed(r):
                    return r in self.blocked_rooms or (r // 100) in self.blocked_floors
                # who is really in the room comes from /rooms, not the (possibly stale) report
                for r, info in self.rooms.items():
                    occ = info.get("occupied_by")
                    if closed(r) and occ and self.bookings.get(occ, {}).get("status") == "in_house":
                        self.must_move.add(occ)
                        self.move_for_closure.add(occ)
                for bid, b in self.bookings.items():
                    if b.get("status") == "expected" and b.get("room") and closed(int(b["room"])):
                        b["room"] = None
            # "at 17:04 and stay that way for one hour" / "until 18:00" / "from 14:00 to 16:00":
            # the block ends then. "for the rest of the day" (or no time at all) means it never ends.
            end = None
            clock = r"(\d{1,2}(?::\d{2})?\s*(?:am|pm)?)"
            until = re.search(r"(?:until|till|untill|through)\s+" + clock, t) or \
                re.search(r"(?:from|between)\s+\d{1,2}(?::\d{2})?\s*(?:am|pm)?\s+(?:to|and|-)\s+" + clock, t)
            start = re.search(r"\b(?:at|from)\s+(\d{1,2}:\d{2}\s*(?:am|pm)?)", t)
            span = re.search(r"for\s+(?:the\s+next\s+|about\s+)?(an?|one|two|three|four|\d+)\s*(hours?|minutes?|mins?)", t)
            if "rest of the day" in t or "all day" in t:
                end = None
            elif until:
                end = tmin(until.group(1))
            elif span:
                n = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4}.get(span.group(1))
                n = n if n is not None else int(span.group(1))
                minutes = n * 60 if span.group(2).startswith("h") else n
                end = (tmin(start.group(1)) if start else at) + minutes
            if end is not None and end <= self.now():
                # replaying an old notice after a restart: its window is already over
                for r in rooms:
                    self.blocked_rooms.discard(r)
                for f in floors:
                    self.blocked_floors.discard(f)
                log.warning("notice handling: this notice's time window ended at %s, nothing to do now", fmt(end))
            elif end is not None and end > at:
                for r in rooms:
                    self.unblock_at[r] = end
                if not rooms:
                    for f in floors:
                        self.unblock_floor_at[f] = end
                log.warning("notice handling: rooms %s floors %s go back into use at %s",
                            rooms, [] if rooms else floors, fmt(end))
            log.warning("notice handling: blocked rooms %s floors %s, moving %s",
                        sorted(self.blocked_rooms), sorted(self.blocked_floors), sorted(self.must_move))

    # ---------- live control file

    def read_control(self):
        try:
            with open(CONTROL_FILE, encoding="utf-8") as f:
                c = json.load(f)
        except (OSError, ValueError):
            return
        if c == self.control:
            return
        self.control = c
        log.warning("control.json loaded: %s", c)
        for r in c.get("blocked_rooms", []):
            self.blocked_rooms.add(int(r))
        for r in c.get("unblock_rooms", []):
            self.blocked_rooms.discard(int(r))
        for f in c.get("blocked_floors", []):
            self.blocked_floors.add(int(f))
        for bid in c.get("move", []):
            self.must_move.add(bid)
        for bid, n in (c.get("needs") or {}).items():
            self.extra_needs[bid] = merge_needs(self.extra_needs.get(bid, {}), n)
            self.recheck.add(bid)
        for item in c.get("force_assign", []):
            if item.get("booking_id") in self.bookings:
                self.assign(item["booking_id"], int(item["room"]), moving=True)
        for r in c.get("repair", []):
            self.queue_repair(int(r), self.now() + 60)

    # ---------- main loop

    def tick(self, n):
        self.read_control()
        self.poll_events()
        now = self.now()
        for r, end in list(self.unblock_at.items()):
            if now >= end:
                self.blocked_rooms.discard(r)
                del self.unblock_at[r]
                log.warning("room %s is back in use (notice block ended)", r)
        for f, end in list(self.unblock_floor_at.items()):
            if now >= end:
                self.blocked_floors.discard(f)
                del self.unblock_floor_at[f]
                log.warning("floor %s is back in use (notice block ended)", f)
        for r, eta in list(self.repair_eta.items()):
            if now > eta + 15:                        # never heard repair.finished: assume it's done
                self.broken.discard(r)
                del self.repair_eta[r]
        for bid, deadline in list(self.repair_wanted.items()):
            room = self.room_of(bid)
            if room:
                self.queue_repair(room, deadline)
                del self.repair_wanted[bid]
        if self.unknown_arrivals or time.monotonic() - self.last_report_fetch > 40:
            self.refresh_bookings()
            self.unknown_arrivals = {b for b in self.unknown_arrivals if "room_type" not in self.bookings.get(b, {})}
        self.refresh_rooms()
        self.handle_messages()
        self.plan_assignments()
        self.plan_repairs()
        self.plan_cleaning()
        if n % 15 == 0:
            self.summary()

    def summary(self):
        occ = sum(1 for i in self.rooms.values() if i.get("occupied_by"))
        dirty = sorted(r for r, i in self.rooms.items() if not i.get("clean"))
        waiting = [bid for bid, b in self.bookings.items() if b.get("status") == "in_house" and not b.get("room")]
        log.info("[%s] occupied %d/20, dirty %s, cleaning %s, repair queue %s, guests waiting %s",
                 self.api.hotel_time, occ, dirty, sorted(self.cleaning_until), self.repair_queue, waiting)


def main():
    if not KEY:
        sys.exit("Set HOTEL_KEY in your environment first (the practice or final key).")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")   # guests write in any language
    stamp = time.strftime("%Y%m%d-%H%M%S")
    os.makedirs(os.path.join(HERE, "logs"), exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S",
                        handlers=[logging.StreamHandler(sys.stdout),
                                  logging.FileHandler(os.path.join(HERE, "logs", "run-%s.log" % stamp),
                                                      encoding="utf-8")])
    api = Api(KEY)
    state_file = os.path.join(HERE, "logs", "state-%s.json" % KEY[-6:])
    hotel = Hotel(api, state_file)

    code, st = api.get("/status")
    log.info("status: %s", st)
    if st and st.get("finished"):
        log.info("The day has already finished. Start a new day on the task page first.")
        return
    hotel.refresh_bookings()
    hotel.refresh_rooms()

    n = 0
    while True:
        started = time.monotonic()
        try:
            hotel.tick(n)
        except Exception:
            log.exception("tick failed; carrying on")
        n += 1
        if n % 10 == 0:
            code, st = api.get("/status")
            if st and st.get("finished"):
                log.info("Day finished at %s. Final status: %s", api.hotel_time, st)
                hotel.summary()
                break
        spent = time.monotonic() - started
        time.sleep(max(0.0, 0.8 - spent))


if __name__ == "__main__":
    main()
