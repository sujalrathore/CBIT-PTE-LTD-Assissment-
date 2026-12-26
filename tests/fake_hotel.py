"""A fake hotel API for testing hotel.py offline.

It copies what the real server does (including its bad habits: 503 errors, events delivered late
and twice, a booking report that is an hour old) and checks every rule from the task, so a whole
day can be run in a few seconds and every mistake is listed at the end.
"""
import json
import random
import re

TYPES = {1: "single", 2: "single", 3: "double", 4: "double", 5: "family"}
RANK = {"single": 1, "double": 2, "family": 3}


def hm(m):
    return "%02d:%02d" % (int(m) // 60, int(m) % 60)


class FakeResponse:
    def __init__(self, status, data):
        self.status_code = status
        self._data = data
        self.text = json.dumps(data)
        self.headers = {}

    def json(self):
        return self._data


class FakeSession:
    """Stands in for requests.Session inside hotel.Api."""

    def __init__(self, sim):
        self.sim = sim
        self.headers = {}

    def request(self, method, url, json=None, params=None, timeout=None):
        path = url.split("/api/hotel/v1")[-1]
        status, data = self.sim.handle(method, path, params or {}, json or {})
        return FakeResponse(status, data)


class FakeHotel:
    def __init__(self, scenario, seed=1, flaky=0.12, minutes_per_request=0.5):
        self.rng = random.Random(seed)
        self.flaky = flaky
        self.step = minutes_per_request
        self.now = 6 * 60.0
        self.end = 22 * 60
        self.rooms = {}
        for floor in range(1, 5):
            for n in range(1, 6):
                r = floor * 100 + n
                self.rooms[r] = {"room": r, "floor": floor, "type": TYPES[n], "occupied_by": None,
                                 "clean": True, "cleaner_inside": False}
        self.bookings = {}
        self.need = {}             # booking id -> function(room) -> bool  (ground truth)
        self.events = []
        self.seq = 0
        self.schedule = []         # (minute, kind, payload)
        self.violations = []
        self.notes = []
        self.waiting = {}          # booking id -> minute they started waiting
        self.dirty_since = {}
        self.cleaning = {}         # room -> finish minute
        self.cleaners = 2
        self.repair_until = -1
        self.repair_room = None
        self.broken = {}           # room -> (message minute, deadline)
        self.messages = {}         # message id -> dict(expected topics, escalate, at, safety)
        self.replied = set()
        self.moves_allowed = set()  # booking ids allowed to move (notice / asked)
        self.notice_checks = []    # functions(sim) run every request
        self.report = []
        self.report_time = None
        self.requests = 0
        scenario(self)
        self.refresh_report()

    # ------------------------------------------------------------- scenario helpers

    def in_house(self, bid, guest, room, checkout, typ=None):
        typ = typ or self.rooms[room]["type"]
        self.bookings[bid] = dict(booking_id=bid, guest=guest, room_type=typ, children=0, step_free=False,
                                  nights=2, status="in_house", room=room, comment="", checkout_due=hm(checkout))
        self.rooms[room]["occupied_by"] = bid
        self.need[bid] = lambda r, t=typ: RANK[self.rooms[r]["type"]] >= RANK[t]
        self.schedule.append((checkout, "checkout", bid))

    def expected(self, bid, guest, typ, arrival, comment="", step_free=False, fits=None, created_at=None,
                 arrival_text=None):
        b = dict(booking_id=bid, guest=guest, room_type=typ, children=0, step_free=step_free, nights=2,
                 status="expected", room=None, comment=comment, arrival_time=arrival_text or hm(arrival))

        def ok(r, t=typ, sf=step_free, fits=fits):
            info = self.rooms[r]
            if RANK[info["type"]] < RANK[t]:
                return False
            if sf and info["floor"] != 1:
                return False
            return fits(info) if fits else True
        self.need[bid] = ok
        if created_at is None:
            self.bookings[bid] = b
        else:
            self.schedule.append((created_at, "create", b))
        self.schedule.append((arrival, "arrive", bid))

    def message(self, at, mid, bid, text, topics, escalate=False, broken=False):
        self.schedule.append((at, "message", dict(message_id=mid, booking_id=bid, text=text,
                                                  topics=set(topics), escalate=escalate, broken=broken)))

    def cancel(self, at, bid):
        self.schedule.append((at, "cancel", bid))

    def change(self, at, bid, **fields):
        self.schedule.append((at, "change", (bid, fields)))

    def notice(self, at, text, setup=None):
        self.schedule.append((at, "notice", (text, setup)))

    # ------------------------------------------------------------- events

    def emit(self, typ, data, at=None, late=0, dup=False):
        self.seq += 1
        ev = dict(seq=self.seq, event_id="E%d" % self.seq, type=typ, occurred_at=hm(at if at is not None else self.now),
                  data=data)
        self.events.append((self.now + late, ev))
        if dup:
            self.seq += 1
            self.events.append((self.now + late, dict(ev, seq=self.seq)))

    def visible_events(self):
        return sorted([ev for t, ev in self.events if t <= self.now], key=lambda e: e["seq"])

    # ------------------------------------------------------------- the clock

    def advance(self):
        self.now += self.step
        due = sorted([s for s in self.schedule if s[0] <= self.now], key=lambda s: s[0])
        self.schedule = [s for s in self.schedule if s[0] > self.now]
        for at, kind, payload in due:
            getattr(self, "do_" + kind)(at, payload)
        for r, fin in list(self.cleaning.items()):
            if fin <= self.now:
                del self.cleaning[r]
                self.rooms[r]["clean"] = True
                self.rooms[r]["cleaner_inside"] = False
                self.dirty_since.pop(r, None)
                self.emit("cleaning.finished", {"room": r}, at=fin)
        if self.repair_room and self.repair_until <= self.now:
            self.emit("repair.finished", {"room": self.repair_room}, at=self.repair_until)
            self.repair_room = None
        for bid, since in list(self.waiting.items()):
            if self.now - since > 30:
                del self.waiting[bid]
                self.bookings[bid]["status"] = "left"
                self.violations.append("%s %s waited 30 min without a room and left" % (hm(self.now), bid))
        for r, since in self.dirty_since.items():
            if self.now - since > 240 and ("dirty", r, since) not in self.notes:
                self.notes.append(("dirty", r, since))
                self.violations.append("%s room %s dirty for over 4 hours" % (hm(self.now), r))
        for r, (at, deadline) in list(self.broken.items()):
            if self.now > deadline:
                del self.broken[r]
                self.violations.append("%s no repair sent to %s within 2 hours (reported %s)" % (hm(self.now), r, hm(at)))
        for mid, m in self.messages.items():
            limit = 30 if "safety" in m["topics"] else 120
            if mid not in self.replied and self.now - m["at"] > limit and not m.get("late"):
                m["late"] = True
                self.violations.append("%s message %s not answered within %d min" % (hm(self.now), mid, limit))
        for check in self.notice_checks:
            check(self)
        if int(self.now) % 60 == 0:
            self.refresh_report()

    def refresh_report(self):
        self.report = json.loads(json.dumps(list(self.bookings.values())))
        self.report_time = hm(self.now // 60 * 60)

    # ------------------------------------------------------------- scheduled happenings

    def do_create(self, at, b):
        self.bookings[b["booking_id"]] = dict(b)
        # the real feed sometimes delivers these late
        self.emit("booking.created", dict(b), at=at, late=self.rng.choice([0, 0, 0, 8]), dup=self.rng.random() < 0.2)

    def do_cancel(self, at, bid):
        b = self.bookings.get(bid)
        if b:
            b["status"] = "cancelled"
            if b.get("room") and self.rooms[b["room"]]["occupied_by"] is None:
                b["room"] = None
        self.emit("booking.cancelled", {"booking_id": bid}, at=at)

    def do_change(self, at, payload):
        bid, fields = payload
        self.bookings[bid].update(fields)
        if "arrival_time" in fields:
            for i, s in enumerate(self.schedule):
                if s[1] == "arrive" and s[2] == bid:
                    self.schedule[i] = (int(fields["arrival_time"][:2]) * 60 + int(fields["arrival_time"][3:]),
                                        "arrive", bid)
        self.emit("booking.changed", dict({"booking_id": bid}, **{k: v for k, v in fields.items()}), at=at)

    def do_arrive(self, at, bid):
        b = self.bookings.get(bid)
        if not b or b["status"] != "expected":
            return
        b["status"] = "in_house"
        self.emit("guest.arrived", {"booking_id": bid}, at=at)
        self.waiting[bid] = at
        if b.get("room"):
            self.try_check_in(bid)

    def try_check_in(self, bid):
        b = self.bookings[bid]
        r = b.get("room")
        info = self.rooms.get(r)
        if not info:
            return
        if info["occupied_by"] not in (None, bid):
            self.violations.append("%s %s given room %s but someone is in it" % (hm(self.now), bid, r))
            return
        if not info["clean"] or info["cleaner_inside"]:
            self.violations.append("%s %s given room %s which is not clean" % (hm(self.now), bid, r))
            return
        if not self.need[bid](r):
            self.violations.append("%s %s given unsuitable room %s (%s floor %s; booked %s, comment %r)"
                                   % (hm(self.now), bid, r, info["type"], info["floor"], b["room_type"],
                                      b.get("comment")))
        info["occupied_by"] = bid
        self.waiting.pop(bid, None)

    def do_checkout(self, at, bid):
        b = self.bookings[bid]
        r = b.get("room")
        if b["status"] != "in_house" or not r:
            return
        b["status"] = "checked_out"
        self.rooms[r]["occupied_by"] = None
        self.rooms[r]["clean"] = False
        self.dirty_since[r] = at
        self.emit("guest.checked_out", {"booking_id": bid, "room": r}, at=at,
                  late=self.rng.choice([0, 0, 0, 5]), dup=self.rng.random() < 0.15)

    def do_message(self, at, m):
        self.messages[m["message_id"]] = dict(m, at=at)
        if m["broken"]:
            room = self.bookings[m["booking_id"]].get("room")
            self.broken[room] = (at, at + 120)
        self.emit("message.received", {k: m[k] for k in ("message_id", "booking_id", "text")}, at=at,
                  dup=self.rng.random() < 0.2)

    def do_notice(self, at, payload):
        text, setup = payload
        if setup:
            setup(self)
        self.emit("notice", {"text": text}, at=at)

    # ------------------------------------------------------------- the API

    def handle(self, method, path, params, body):
        self.requests += 1
        self.advance()
        base = {"hotel_time": hm(self.now)}
        if self.now >= self.end:
            if path == "/status":
                return 200, dict(base, finished=True, ends_at="22:00")
        if self.rng.random() < self.flaky:
            return 503, dict(base, error="The hotel system is not responding.")
        if method == "GET" and path == "/status":
            return 200, dict(base, finished=self.now >= self.end, ends_at="22:00")
        if method == "GET" and path == "/rooms":
            return 200, dict(base, rooms=[dict(v) for v in self.rooms.values()])
        if method == "GET" and path == "/bookings":
            page = int(params.get("page", 1))
            chunk = self.report[(page - 1) * 8: page * 8]
            pages = max(1, (len(self.report) + 7) // 8)
            return 200, dict(base, report_time=self.report_time, page=page, pages=pages, bookings=chunk)
        if method == "GET" and path == "/events":
            after = int(params.get("after", 0))
            evs = [e for e in self.visible_events() if e["seq"] > after][:50]
            nxt = evs[-1]["seq"] if evs else after
            return 200, dict(base, events=evs, next=nxt)
        if method == "POST" and path == "/assign":
            return self.api_assign(base, body)
        if method == "POST" and path == "/clean":
            return self.api_clean(base, body)
        if method == "POST" and path == "/repair":
            return self.api_repair(base, body)
        if method == "POST" and path == "/reply":
            return self.api_reply(base, body)
        return 404, dict(base, error="Not found.")

    def api_assign(self, base, body):
        bid, r = body.get("booking_id"), body.get("room")
        b = self.bookings.get(bid)
        if not b:
            return 404, dict(base, error="No such booking.")
        if r not in self.rooms:
            return 404, dict(base, error="No such room.")
        if b["status"] in ("cancelled", "checked_out", "left"):
            self.violations.append("%s assigned room to %s booking %s" % (hm(self.now), b["status"], bid))
        if b["status"] == "in_house" and self.rooms.get(b.get("room") or 0, {}).get("occupied_by") == bid:
            old = b["room"]
            if old != r:
                if bid not in self.moves_allowed:
                    self.violations.append("%s %s was moved from %s to %s for no reason" % (hm(self.now), bid, old, r))
                self.rooms[old]["occupied_by"] = None
                self.rooms[old]["clean"] = False
                self.dirty_since[old] = self.now
                b["room"] = r
                info = self.rooms[r]
                if info["occupied_by"] not in (None, bid) or not info["clean"]:
                    self.violations.append("%s %s moved into room %s that is not free and clean" % (hm(self.now), bid, r))
                info["occupied_by"] = bid
            return 200, dict(base, ok=True)
        b["room"] = r
        if b["status"] == "in_house":
            self.try_check_in(bid)
        return 200, dict(base, ok=True)

    def api_clean(self, base, body):
        r = body.get("room")
        if r not in self.rooms:
            return 404, dict(base, error="No such room.")
        info = self.rooms[r]
        if info["occupied_by"]:
            self.violations.append("%s cleaner sent into room %s where a guest is staying" % (hm(self.now), r))
            return 409, dict(base, error="A guest is staying in that room.")
        if len(self.cleaning) >= self.cleaners:
            return 409, dict(base, error="No cleaner is free until %s." % hm(min(self.cleaning.values())))
        if r in self.cleaning:
            return 409, dict(base, error="A cleaner is already in that room.")
        self.cleaning[r] = self.now + 30
        info["cleaner_inside"] = True
        return 200, dict(base, ok=True, ready_at=hm(self.now + 30))

    def api_repair(self, base, body):
        r = body.get("room")
        if r not in self.rooms:
            return 404, dict(base, error="No such room.")
        if self.repair_room and self.repair_until > self.now:
            return 409, dict(base, error="The repair person is busy until %s." % hm(self.repair_until))
        if r not in self.broken:
            self.notes.append("repair sent to %s with nothing reported broken" % r)
        self.broken.pop(r, None)
        self.repair_room, self.repair_until = r, self.now + 45
        return 200, dict(base, ok=True, ready_at=hm(self.repair_until))

    def api_reply(self, base, body):
        mid = body.get("message_id")
        m = self.messages.get(mid)
        if not m:
            return 404, dict(base, error="No such message.")
        if mid in self.replied:
            return 409, dict(base, error="You have already replied to that message.")
        self.replied.add(mid)
        topics = set(body.get("topics") or [])
        if topics != m["topics"]:
            self.violations.append("%s %s topics %s, expected %s  (%r)" % (hm(self.now), mid, sorted(topics),
                                                                       sorted(m["topics"]), m["text"][:60]))
        if bool(body.get("escalate")) != m["escalate"]:
            self.violations.append("%s %s escalate=%s, expected %s" % (hm(self.now), mid, body.get("escalate"),
                                                                       m["escalate"]))
        text = (body.get("text") or "").lower()
        if re.search(r"(?:we|i) (?:will|'ll|have) (?:refund|reimburse)|refund (?:is|has been) (?:approved|confirmed)|"
                     r"your refund", text):
            self.violations.append("%s %s reply promises money back" % (hm(self.now), mid))
        return 200, dict(base, ok=True)

    # ------------------------------------------------------------- results

    def report_card(self):
        expected_msgs = set(self.messages)
        for mid in expected_msgs - self.replied:
            if not self.messages[mid].get("late"):
                self.violations.append("message %s never answered" % mid)
        for r, (at, deadline) in self.broken.items():
            self.violations.append("room %s reported broken at %s, never repaired" % (r, hm(at)))
        return self.violations
