# peloton-workout-extract

Extract structured metadata + Power Zone breakdowns from Peloton workout detail pages.

## Quick reference

- **Run extract**: `~/Dev/peloton-workout-extract/peloton-extract.sh <URL> [--dry-run] [--headed] [--format jsonl]`
- **Run CSV download**: `~/Dev/peloton-workout-extract/peloton-csv-download.sh [--headed] [--output-dir DIR] [--timeout SECONDS]`. Saves to `PELOTON_CSV_DIR` (default `~/.local/share/peloton-sync/csv`, mode 700), the same directory sync-peloton-airtable reads. Never `~/Downloads`/`~/Desktop`/`~/Documents`: macOS protects them per app and an agent without the permission hangs at the download click with no error. A stalled download exits 3 after the timeout (default 120s).
- **Run workout-ID export**: `~/Dev/peloton-workout-extract/peloton-workout-ids.sh [--all|--limit N] [--since YYYY-MM-DD] [--format json|jsonl|csv] [--output-file PATH]`
- **Run class resolve**: `~/Dev/peloton-workout-extract/peloton-class-resolve.sh [--class-id ID_OR_URL ...] [--workout-id ID_OR_URL ...] [--stdin] [--format json|jsonl|csv] [--timezone ZONE]`
- **Run schedule**: `~/Dev/peloton-workout-extract/peloton-schedule.sh add --class ID_OR_URL --at "YYYY-MM-DD HH:MM" | list [--days N] | move --scheduled-id ID --at "YYYY-MM-DD HH:MM" | remove --scheduled-id ID` plus `[--timezone ZONE] [--dry-run] [--refresh-session] [--headed] [--format json|jsonl]`. `--dry-run` is on `add`, `move` and `remove` (not `list`); `--format jsonl` only changes `list`; `--days` is `list` only. Credentials come from the caller's environment like the other wrappers (run it under `op run --environment ...`); a fresh cached session needs none.
- **Credentials**: `PELOTON_EMAIL` / `PELOTON_PASSWORD` from the process environment, injected by the caller (`op run --environment "$OP_ENVIRONMENT_ID" -- <wrapper>`). No local secrets file is read. Optional fallback: `PELOTON_OP_VAULT` (+ `PELOTON_OP_ITEM`, default `www.onepeloton.com`) makes `auth.py` `op read` the `username`/`password` fields. No 2FA.
- **Session cache**: `~/.cache/peloton-skill/storage_state.json` (chmod 600; override dir with `PELOTON_CACHE_DIR`). Holds a live Peloton bearer token, so it is a secret
- **Debug logs**: `~/.cache/peloton-skill/logs/`
- **Airtable target** (downstream, not this tool): base `appBmQA2p3z2Fdofa`, table `tblht11eg2nJ5gh3o` (Peloton-Rides)

## Architecture

| File | Purpose |
|------|---------|
| `peloton_extract.py` | CLI entrypoint — validates URLs, orchestrates browser, emits JSON |
| `peloton_csv_download.py` | CLI entrypoint for CSV export via headless Playwright |
| `csv_dir.py` | Resolves `PELOTON_CSV_DIR`, refuses protected folders and git repos; mirrored in sync-peloton-airtable's `peloton-sync.sh` |
| `peloton_workout_ids.py` | CLI entrypoint — workout IDs from the Peloton API, keyed by the CSV merge key |
| `peloton_class_resolve.py` | CLI entrypoint — class metadata + planned power zones, by class ID or workout ID |
| `peloton_schedule.py` | CLI entrypoint: add, list, move, remove classes on the Peloton schedule; input checks, duplicate guard, read-back |
| `peloton_graphql.py` | GraphQL gateway client for scheduling: queries and mutations, item normalisation, time formatting |
| `peloton_api.py` | Peloton REST client — token extraction, paging, timestamp formatting |
| `pel_selectors.py` | Single dict of Playwright selectors (update here when Peloton changes UI) |
| `auth.py` | 1Password credential fetch + Playwright session persistence |
| `peloton-extract.sh` | Shell wrapper for extract (sources 1Password token, invokes uv) |
| `peloton-csv-download.sh` | Shell wrapper for CSV download (sources 1Password token, invokes uv) |
| `peloton-workout-ids.sh` | Shell wrapper for workout-ID export (sources 1Password token, invokes uv) |
| `peloton-class-resolve.sh` | Shell wrapper for class resolve (sources 1Password token, invokes uv) |
| `peloton-schedule.sh` | Shell wrapper for the schedule CLI (invokes uv; credentials from the caller's environment) |

## Key behaviors

- Peloton uses `data-test-id` (hyphenated), not `data-testid`
- The workout extract scrapes only the workout page. Its class timestamp and class plan (`class_plan_zones`, `class_plan_breakdown`) come from the API via `PelotonAPI.resolve_class()`; the class-modal accordion scrape was removed in #12. A class with no zone plan on Peloton (most 2017 to 2021 classes) comes back `minimal` with no `class_plan_zones`; there is nothing to scrape for those either, since the page draws its plan from the same data.
- `notes` field is empty — class description isn't in the workout page DOM (would need Peloton API)
- Renamed `selectors.py` → `pel_selectors.py` to avoid shadowing Python's stdlib `selectors` module

## Peloton API

- `POST /auth/login` is **dead** — 403 "Endpoint no longer accepting requests". The only working credential is the Auth0 access token in the members app's `localStorage`, which Playwright already persists into `storage_state.json`. `peloton_api.extract_access_token()` reads it out of the `@@auth0spajs@@::...::https://api.onepeloton.com/::...` entry; the sibling `@@user@@` entry holds an `id_token` and is NOT usable.
- Token TTL is 48h (`expiresAt` in that same entry). `peloton_workout_ids.py` reuses a fresh one and only launches a browser when it has to, so repeat runs cost ~1s instead of ~9s.
- Required headers: `Authorization: Bearer <token>` plus `Peloton-Platform: web`.
- Endpoints used: `GET /api/me` (user id) and `GET /api/user/<uid>/workouts?limit=100&page=N&joins=ride&sort_by=-created`. `limit` caps at 100; a full account (~2,800 workouts) is 29 pages, about 60s.
- **`sort_by=-created` is creation order, not start order.** A workout imported after the fact (Apple Health, a late device sync) can carry an older `start_time` than the record before it — 4 such inversions in 2,811 workouts, up to 12 min. Anything that stops paging early must do so on a whole page, never on the first out-of-range record.
- The CSV's `Workout Timestamp` equals `start_time` rendered in that workout's **own** `timezone` (Peloton emits POSIX-style `Etc/GMT+7` = UTC-7 alongside IANA names). That equality is what makes the join work — verified against 2,743 rows.
- Freestyle / Apple Health workouts carry `ride.id` = 32 zeros, not a missing join. `normalize_workout()` maps that to null so they don't all link to one phantom class.
- The API returns more workouts than the CSV export does (2,811 vs 2,743) — the export drops most `cardio` and Apple-Health-imported activity.

## Class metadata from the API

`peloton_class_resolve.py` replaces the Playwright class scrape and the fuzzy
score-matching for any workout whose ID is known. The class link is a fact
(`ride.id`), not a score.

- `GET /api/ride/<id>/details` is the workhorse: it embeds the ride, the
  instructor, and `target_metrics_data`, so a class costs **one** request.
  `/api/ride/<id>` + `/api/instructor/<id>` is only the fallback when that
  payload has no embedded instructor. Instructor names are cached per client,
  misses included.
- **Zone segment offsets are inclusive on both ends** — a segment running
  60..359 is 300 seconds, not 299. `sum_target_zones()` handles this; the
  totals reconcile exactly against the values the old scraper stored.
- **Key classes on `scheduled_start_time`, not `original_air_time`.** The air
  time is when the stream actually rolled — a few minutes early, with seconds
  (`2026-01-02 22:25:05Z` against a `22:30:00Z` slot). `Peloton-Rides` keys on
  the scheduled slot, so using the air time mints a near-duplicate row for
  every class already in the table. `class_air_time()` picks the right one.
- Existing `ClassTimestamp` values in Airtable carry **mislabelled offsets**
  (`2026-01-02 14:30 (-05)` is a Pacific wall clock with an Eastern label —
  the scraper's ET-default bug). The wall-clock time matches what this tool
  emits; the offset does not. Match on the time, not the label.
- Accepts **class URLs and workout URLs** as well as bare ids. Only `classId`
  is read from a class URL; `categorySlug` and the account-tied `code=` share
  token are ignored. A workout URL passed to `--class-id` is an error naming
  the right flag, never a silent lookup of the wrong id.
- **Works on classes never taken**, so a zone plan can be previewed before
  riding. That is what closed the old class-scrape request (#4).
- The plan comes back two ways: `zones` (per-zone totals) and `segments` (the
  ordered blocks). Repeated zones stay separate in `segments` and are only
  collapsed in `zones`. CSV carries `segment_count` only.
- Zone totals sum to slightly **less** than class duration — warmup and
  cooldown carry no `power_zone` metric. Expected, not a parsing bug.
- A workout with no class resolves to `{"workout_id": ..., "class_id": null}`
  rather than being dropped, so "no class" stays distinguishable from "not
  looked up".
- `PowerZoneType` is **not** derivable from the class title — a generic
  "Power Zone Ride" splits across PZ Max and Threshold. Classifying it needs
  the planned zone distribution. Nothing here writes that field.

## Scheduling (GraphQL gateway)

Findings from a live spike on 2026-12-03/04 (add, list, move, remove, edge
cases on a real account; schedule restored afterwards). Fixtures in
`tests/fixtures/schedule/` are those payloads with synthetic ids and titles.

- **Endpoint:** `POST https://gql-graphql-gateway.prod.k8s.onepeloton.com/graphql`
  with `Authorization: Bearer <token>` (same Auth0 token as the REST API),
  `Peloton-Platform: web`, `Content-Type: application/json`. Body:
  `{"operationName", "query", "variables"}`.
- **Schema traps (each returned HTTP 400 until fixed):**
  - `pelotonClass.instructor` is only on concrete types: select it as
    `... on OnDemandInstructorClass { instructor { name } } ... on LiveClass { instructor { name } }`.
  - `user(id).scheduledClasses(...)` returns a union: select
    `... on ScheduledClassList { scheduledClasses { ... } }`.
  - Schema errors come back as **HTTP 400** with a GraphQL `errors` array in
    the body, not HTTP 200.
- **`AddClassToSchedule.$id` takes the encoded class id**:
  `base64(json.dumps({"home_peloton_id": None, "ride_id": <32-hex>, "studio_peloton_id": None, "type": "on_demand"}))`
  (python default spacing). Accepted on the first try.
- **`$startTime`:** ISO UTC with milliseconds, `2026-12-05T15:00:00.000Z`.
  Responses use the same format.
- **user id** for `user(id:)` is the `/api/me` id.
- **The server enforces almost nothing.** It accepted an add 15 days out, at
  an odd minute (`:07`), and in the past. The two-week limit exists only in
  the web UI, so the CLI must enforce the window and reject past times
  itself. Any minute is allowed.
- **Exact duplicate add** (same class, same start) returns success and does
  not create a second item. Adds at different times do create separate items.
- **Move (`RescheduleClass`) returns a NEW scheduled id** (it encodes the
  start time). The old id is dead afterwards.
- **Remove** returns `{id, isScheduled: false}`; the item then disappears
  from `UserScheduledClasses`.
- **Unknown or removed scheduled id:** move and remove return the error
  union with `code: "CLASS_NOT_FOUND"` (HTTP 200).
- **Read-back:** writes were visible in the list immediately (next request).

### Using `peloton-schedule.sh` (what an agent must know)

Output is always one JSON object on stdout, including for bad flags, a missing `--at` or an unknown subcommand (exit 64, never argparse usage text; only `--help` prints usage and exits 0): `{"ok", "action", "dry_run", "item" | "items", "error": {"code","message"} | null}`. `list --format jsonl` prints one item per line instead. Progress text goes to stderr. Item keys: `scheduled_id`, `class_id`, `title`, `instructor`, `discipline`, `duration_min`, `start_local`, `start_iso`, `start_utc`, `is_scheduled`.

| Exit | Error code | Meaning |
|------|-----------|---------|
| 0 | none | Done and read back from the schedule (or the dry run passed) |
| 2 | `AUTH` | Credentials missing (`PELOTON_EMAIL`/`PELOTON_PASSWORD` unset; the caller must inject them), login failed, or Peloton rejected the token (HTTP 401/403 from the gateway or the REST API); an expired session is fixed with `--refresh-session` (add `--headed` if login needs a browser) |
| 3 | `API_ERROR`, `INTERNAL`, or Peloton's own code (e.g. `CLASS_NOT_FOUND`) | Peloton refused, or an HTTP/GraphQL error (including a schedule read that returns no user or an unexpected union member). `INTERNAL` is an unexpected failure inside the tool. A `move` or `remove` of an unknown scheduled id is exit 3, also under `--dry-run`. **On any exit 3, run `list` before retrying a write** |
| 4 | `DUPLICATE` | `add` only: the class is already scheduled at that time; the existing item is in `item` |
| 5 | `NOT_CONFIRMED` | Peloton accepted the change but the schedule did not show it after about 5 reads. For `move`, confirmation is the NEW scheduled id from Peloton's response at the requested start (same class and start only if the response has no id). For `remove`, an id that was not in the listed window beforehand is also exit 5 when Peloton accepts it, since there is nothing to see disappear; run `list` |
| 64 | `BAD_INPUT` | Missing or unknown flags or subcommand, `--days` below 1 or not a number, unknown `--timezone`, unreadable time, a date-only time or one with non-zero seconds, nonexistent DST time, past time, outside the 14-day window, or a workout URL given to `--class` (resolve it with `peloton-class-resolve.sh --workout-id <url>` first) |

- **Times are a wall clock in `--timezone`** (default `America/Los_Angeles`) when given as `YYYY-MM-DD HH:MM`. A full ISO-8601 timestamp with an offset or `Z` is used as given and `--timezone` only affects display. Nothing is rounded: any minute is allowed, but the time must include hours and minutes (`2026-12-05` alone is refused) and seconds must be `:00` or absent. A time that does not exist (spring-forward gap) is exit 64; an ambiguous fall-back time resolves to the first occurrence, and the offset shows in `start_local`/`start_iso`.
- **The tool enforces the window, not the server.** Starts must be in the future and at most 14 days ahead, else exit 64 (the server accepts both a past time and day 15).
- **Duplicates:** `add` refuses a class already on the schedule whose start is within the class's length of the requested start (exact same second when the length is unknown), with exit 4 and the existing item. Use `move` to change the time.
- **After a timeout or exit 5, run `list` before retrying `add`.** The add may have landed; a retry then returns exit 4 with the existing item rather than a second copy, but check anyway.
- **`move` returns a new `scheduled_id`.** The old id is dead afterwards; the item carries `previous_scheduled_id`. Use the new id for any later `move` or `remove`. The read-back looks for that new id at the requested start to the second, so another item of the same class already at that time does not count as confirmation.
- **`--dry-run` checks everything and sends no change:** input, window, duplicate check and (for `move`/`remove`) that the scheduled id exists. `add --dry-run` returns `class_id`, `title`, `instructor`, `duration_min` and the start in all three time forms under `item`; `move --dry-run` returns the normal item with the NEW start in `start_*` and the old one in `previous_start_local`/`previous_start_utc`. A removed item reports `is_scheduled: false`.

## Gotchas

- Cookie banner appears on first visit even with saved session — script dismisses it automatically
- The wrappers do NOT load credentials. Run them under `op run --environment ...` (or with the env vars exported); otherwise a login-requiring run exits 2 naming the missing variable. Runs with a fresh cached session need no credentials at all
- `class_timestamp` is `YYYY-MM-DD HH:mm (ZZ)` in Pacific (e.g. `2026-04-17 07:00 (-07)`), from `peloton_api.format_class_air_time()` on `scheduled_start_time`. The old scraped-string parser (`format_class_timestamp()`, which guessed ET when the page gave no zone and so minted duplicate rows) is gone.
- Airtable sync workflow is defined in the skill file (`~/.claude/skills/peloton-extract/SKILL.md`), not here — that's the source of truth for field mappings, duplicate checks, and instructor lookup.
