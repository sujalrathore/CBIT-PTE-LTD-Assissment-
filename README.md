# Hotel day runner

A small Python program that runs a pretend 20-room hotel for one day through the hotel system's API.
It gives arriving guests a suitable room, reads booking comments, keeps rooms clean, answers guest
messages, sends the repair person, and reacts to the mid-day notice.

## Run it

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
$env:HOTEL_KEY = "<your practice or final key>"   # never commit the key
.venv\Scripts\python hotel.py
```

Start the day on the task page first, then start the program straight away. Logs go to `logs/`.

## How it works

Every ~1 second the program:

1. **Reads new events** (`/events?after=N`, deduplicated by `event_id`) and updates its own picture of
   the hotel. The booking report is only refreshed hourly, so events always win over the report.
2. **Answers messages** right away, safety first. Topics come from keyword rules; `escalate` is true
   only for `refund` or `safety`. Replies never promise money back. Broken things queue a repair.
3. **Assigns rooms** to guests who have arrived, and pre-assigns rooms to guests arriving within 3 hotel
   hours. A room must be free, clean, big enough, on floor 1 for `step_free` guests, and match the
   guest's comment (e.g. "floor 3 or higher", "nothing above the second floor", "sister is joining,
   need a bigger bed"). The guest with the fewest choices goes first, and it picks the smallest room
   that fits, so big and floor-1 rooms stay free for guests who need them.
4. **Sends repairs** (one repair person, 45 min per job), the earliest deadline first.
5. **Sends cleaners** (2 cleaners, 30 min per room) only into empty dirty rooms. Rooms a soon-arriving
   guest needs, or rooms close to the 4-hour limit, go first.

The API is treated with care: at most ~4 requests a second, and retries with back-off on timeouts,
429 and 5xx responses.

## Tests

```powershell
.venv\Scripts\python tests\test_text.py   # 59 comments, messages and notices it must read correctly
.venv\Scripts\python tests\run_sim.py     # 20 whole days against a fake hotel (tests/fake_hotel.py)
```

The fake hotel copies the real server's habits (503 errors, late and repeated events, an hour-old
report) and checks every rule: rooms free, clean and suitable on arrival, no guest waiting 30 minutes,
no moves without a reason, cleaning within 4 hours, no cleaner in an occupied room, replies on time
with the right topics and escalation, repairs within 2 hours, and the notice. Days are run with five
different notices, a server that fails 35% of the time, and restarts in the middle of the day.

## The notice

Notices are printed in a banner and saved to `NOTICE.txt`. The program blocks rooms or floors it reads
as out of service and moves guests out of them. For anything else you can steer it live, with no
restart, by writing `control.json`:

```json
{
  "blocked_rooms": [203],
  "blocked_floors": [2],
  "move": ["B1234"],
  "force_assign": [{"booking_id": "B1234", "room": 305}],
  "repair": [204],
  "cleaners": 1,
  "needs": {"B1234": {"floor1": true}}
}
```
