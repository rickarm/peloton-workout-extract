# Peloton schedule: add, list, move and remove classes from the command line

Status: design, awaiting owner approval
Date: 2026-12-03

## Intent

An agent that plans the owner's training week (the workout bot that already
runs this pipeline, and Claude sessions) should be able to put specific
Peloton classes on the owner's Peloton schedule
(`members.onepeloton.com/schedule/yourschedule`) at specific times, check what
is there, move a class to a new time, and take one off. The input is one
class (id or class URL) and one date-time. The owner then sees the planned
rides on the bike and in the app, with no manual clicking.

This is the write-side companion to `peloton-class-resolve.sh`: resolve lets
an agent preview a class plan, schedule lets it commit the plan to a time.

## Goals

- One CLI, `peloton-schedule.sh`, with subcommands `add`, `list`, `move`,
  `remove`, usable by any agent that can run a shell command.
- Machine-readable output (JSON on stdout) and distinct exit codes, so an
  agent can tell "done", "Peloton refused", "login needed" and "bad input"
  apart without parsing prose.
- Every write is verified by reading the schedule back.
- Safe by default: `--dry-run` on every write, and `add` refuses to create
  a duplicate of a class already scheduled at the same time.
- Reuse the existing auth/session cache; no new secrets, no new credential
  path.

## Non-goals

- Choosing which classes to ride. That is the planning agent's job; this tool
  only executes a decision.
- Google Calendar events, Airtable rows, or task-manager to-dos. The planning
  agent can do those with its own tools if it wants.
- Live (studio) classes and friend invites. Peloton exposes separate
  mutations for those (`AddLiveClassToSchedule`, invite queries); out of scope
  for v1.
- Bulk "schedule my whole week from a file" mode. An agent can loop over
  `add`. Revisit if it proves clumsy.

## Anti-goals (would make this a failure even if it works)

- Silently scheduling the wrong class or the wrong time, e.g. a timezone
  slip that puts a 07:00 Pacific ride at 07:00 UTC. Every result echoes the
  class title and the time in the owner's zone so a mismatch is visible.
- Duplicates piling up on the schedule because an agent retried.
- Personal data in this public repository (no owner name, timezone defaults
  beyond what already exists in code, schedule contents, or ids in tests).

## Constraints (verified 2026-12-03 against the live members web app)

- **Mechanism.** The members web app's "Add To Schedule" button calls a
  GraphQL gateway, not the REST API:
  `POST https://gql-graphql-gateway.prod.k8s.onepeloton.com/graphql`, with
  `Authorization: Bearer <token>` (the same Auth0 access token
  `peloton_api.extract_access_token()` already reads from
  `storage_state.json`) and `Peloton-Platform: web`. A read-only
  `UserScheduledClasses` query with the cached token succeeded and returned
  the account's real scheduled classes.
- **Operations the web app uses** (names and shapes from its bundle):
  - `query UserScheduledClasses($id: ID!, $startTime: DateTime!, $endTime: DateTime!)`
    → `user(id).scheduledClasses(input: {startTime, endTime}).scheduledClasses[]`
  - `mutation AddClassToSchedule($id: ID!, $startTime: DateTime!)`
    → `addClassToSchedule(scheduledClassInput: {id, scheduledStartTime})`
  - `mutation RescheduleClass($id: ID!, $startTime: DateTime!)`
    → `rescheduleClass(rescheduleClassInput: {id, scheduledStartTime})`
  - `mutation RemoveClassFromSchedule($id: String!)`
    → `removeClassFromSchedule(scheduledClassId)`
  - `query ScheduledClass($id: String!)` (single item)
  - Error union members on the mutations: `ScheduledClassDoesNotExistError`,
    `CannotScheduleClassError` (each with `code`, `message`).
  The exact selection sets are in the web app bundle; the builder should copy
  them (trimmed to the fields we use) rather than invent them.
- **Response shape (verified read-only, 2026-12-03).** `user(id:)` takes the
  `/api/me` user id. Each item in `scheduledClasses[]` carries:
  `id` (scheduled-class id, base64 string), `isScheduled` (bool), `pelotonId`,
  `scheduleSource` (`"USER"` for self-scheduled), `scheduledStartTime` and
  `scheduledEndTime` (ISO UTC with milliseconds, e.g.
  `2026-12-03T23:05:00.000Z`), and `pelotonClass` with `id`, `classId`,
  `title`, `fitnessDiscipline {slug, displayName}`, `instructor {name}`,
  `airTime`. Duration = end minus start.
- **Two kinds of id, both base64 JSON (python `json.dumps` default spacing):**
  - `pelotonClass.id` (the class's GraphQL id) decodes to
    `{"home_peloton_id": null, "ride_id": <32-hex>, "studio_peloton_id": null, "type": "on_demand"}`.
  - `pelotonClass.classId` is the plain 32-hex ride id, equal to that
    `ride_id` and to the REST `ride/<id>` id.
  - The scheduled-class `id` decodes to
    `{"home_peloton_id": <str>, "ride_id": <32-hex>, "scheduled_start_time": <epoch int>, "studio_peloton_id": null, "type": "event"}`.
    `home_peloton_id` is NOT the user id (it matches the item's `pelotonId`).
  Most likely `AddClassToSchedule.$id` wants the encoded `pelotonClass.id`
  form, built from the ride id; the spike confirms which form is accepted.
  Dedupe and read-back match on `classId` + `scheduledStartTime`, never on
  the opaque ids. Treat ids as opaque for API calls.
- **Two-week window.** The class page says "Choose a date and time in the
  next two weeks to take this class." Expect `CannotScheduleClassError` past
  that; validate locally first so the error is clear and costs no request.
  Whether the window is exactly 14 x 24h or "through the 14th day" is to be
  confirmed in the spike.
- **Private API.** None of this is documented by Peloton and it can change
  without notice. The read-back verification is the tripwire.
- **Session.** Token TTL is 48h. Follow the existing pattern in
  `peloton_workout_ids.get_token()`: reuse a fresh cached token, launch the
  browser login only when needed, `--refresh-session` / `--headed` flags.
- **Runtime.** Same as the other wrappers: `uv run --project "$SCRIPT_DIR"`,
  credentials only from the caller's environment (the workout bot runs it as
  `bin/oprun <path>/peloton-schedule.sh ...` in sync-peloton-airtable).
  Mac mini only, like the rest of this repo.

## Approaches considered

1. **Call the GraphQL gateway directly (chosen by the owner).** Same calls the
   web button makes, reusing the cached token. About a second per call, easy
   to verify, easy to test with mocked responses. Risk: Peloton changes the
   private schema; mitigated by read-back verification and clear errors.
2. **Drive the class page in Playwright and click "Add To Schedule".** Closer
   to what a human does, but ~10 s per class, a date/time picker to automate,
   and it breaks whenever the page layout changes (the selectors file already
   needs upkeep). No better at detecting failure than approach 1.
3. **API with a browser fallback.** Twice the code for a failure mode that
   would most likely break both paths at once. Rejected.

## Decided by the owner

- Purpose: an agent plans the training week and schedules the chosen rides on
  Peloton. Peloton only; no calendar or Airtable side effects.
- Approach 1 (GraphQL API).
- v1 scope: add, list, move (reschedule), remove.
- Users: the workout bot and Claude. Instructions go in
  sync-peloton-airtable's `AGENT-INSTRUCTIONS.md` and a Claude skill.

## Behaviour

### Time input

- `--at` accepts `YYYY-MM-DD HH:MM` (interpreted in `--timezone`, default
  `America/Los_Angeles`, matching `peloton-class-resolve.sh`'s existing
  default) or a full ISO-8601 timestamp with offset (used as given).
- Rejected locally (exit 64, no request): unparseable, in the past, or beyond
  the two-week window. If the spike shows Peloton only accepts certain
  minutes, the tool rejects other times with exit 64 and names the nearest
  allowed ones; it never rounds silently (designer's call, per the
  wrong-time anti-goal).
- Output always shows the time three ways: the owner's zone wall clock, ISO
  with offset, and UTC.

### Subcommands

```
peloton-schedule.sh add    --class <id|class URL> --at <time> [--timezone Z] [--dry-run]
peloton-schedule.sh list   [--days N (default 14)] [--timezone Z]
peloton-schedule.sh move   --scheduled-id <id> --at <time> [--timezone Z] [--dry-run]
peloton-schedule.sh remove --scheduled-id <id> [--dry-run]
common: [--refresh-session] [--headed] [--format json|jsonl]
```

- `add`: parse the class with the existing `class_id_from_text()` (so class
  URLs work and workout URLs are refused with a pointer to the right tool);
  look the class up via `ride/<id>/details` to get title, instructor and
  length (fails fast on a bad id); list the schedule and refuse if the same
  class is already scheduled within the class's own duration of the requested
  time (exit 4, returns the existing item); call `AddClassToSchedule`; read
  back and confirm an item with that class and start time exists.
- `list`: `UserScheduledClasses` from now to now + N days; one record per
  item: `scheduled_id`, `class_id`, `title`, `instructor`, `duration_min`,
  `discipline`, `start_local`, `start_iso`, `start_utc`.
- `move`: `RescheduleClass`, then read back and confirm the item now sits at
  the new time (Peloton may return a new `scheduled_id`; report whichever is
  live).
- `remove`: `RemoveClassFromSchedule`, then read back and confirm it is gone
  (absent from the list, or present with `isScheduled: false`; the spike
  says which). `list` shows only `isScheduled: true` items.
- Read-back polls briefly (a few tries over ~5 s) before declaring exit 5, in
  case a write takes a moment to show up.
- `--dry-run` on writes performs every check and read, prints what it would
  send, and sends no mutation.

### Output and exit codes

JSON object per command: `{"ok": bool, "action": ..., "dry_run": bool,
"item": {...} | "items": [...], "error": {"code", "message"} | null}`.

| Exit | Meaning |
|---|---|
| 0 | Done and verified (or dry run passed) |
| 2 | Credentials missing / login failed (same as other wrappers) |
| 3 | Peloton refused: `CannotScheduleClassError`, `ScheduledClassDoesNotExistError`, or an HTTP/GraphQL error; message passed through |
| 4 | `add` refused as a duplicate (existing item returned) |
| 5 | Write reported success but read-back did not confirm it |
| 64 | Bad input (time, class id, missing flag) |

## Code layout (builder may adjust)

- `peloton_graphql.py`: small gateway client (POST, auth headers, GraphQL
  error and error-union handling), the four operation documents as
  constants, and the scheduled-id decoder. Kept separate from the read-only
  REST client in `peloton_api.py`.
- `peloton_schedule.py`: argparse CLI, time parsing and window checks,
  dedupe, read-back verification, rendering.
- `peloton-schedule.sh`: two-line wrapper like the others.
- Token acquisition: lift `refresh_session()`/`get_token()` out of
  `peloton_workout_ids.py` into a shared helper rather than copying it a
  third time.
- Tests (`tests/test_peloton_schedule.py`): time parsing and zone handling
  (including DST edges), window checks, dedupe logic, id decoding, error
  union mapping to exit codes, read-back mismatch → exit 5, `--dry-run` sends
  no mutation. All network mocked; fixtures use synthetic ids only.
- Docs: `CLAUDE.md` quick reference + a "Scheduling" section with the
  constraints above; `README.md` usage.

## Outside this repo

- **sync-peloton-airtable `AGENT-INSTRUCTIONS.md`** (public): add
  "Scheduling planned rides" as a fifth responsibility, with the `oprun`
  invocation, the two-week limit, "always `--dry-run` first when unsure",
  "never retry an `add` without `list`ing first", and the exit-code table.
  Its "Nothing else" scope line must be updated, or the bot will refuse.
- **Claude skill** `~/.claude/skills/peloton-schedule/SKILL.md`: triggers
  ("schedule this class", "put X on my Peloton schedule Thursday 7am"),
  confirm class title and local time with the owner before a real `add`,
  then run and report. Lands via a claude-config PR.
- Private owner-context file for the bot (KB `system/AGENT-Workout-Bot.md`):
  note the owner's timezone and any rules about when rides may be scheduled.

## Rollout

The plan covers this repo and the three outside pieces, in this order.

1. Spike first, before writing product code (throwaway, with the owner's OK
   because it writes to the real schedule): `AddClassToSchedule` on a class
   the owner picks, at least a day out, confirm it appears on the web
   schedule page, `RescheduleClass` it, then `RemoveClassFromSchedule`.
   Record and copy into `CLAUDE.md`: which `$id` form add accepts, the exact
   `$startTime` format accepted, whether move keeps the scheduled id, whether
   a removed item vanishes or flips `isScheduled`, how fast a write shows in
   the list, the window boundary, any minute granularity, and one sanitized
   success and error payload per mutation for test fixtures (synthetic ids).
2. Build with tests, PR, CI.
3. One real end-to-end run by Claude, verified on the web schedule page.
4. Only then: the `AGENT-INSTRUCTIONS.md` PR (scope line included) and the
   Claude skill PR, then one run by the workout bot via `oprun`, verified on
   the web page. The bot is never told to schedule before step 3 passes.

## Left to the builder

Exact selection sets (trimmed from the bundle), module boundaries, CSV output
(not needed for v1), log file naming under the existing logs dir, and
whether `list` also shows items from `YourScheduleItems` (invites). Default:
no.
