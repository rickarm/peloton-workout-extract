# peloton-schedule Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A CLI, `peloton-schedule.sh add|list|move|remove`, that lets an agent put Peloton classes on the owner's Peloton schedule at given times, check it, move them and take them off, with every write verified by reading the schedule back.

**Architecture:** A small GraphQL client (`peloton_graphql.py`) talks to the members app's gateway with the cached Auth0 token. A CLI (`peloton_schedule.py`) does time parsing, window and duplicate checks, the mutation, and read-back verification, and prints one JSON object. Token handling reuses `peloton_workout_ids.get_token()` exactly as `peloton_class_resolve.py` does.

**Tech Stack:** Python 3.12 stdlib (`urllib`, `zoneinfo`, `argparse`, `base64`, `json`), uv, pytest via `uv run --with pytest pytest -q`, ruff `<0.16`.

**Spec:** `docs/superpowers/specs/2026-12-03-peloton-schedule-design.md` (read it; this plan argues from it).

## Global Constraints

- Gateway: `POST https://gql-graphql-gateway.prod.k8s.onepeloton.com/graphql`, headers `Authorization: Bearer <token>`, `Peloton-Platform: web`, `Content-Type: application/json`.
- No new dependencies. No new secrets or credential paths; credentials only from the caller's environment.
- Public repo: no owner name, schedule contents, real user ids or real scheduled ids in code, tests, fixtures, commits or PR text. Fixtures use synthetic 32-hex ids.
- Default timezone `America/Los_Angeles`. Window: 14 days from now (exact edge per Task 0).
- Exit codes: 0 done and verified (or dry run passed), 2 credentials/login, 3 Peloton refused or HTTP/GraphQL error, 4 duplicate on `add`, 5 read-back did not confirm, 64 bad input.
- Output: one JSON object `{"ok", "action", "dry_run", "item" | "items", "error": {"code","message"} | null}`; `--format jsonl` prints one item per line for `list`.
- Never round a requested time silently.
- No em or en dashes in docs written for the owner (house style).

## Review Focus

1. **Retry after a timeout where the add actually landed.** The second `add` must return exit 4 with the existing item, not create a duplicate. (Task 3 test `test_add_duplicate_returns_existing`.)
2. **DST edges in Pacific.** `2027-03-14 02:30` does not exist and `2026-11-01 01:30` is ambiguous; reject the first with exit 64, resolve the second as the first occurrence (fold=0) and show the offset in output. (Task 2 tests.)
3. **Expired or rejected token on the gateway (HTTP 401/403).** Exit 2 with a message naming `--refresh-session`, not a generic exit 3. (Task 1 test `test_execute_auth_error`.)
4. **HTTP 200 with a top-level `errors` array** (schema drift). Exit 3 with the first error message passed through, never a crash on missing `data`. (Task 1 test `test_execute_graphql_errors`.)
5. **A workout URL passed to `--class`.** Exit 64 with the existing "that is a workout URL" message from `class_id_from_text()`. (Task 3 test `test_add_rejects_workout_url`.)

---

### Task 0: Live spike (needs the owner's OK; writes to the real schedule)

**Files:**
- Create (scratchpad, not committed): `spike_schedule.py`
- Create: `tests/fixtures/schedule/` sanitized JSON payloads
- Modify: `CLAUDE.md` (new "Scheduling" section)

- [ ] **Step 1:** Ask the owner to pick one class (id or URL) and a time at least a day out. Do not proceed without that answer.
- [ ] **Step 2:** In the scratchpad, write a throwaway script that uses `get_token(False, False)`, `PelotonAPI.user_id()`, and the four operation documents (copy selection sets from the web bundle extraction, trimmed to: item `id`, `isScheduled`, `pelotonId`, `scheduleSource`, `scheduledStartTime`, `scheduledEndTime`, `pelotonClass {id classId title fitnessDiscipline {slug displayName} instructor {name}}`, and each mutation's error-union `code`/`message`).
- [ ] **Step 3:** Run `AddClassToSchedule` with `$id` = the encoded class id (`base64(json.dumps({"home_peloton_id": None, "ride_id": RIDE, "studio_peloton_id": None, "type": "on_demand"}))`). If refused as unknown, retry with the bare ride id. Record which form worked and the `$startTime` format accepted (try `2026-12-05T15:00:00.000Z` first).
- [ ] **Step 4:** List immediately, then every second for 10 s; record how long until the item appears. Ask the owner to confirm it shows on the web schedule page.
- [ ] **Step 5:** `RescheduleClass` +1 hour; record whether the scheduled `id` changed.
- [ ] **Step 6:** Try one add 15 days out and one at an odd minute (e.g. `:07`); record the `CannotScheduleClassError` code/message or success. Remove anything that succeeded.
- [ ] **Step 7:** `RemoveClassFromSchedule`; record whether the item vanishes from the list or stays with `isScheduled: false`. Confirm the schedule is back to its starting state.
- [ ] **Step 8:** Save one success and one error payload per operation into `tests/fixtures/schedule/*.json`, replacing every id with synthetic values and every title with a generic one. Grep the fixtures for the real ride id and user id: zero hits.
- [ ] **Step 9:** Write the findings into `CLAUDE.md` under `## Scheduling` (gateway, id forms, time format, move-keeps-id, remove semantics, propagation delay, window edge, minute rule). Set these as module constants in Task 1: `ADD_ID_FORM` (`"encoded"` or `"bare"`), `REMOVED_SHOWS_UNSCHEDULED` (bool), `WINDOW` (timedelta), `MINUTE_STEP` (int or None).
- [ ] **Step 10:** Commit fixtures and CLAUDE.md: `git commit -m "Record Peloton schedule API findings and test fixtures"`.

### Task 1: GraphQL client and id helpers

**Files:**
- Create: `peloton_graphql.py`
- Test: `tests/test_peloton_graphql.py`

**Interfaces:**
- Consumes: `peloton_api.PelotonAPIError`, `peloton_api.USER_AGENT`; fixtures from Task 0.
- Produces:
  - `GATEWAY_URL: str`; constants from Task 0 (recorded in `CLAUDE.md` "Scheduling"): `ADD_ID_FORM = "encoded"`, `REMOVED_SHOWS_UNSCHEDULED = False` (removed items vanish from the list), `WINDOW = timedelta(days=14)` (enforced by us only; the server allows more), `MINUTE_STEP = None` (any minute).
  - Working operation documents: copy them from the spike's `Q_LIST`, `Q_ADD`, `Q_MOVE`, `Q_RM` (given to you as a file), which include the two union/inline-fragment fixes in `CLAUDE.md`.
  - `class AuthError(PelotonAPIError)`; `class ScheduleRefused(PelotonAPIError)` with `.code: str`, `.message: str`.
  - `encode_class_id(ride_id: str) -> str`; `decode_id(opaque: str) -> dict` (returns `{}` on undecodable input).
  - `normalize_item(raw: dict, tz_name: str) -> dict` with keys `scheduled_id, class_id, title, instructor, discipline, duration_min, start_local, start_iso, start_utc, is_scheduled`.
  - `class ScheduleClient(token: str, timeout: int = 30)` with `execute(op: str, query: str, variables: dict) -> dict`, `scheduled(user_id: str, start: datetime, end: datetime) -> list[dict]` (raw items), `add(ride_id: str, start: datetime) -> dict`, `reschedule(scheduled_id: str, start: datetime) -> dict`, `remove(scheduled_id: str) -> dict`. Mutations raise `ScheduleRefused` when the result is an error-union member.

- [ ] **Step 1: Write failing tests** in `tests/test_peloton_graphql.py`, patching `urllib.request.urlopen`:
  - `test_encode_decode_roundtrip`: `decode_id(encode_class_id(R))["ride_id"] == R` and `["type"] == "on_demand"`.
  - `test_decode_garbage_returns_empty`: `decode_id("not-base64!") == {}`.
  - `test_execute_sends_headers_and_body`: captured request has `Authorization: Bearer t`, `Peloton-Platform: web`, JSON body with `operationName`, `query`, `variables`.
  - `test_execute_auth_error`: HTTP 401 raises `AuthError` whose message contains `--refresh-session`.
  - `test_execute_graphql_errors`: 200 with `{"errors":[{"message":"boom"}]}` raises `PelotonAPIError` containing `boom`.
  - `test_execute_http_400_with_errors_body`: HTTP 400 whose body is `{"errors":[{"message":"Cannot query field"}]}` raises `PelotonAPIError` (not `AuthError`) containing `Cannot query field`.
  - `test_move_refused_maps_error_union`: `move_not_found.json` raises `ScheduleRefused` with `code == "CLASS_NOT_FOUND"`; same for `remove_not_found.json`.
  - `test_add_uses_id_form`: request variables `$id` equals `encode_class_id(R)` when `ADD_ID_FORM == "encoded"` (else `R`), and `$startTime` uses the Task 0 format.
  - `test_normalize_item`: fixture item → `start_local` like `2026-12-05 07:00 (PST)`, `start_utc` ending `Z`, `duration_min == 45`.
- [ ] **Step 2:** Run `uv run --with pytest pytest tests/test_peloton_graphql.py -q`; expect import failure.
- [ ] **Step 3:** Implement `peloton_graphql.py` per the Interfaces block. Operation documents are module constants copied from Task 0's trimmed queries.
- [ ] **Step 4:** Run the tests; expect all pass. Run `uvx "ruff<0.16" check --isolated peloton_graphql.py tests/test_peloton_graphql.py`; clean.
- [ ] **Step 5:** Commit: `git commit -m "Add Peloton GraphQL schedule client"`.

### Task 2: Time parsing and window checks

**Files:**
- Create: `peloton_schedule.py` (time functions only in this task)
- Test: `tests/test_peloton_schedule_time.py`

**Interfaces:**
- Consumes: `peloton_graphql.WINDOW`, `peloton_graphql.MINUTE_STEP`.
- Produces: `class BadInput(ValueError)`; `parse_at(text: str, tz_name: str) -> datetime` (aware); `check_window(start: datetime, now: datetime) -> None` (raises `BadInput`); `time_views(start: datetime, tz_name: str) -> dict` with `start_local, start_iso, start_utc`.

- [ ] **Step 1: Write failing tests:**
  - `test_parse_local_wall_clock`: `parse_at("2026-12-05 07:00", "America/Los_Angeles").utcoffset() == timedelta(hours=-8)`.
  - `test_parse_iso_with_offset_kept`: `parse_at("2026-12-05T07:00:00-05:00", "America/Los_Angeles")` equals 12:00 UTC.
  - `test_parse_nonexistent_dst_rejected`: `parse_at("2027-03-14 02:30", ...)` raises `BadInput`.
  - `test_parse_ambiguous_dst_first_occurrence`: `parse_at("2026-11-01 01:30", ...).utcoffset() == timedelta(hours=-7)`.
  - `test_parse_garbage_rejected`: `"tomorrow 7am"` raises `BadInput`.
  - `test_window_past_rejected`, `test_window_beyond_rejected` (now + WINDOW + 1 min), `test_window_inside_ok` (now + 1 day).
  - `test_odd_minute_accepted`: `parse_at("2026-12-05 07:07", ...)` succeeds (`MINUTE_STEP` is None).
- [ ] **Step 2:** Run; expect failures.
- [ ] **Step 3:** Implement. Nonexistent-time check: convert to UTC and back; if the wall clock changes, it did not exist.
- [ ] **Step 4:** Run tests and ruff; clean.
- [ ] **Step 5:** Commit: `git commit -m "Add schedule time parsing and window checks"`.

### Task 3: `add` and `list`

**Files:**
- Modify: `peloton_schedule.py`
- Create: `peloton-schedule.sh` (two lines, same as `peloton-class-resolve.sh`), `pyproject.toml` `[project.scripts]` entry `peloton-schedule = "peloton_schedule:main"`
- Test: `tests/test_peloton_schedule_cli.py`

**Interfaces:**
- Consumes: Task 1 client and helpers; Task 2 functions; `peloton_class_resolve.class_id_from_text`; `peloton_workout_ids.get_token`; `peloton_api.PelotonAPI.user_id()` and `.ride_details()`.
- Produces: `main(argv: list[str] | None = None) -> int`; `find_duplicate(items: list[dict], class_id: str, start: datetime, duration_s: int) -> dict | None`; `wait_for(predicate: Callable[[list[dict]], bool], fetch: Callable[[], list[dict]], tries: int = 5, pause: float = 1.0) -> list[dict] | None`. Tests inject a fake client by patching `peloton_schedule.make_clients` (returns `(ScheduleClient, PelotonAPI, user_id)`).

- [ ] **Step 1: Write failing tests** (fake client, `pause=0`):
  - `test_list_outputs_only_scheduled_items`: items with `isScheduled: false` omitted; exit 0; `items` length matches.
  - `test_add_happy_path_verified`: add called once; read-back finds class+time; exit 0; `item.title` present.
  - `test_add_duplicate_returns_existing`: list already has same class within its duration of the time; exit 4; add never called; `item` is the existing one.
  - `test_add_dry_run_sends_no_mutation`: exit 0, `dry_run: true`, add never called.
  - `test_add_refused_exit_3`: client raises `ScheduleRefused("X","msg")`; exit 3; `error.code == "X"`.
  - `test_add_readback_missing_exit_5`: add returns ok, list never shows it; exit 5.
  - `test_add_rejects_workout_url`: workout URL → exit 64, message mentions workout URL; no network.
  - `test_add_bad_class_id_exit_3`: `ride_details` raises `PelotonAPIError` → exit 3.
  - `test_auth_error_exit_2`: `make_clients` raises `AuthError` or `SystemExit(2)` → exit 2.
- [ ] **Step 2:** Run; expect failures.
- [ ] **Step 3:** Implement `add`, `list` (with `--days N`, default 14), the common flags (`--timezone`, `--refresh-session`, `--headed`, `--format`), JSON rendering, and exit-code mapping in `main`. Dedupe and read-back match on `pelotonClass.classId` and `scheduledStartTime`, never on opaque ids.
- [ ] **Step 4:** Run all tests (`uv run --with pytest pytest -q`) and ruff; clean.
- [ ] **Step 5:** Commit: `git commit -m "Add peloton-schedule add and list"`.

### Task 4: `move` and `remove`

**Files:**
- Modify: `peloton_schedule.py`
- Test: `tests/test_peloton_schedule_cli.py`

**Interfaces:**
- Consumes: Task 3 `main`, `wait_for`, `make_clients`; Task 1 `reschedule`, `remove`, `REMOVED_SHOWS_UNSCHEDULED`.
- Produces: subcommands `move --scheduled-id ID --at TIME` and `remove --scheduled-id ID`, both with `--dry-run`.

- [ ] **Step 1: Write failing tests:**
  - `test_move_verified_reports_live_id`: reschedule returns a NEW scheduled id (Task 0 finding); list shows same class at new time under that id; exit 0; `item.scheduled_id` is the new id, and the output also carries `previous_scheduled_id`.
  - `test_move_unknown_id_exit_3`: `ScheduleRefused` (`ScheduledClassDoesNotExistError`) → exit 3.
  - `test_move_window_checked_locally`: time 20 days out → exit 64, reschedule never called.
  - `test_remove_verified_gone`: item absent from the list after remove → exit 0.
  - `test_remove_still_present_exit_5`.
  - `test_move_and_remove_dry_run_send_nothing`.
- [ ] **Step 2:** Run; expect failures.
- [ ] **Step 3:** Implement. `move` first looks up the item in the list to report title and old time; an id not in the list still goes to Peloton so its error is passed through.
- [ ] **Step 4:** Run all tests and ruff; clean.
- [ ] **Step 5:** Commit: `git commit -m "Add peloton-schedule move and remove"`.

### Task 5: Docs, PR, and one real run

**Files:**
- Modify: `CLAUDE.md` (Quick reference line, architecture table rows for the three new files), `README.md` (usage)

- [ ] **Step 1:** Add the Quick reference line `**Run schedule**: ~/Dev/peloton-workout-extract/peloton-schedule.sh add|list|move|remove ...` and the exit-code table to `CLAUDE.md`; usage examples to `README.md`. No personal data.
- [ ] **Step 2:** Commit, push the branch, mark PR #18 ready, wait for CI: `gh pr checks 18 --repo rickarm/peloton-workout-extract --watch --interval 10`, then bare `gh pr checks` reads exit 0.
- [ ] **Step 3:** With the owner's OK, real run from the worktree: `add --dry-run`, `add`, `list`, `move`, `remove`, each exit 0, owner confirms on the web schedule page after `add`. Schedule back to its starting state.
- [ ] **Step 4:** Owner merges (or OKs a merge). Confirm `MERGED`, pull `~/Dev/peloton-workout-extract`, remove the worktree.

### Task 6: Agent access (only after Task 5 step 3 passes)

**Files:**
- Modify: `rickarm/sync-peloton-airtable` `AGENT-INSTRUCTIONS.md` (public)
- Create: `~/.claude/skills/peloton-schedule/SKILL.md` (claude-config PR)
- Modify: `~/kb/system/AGENT-Workout-Bot.md` (private owner context)

- [ ] **Step 1:** In sync-peloton-airtable, on a branch: add responsibility 5 "Scheduling planned rides", update the "Nothing else" scope line, and add a section with: `bin/oprun ~/Dev/peloton-workout-extract/peloton-schedule.sh ...`, the two-week limit, "run `list` before any retry of `add`", "use `--dry-run` when unsure", the exit-code table, and "a time is always a wall clock in the owner's zone unless an offset is given". PR, CI green, owner merges.
- [ ] **Step 2:** Claude skill: triggers ("schedule this Peloton class", "put X on my Peloton schedule Thursday 7am"), resolve the class with `peloton-class-resolve.sh` to show title, length and local time, confirm with the owner via AskUserQuestion before a real `add`, then run and report the verified item. Branch `claude-md/peloton-schedule-skill`, PR to `Sherlock-llc/claude-config`.
- [ ] **Step 3:** KB owner-context note: the owner's timezone and that schedule writes go to the owner's real Peloton schedule; commit via kb-autosave or directly.
- [ ] **Step 4:** Owner asks the workout bot to schedule one class; confirm it on the web page (and via `list`), then remove it if it was a test.
