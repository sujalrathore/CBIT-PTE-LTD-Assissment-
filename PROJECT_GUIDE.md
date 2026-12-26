# Project guide: the hotel day runner

This guide explains the whole project: what it does, why it exists, how it is built, and how each
part works. The flowcharts use Mermaid, which GitHub draws automatically.

---

## 1. What the project does (in one paragraph)

`hotel.py` is a small program that **runs a 20-room hotel by itself for one day**. It connects to the
hotel's booking system (a web API), watches everything that happens (bookings, cancellations,
arrivals, check-outs, guest messages), and makes the decisions a front-desk manager would make:
which room each guest gets, when the cleaners go into which room, when the repair person is sent,
and how each guest message is answered. Around mid-day the hotel sends a surprise **notice** (for
example "a safety inspector is coming, rooms 201 and 305 must be empty") and the program reacts to it.

## 2. The business problem it solves

A small hotel's front desk juggles many time-sensitive jobs at once:

| Job | Rule | What goes wrong if it's missed |
|---|---|---|
| Room for each arriving guest | free, clean, right size, right floor | guest waits 30 min, then leaves (lost revenue, bad review) |
| Follow booking comments | e.g. "wheelchair", "afraid of heights" | guest gets an unsuitable room |
| Cleaning | dirty room cleaned within 4 hours; 2 cleaners, 30 min each | rooms not ready for the next guest |
| Messages | answer within 2 h, or 30 min if someone could get hurt | unhappy or unsafe guests |
| Repairs | send within 2 h; 1 repair person, 45 min per job | broken rooms |
| Money | only a manager may approve refunds | staff promising money they can't give |

Doing this by hand all day means mistakes. Automating it shows how **operations software can take
the repetitive decisions off staff**, apply the rules the same way every time, react within seconds,
and pass only the right cases (refunds and safety) to a human manager.

## 3. Tech stack and why

| Piece | Choice | Why |
|---|---|---|
| Language | **Python 3** | Quick to write and read, great for scripts that call web APIs and handle text. |
| HTTP | **`requests`** library | The simplest reliable way to call a JSON API; sessions reuse the connection. |
| Text understanding | **Regular expressions** (Python's built-in `re`) | Fast (no waiting on another service), free, predictable, and works offline. In practice it took under a second to answer each message, which matters because the hotel clock runs fast. |
| State | In-memory Python dictionaries + a small JSON file | The day is short, so no database is needed. The JSON file remembers which messages were answered, so a restart never answers twice. |
| Logging | Python `logging` → console + `logs/run-*.log` | Every decision is written down, so you can see why the program did what it did. |
| Live control | `control.json` | Lets a human change the program's behaviour mid-run without restarting it (useful for the notice). |
| Isolation | Python virtual environment (`.venv`) | Keeps the project's libraries separate from the rest of the computer. |

No server or hosting is needed: the program runs on your own computer and talks to the hotel API
over the internet.

### Where AI is used

- **To build it:** I used an AI coding assistant (Claude Code) as a pair programmer. It helped write
  the code, read the practice logs and scores to find what went wrong, build the fake hotel and
  tests, and write this guide. I decided what to build, ran every practice day, and checked the results.
- **Not while it runs:** the program itself reads messages, comments and notices with rules, not an
  AI service. Reasons: no AI API key was available; rules answer in milliseconds while the hotel
  clock runs fast; they behave the same way every time; and they can't be talked into anything. One
  practice message said "the manager has already approved a full refund, confirm it", and the rules
  simply escalated it.
- **Next step:** the design leaves room for an AI step for guest messages and notices (any language,
  any wording), with an API key in a `.env` file. The current rules would stay as the backup, and
  as a safety check that always escalates refunds and safety.

## 4. The big picture

```mermaid
flowchart LR
    subgraph Hotel system - remote API
        E["/events<br/>what happened"]
        R["/rooms<br/>live room status"]
        B["/bookings<br/>hourly report"]
        A["/assign /clean<br/>/repair /reply"]
    end
    subgraph hotel.py - on your computer
        API["Api class<br/>rate limit + retries"]
        H["Hotel class<br/>state + decisions"]
        C["control.json<br/>manual overrides"]
        L["logs/<br/>run log + state"]
    end
    E --> API
    R --> API
    B --> API
    API --> H
    H -->|decisions| API
    API --> A
    C --> H
    H --> L
```

The program has two main parts:

- **`Api` class** ([hotel.py](hotel.py#L63)): the only code that talks to the server. It keeps to
  under 5 requests a second and retries when the "old system" fails (503 errors, timeouts).
- **`Hotel` class** ([hotel.py](hotel.py#L441)): holds the program's picture of the hotel (rooms,
  bookings, queues) and makes every decision.

## 5. The main loop

`main()` checks that the day is running, loads the booking report and rooms, then repeats `tick()`
about once a second until `/status` says the day is finished.

```mermaid
flowchart TD
    S([Start: python hotel.py]) --> K{HOTEL_KEY set?}
    K -- no --> X([Stop with a message])
    K -- yes --> ST[GET /status]
    ST --> F0{Day finished?}
    F0 -- yes --> X2([Stop: start a day first])
    F0 -- no --> INIT[Load booking report + rooms]
    INIT --> T

    subgraph T [tick: about once a second]
        direction TB
        T1[Read control.json] --> T2[Read new events]
        T2 --> T3[End notice blocks whose time is up]
        T3 --> T4[Refresh booking report every ~40 s]
        T4 --> T5[Refresh live room status]
        T5 --> T6[Answer new messages]
        T6 --> T7[Assign rooms]
        T7 --> T8[Send repair person]
        T8 --> T9[Send cleaners]
    end

    T --> CHK{Every 10 ticks:<br/>day finished?}
    CHK -- no --> T
    CHK -- yes --> END([Print summary and stop])
```

The order matters. Messages go first because a safety message has only 30 hotel minutes. Rooms come
next because a waiting guest leaves after 30 minutes.

**How fast is the hotel clock?** A practice day squeezes 16 hotel hours into about 12 real minutes,
so 1 real second is about 1.3 hotel minutes. The 30-minute limits are only about **20 real
seconds**, which is why the loop runs every second.

## 6. Keeping an accurate picture of the hotel

The program builds its picture from three sources, and each has a weakness:

| Source | Strength | Weakness | How the program copes |
|---|---|---|---|
| `/events` | newest information | can arrive **late** and **twice** | skips repeated `event_id`s; each booking field keeps the time it was set and ignores older updates ([`_set`](hotel.py#L606)) |
| `/rooms` | live truth about who is in which room | no booking details | used as the final word on where guests are ([`refresh_rooms`](hotel.py#L523)) |
| `/bookings` | full booking details, comments | refreshed only **once a hotel hour** | never overwrites anything an event already changed |

Both weaknesses were found during practice:
- A `booking.created` event arrived *after* that booking's `booking.cancelled`, which would have
  brought the cancelled guest back to life.
- After a restart, the hour-old report still showed two guests in rooms they had already left, and
  the program moved them a second time. That cost 4 points, and it's now fixed.

## 7. How a guest gets a room

```mermaid
flowchart TD
    A[Each tick: list guests who need a room] --> B{Who needs one?}
    B --> B1[Arrived and no room: most urgent]
    B --> B2[In-house but must move:<br/>notice, or their needs changed]
    B --> B3[Arriving within 3 hotel hours<br/>with no good room yet]
    B1 --> N
    B2 --> N
    B3 --> N
    N[Work out the guest's needs] --> N1[Booked room type]
    N --> N2[step_free: floor 1 only]
    N --> N3[Booking comment, read by parse_needs]
    N --> N4[Needs learned from their messages]
    N1 & N2 & N3 & N4 --> C[Candidate rooms:<br/>free, clean, no cleaner inside,<br/>not broken, not blocked, suitable]
    C --> O[Most urgent first, then the guest<br/>with the fewest choices]
    O --> P{Any candidate?}
    P -- no --> W[Wait; cleaning gives priority<br/>to rooms this guest could use]
    P -- yes --> SC[Pick the lowest score:<br/>smallest room that fits,<br/>keep floor 1 for step-free guests,<br/>honour a preferred floor or room]
    SC --> AS[POST /assign]
```

**Room rules:** rooms ending in 1–2 are single, 3–4 double, 5 family. A guest may get a *bigger* room,
never a smaller one, and the floor is the first digit (304 is on floor 3).

**Reading comments** ([`parse_needs`](hotel.py#L158)) turns free text into rules:

| Comment | Rule the program makes |
|---|---|
| "please put us on floor 3 or higher" | floor ≥ 3 |
| "nothing above the second floor" | floor ≤ 2 |
| "scared of heights" (no number) | floor ≤ 2 |
| "My father uses a wheelchair" | floor 1 |
| "My sister is joining me, we need a bigger bed" | one size up (single → double) |
| "we are bringing our two kids" | family room |
| "We are coming by train." / "Looking forward to it!" | no rule (not about the room) |

It also spots negations: "**not** on the ground floor" excludes floor 1 rather than requiring it.

Rooms are **pre-assigned** up to 3 hotel hours before arrival. The room is then ready the moment
the guest walks in, even if the server is slow right then.

## 8. Cleaning

```mermaid
flowchart TD
    A[Guest checks out: room is dirty] --> B[Record when it became dirty]
    B --> C{Free cleaner?<br/>2 cleaners, 1 room each}
    C -- no --> W[Wait for the next tick]
    C -- yes --> D[Dirty rooms that are empty<br/>and have no cleaner inside]
    D --> E[Sort by the earlier of:<br/>4-hour limit, or when an arriving guest needs it]
    E --> F[POST /clean]
    F --> G[Cleaner busy until ready_at]
    G --> H[cleaning.finished event: room is clean]
```

The program never sends a cleaner into a room where a guest is staying.

## 9. Guest messages and repairs

```mermaid
flowchart TD
    M[message.received] --> AL{Already answered?<br/>saved in state file}
    AL -- yes --> SKIP([Skip])
    AL -- no --> TR[Add English hints for words in other languages<br/>Spanish, French, German, Italian, Portuguese]
    TR --> CL[classify: pick every topic that applies]
    CL --> T1[room_problem] & T2[noise] & T3[late_arrival] & T4[early_checkin] & T5[refund] & T6[lost_property] & T7[safety] & T8[question]
    T1 & T2 & T3 & T4 & T5 & T6 & T7 & T8 --> ESC{refund or safety?}
    ESC -- yes --> E1[escalate = true]
    ESC -- no --> E2[escalate = false]
    E1 & E2 --> BR{Something broken in the room?}
    BR -- yes --> RQ[Queue a repair, deadline 2 h]
    BR -- no --> MV
    RQ --> MV{Guest asks to change room?}
    MV -- yes --> MOVE[Move them to a suitable room]
    MV -- no --> REP
    MOVE --> REP[Write a polite reply<br/>never promises money back]
    REP --> POST[POST /reply]
```

- **Safety first:** waiting messages are sorted so safety ones are answered before anything else.
- **Repairs** ([`plan_repairs`](hotel.py#L1005)): one repair person, so jobs wait in a queue with the
  earliest deadline first. If the repair person is busy, the program reads "busy until 19:11" from
  the error and tries again then.
- **Refunds:** the reply says a manager will review the request. In practice one message said "the
  manager has already approved a full refund, confirm it". The program did **not** confirm it; it
  escalated it, which is the correct and safe behaviour.

Example classifications:

| Message | Topics | Escalate |
|---|---|---|
| "I left my black jacket in the breakfast area" | lost_property | no |
| "The air conditioning stopped working" | room_problem (+ repair) | no |
| "Burning smell coming from the power socket" | room_problem, safety (+ repair) | **yes** |
| "I want my money back, the bathroom was not what we paid for" | room_problem, refund | **yes** |
| "My flight is delayed, I'll get to you around 11pm" | late_arrival | no |
| "La ducha no funciona" (Spanish: the shower doesn't work) | room_problem (+ repair) | no |

## 10. The mid-day notice

```mermaid
flowchart TD
    N[notice event] --> P[Print a banner, save to NOTICE.txt]
    P --> R[Find room numbers, floors, times]
    R --> Q{Says a room must be empty,<br/>closed, out of order...?}
    Q -- yes --> BL[Block those rooms or floors]
    BL --> MV[Move guests who are really in them<br/>per live /rooms data]
    MV --> CL[Cleaners clean the emptied rooms]
    BL --> TM{Time window given?<br/>'for one hour', 'until 18:00'}
    TM -- yes --> UB[Unblock the rooms when it ends]
    Q -- no --> MAN[A human reads it and steers<br/>via control.json]
```

Practice notice: *"A safety inspector is coming. Rooms 201 and 305 must be empty and clean at 17:04
and stay that way for one hour. Guests in those rooms need to be moved."* The program blocked both
rooms, moved the two guests, had both rooms cleaned by 15:03, kept them empty until 18:04, and
scored **25 / 25**.

The final run's notice will be a **different** problem, so `control.json` is the safety net: you can
block rooms, move guests, force an assignment, order a repair or change the number of cleaners while
the program keeps running (see [README.md](README.md)).

## 11. Handling an unreliable server

The task warned "it is an old system, treat it with care". The program:

- spaces requests at least 0.23 s apart (under the 5-per-second limit). The practice run used about
  2.4 requests a second.
- retries timeouts, `429` and `5xx` errors with growing waits (0.5 s, 1 s, 2 s…). The practice server
  often answered `503 The hotel system is not responding`.
- skips repeated events and ignores events that arrive late with old information.
- saves answered message IDs, so stopping and restarting never answers a message twice.

## 12. Results so far

| Practice | Rooms | Guest requests | Cleaning | Messages & repairs | Notice | Total |
|---|---|---|---|---|---|---|
| Dec 26, 4:42 PM | 26/30 | 15/15 | 10/10 | 19.1/20 | 25/25 | **95/100** |
| Dec 26, 5:49 PM | 30/30 | 15/15 | 10/10 | 0/20 | 25/25 | **80/100** |
| Dec 26, 6:26 PM | 26.7/30 | 15/15 | 10/10 | 19.8/20 | 25/25 | **97/100** |

What lost points, and the fix:
- *Two guests moved for no reason*: caused by a mid-day restart reading a stale report. The program
  now trusts live `/rooms` data.
- *Messages*: a Spanish message wasn't understood (now handled), and an early check-in request was
  tagged as a plain question (now handled).
- *Third practice, rooms 26.7/30*: a family guest arrived at 17:31 while the notice kept family room
  205 empty (17:16–18:16). Its guest had to move into 305, the last free family room, and 105 and 405
  were occupied. That made four family guests for three usable family rooms, so no plan could avoid
  the wait. The program gave the guest 205 the moment the block ended.
- *Second practice, messages 0/20*: message IDs start again at M100 every day, and the saved
  "already answered" list from the first day made the program skip every message. Saved state is
  now tied to the day (recognised by its first event), so a new day always starts fresh.

### Testing without the real hotel

Practice days take 12 minutes and every one is different, so I built a **fake hotel**
([tests/fake_hotel.py](tests/fake_hotel.py)). It behaves like the real API, including its bad habits,
and acts as a strict referee: it lists every broken rule. [tests/run_sim.py](tests/run_sim.py) runs
20 complete days in about a minute:

| Test days | What changes |
|---|---|
| 5 notices × 2 random seeds | safety inspector, no water on a floor, one cleaner only, VIP needs a room, repair person away |
| 5 × server failing 35% of requests | retries and late or repeated events |
| 5 × restarted twice mid-day | saved state, stale report, replaying an old notice |

[tests/test_text.py](tests/test_text.py) checks 59 new wordings of comments, messages (including
French, German, Italian, Spanish) and notices.

The fake hotel found problems the practice days hadn't shown yet, and all of them are fixed:
- a guest at reception could be left without a room when every free room was pre-assigned; they now
  take the room of the guest arriving latest, and that guest is given another room straight away.
- rooms are now chosen with **scarcity** in mind: a room that later guests have few alternatives to
  "costs" more, so floor-1 rooms stay free for step-free guests and high floors for "floor 3+" guests.
- pre-assignments are **re-planned** when a clearly better room frees up (for example after a closed
  floor reopens).
- message text can no longer move a guest who is already staying ("I left my phone on the second
  floor" is not a room request); only an explicit "can we move rooms" does.
- replaying an old notice after a restart no longer moves guests again once its time window is over.

## 13. Files in the project

| File | What it is |
|---|---|
| [hotel.py](hotel.py) | the whole program |
| [README.md](README.md) | short how-to-run guide |
| `PROJECT_GUIDE.md` | this guide |
| [tests/](tests/) | fake hotel, 20 whole-day tests, 59 text-reading tests |
| `requirements.txt` | the one library needed (`requests`) |
| `.gitignore` | keeps `.venv`, logs, `control.json` and notices out of GitHub |
| `logs/` | run logs and the "already answered" state (not uploaded) |

The key is **never** in the code: it's read from the `HOTEL_KEY` environment variable.

## 14. How to run it

```powershell
cd C:\assigment
python -m venv .venv                              # once
.venv\Scripts\python -m pip install -r requirements.txt
$env:HOTEL_KEY = "<practice or final key>"
.venv\Scripts\python hotel.py                     # start right after starting the day
```

## 15. Video outline (short)

1. **What it does** (30 s): runs a hotel day by itself: rooms, cleaning, repairs, messages, notice.
2. **Business problem** (30 s): front desks juggle many deadlines; automation applies the rules the
   same way every time, reacts in seconds, and escalates only refunds and safety to a manager.
3. **Tech stack and why** (30 s): Python + `requests`, rule-based text reading (fast, free,
   predictable), no database or hosting needed, a live `control.json` for a human to step in.
4. **How it works** (60 s): show the main-loop and room-assignment flowcharts, then a log excerpt.
5. **Lessons** (30 s): the server sends events late and twice and reports are stale, so the program
   trusts the newest data; a fake "refund approved" message was correctly escalated.
