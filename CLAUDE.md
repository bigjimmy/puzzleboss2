# CLAUDE.md

Developer / agent guide for working on Puzzleboss 2000. Architecture, conventions, and workflows. Operator-facing docs live in [`docs/`](docs/):

- [docs/SETUP.md](docs/SETUP.md) — first-time install
- [docs/OPERATIONS.md](docs/OPERATIONS.md) — running it day-to-day
- [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md) — when it breaks
- [docker/README.md](docker/README.md) — local Docker stack
- [docs/apps-script-deployment.md](docs/apps-script-deployment.md) — Apps Script add-on

Infrastructure (Terraform, ECS, Grafana dashboards, production runbook) is in a separate repo: [puzzleboss2-infra](https://github.com/benoc617/puzzleboss2-infra).

## Overview

Puzzleboss 2000 is a puzzle hunt management system: REST API backend (Python/Flask), web UI (PHP + Vue.js), Google Sheets integration, Discord bot integration, and an AI assistant bot (BigJimmy) for tracking solver activity.

## Architecture

### Backend (Python)

| File | Purpose |
|---|---|
| `pbrest.py` | Flask REST API. Main entry point for API operations. Uses Flasgger for Swagger/OpenAPI docs. |
| `pblib.py` | Core library: config management, solver assignment/unassignment, activity logging, email. Loads config from both `puzzleboss.yaml` (static) and database `config` table (dynamic). Config auto-refreshes every 30 seconds via `maybe_refresh_config()`. All functions that accept ID parameters normalize to `int()` at the boundary. |
| `pbgooglelib.py` | Google Drive/Sheets integration. Service account with Domain-Wide Delegation. Creates puzzle sheets, tracks sheet revisions. Hybrid metadata approach for activity tracking. |
| `pbdiscordlib.py` | Discord integration via socket connection to puzzcord daemon. |
| `pbllmlib.py` | LLM-powered natural-language queries via Google Gemini. Function calling + RAG via ChromaDB. |
| `pbrepolib.py` | PuzzBot's search over this repository's own code and docs (and, for puzztech users, the operations runbooks): which files may be shown, chunking, the index, the file reader. No LLM SDK dependency. |
| `pbcachelib.py` | Optional Redis cache: the `/all` blob (15s TTL) plus the write-through `lastact` hash and the rebuild lock. Public API: `cache_get` / `cache_set` / `cache_delete` / `invalidate_all_cache` / `lastact_*` / rebuild-lock helpers. See [REDIS_MIGRATION.md](REDIS_MIGRATION.md). |
| `bigjimmybot.py` | Long-running multi-threaded process. Polls Google Sheets for activity, updates puzzle metadata. Reads hidden `_pb_activity` sheet for sheets with add-on; falls back to Revisions API for legacy sheets. |
| `migrations/` | Data migration framework. See [scripts/migrations/README.md](scripts/migrations/README.md). |

### Frontend (PHP + JavaScript)

| File | Purpose |
|---|---|
| `www/puzzlebosslib.php` | Shared PHP library: API calls (`readapi`, `postapi`, `deleteapi`), `REMOTE_USER` auth, error handling. |
| `www/index.php` | Vue.js-based main UI: rounds, puzzles, real-time updates, filtering, tagging. |
| `www/*.php` | Pages for adding/editing puzzles, rounds, solvers, admin config. |
| `www/*.js` | Vue.js components: round display, tag selection, solve sounds. |
| `www/config.php` | **Authoritative reference** for all config-table keys and their descriptions. Don't duplicate this list elsewhere. |
| `www/pb-ui.css` | The only stylesheet. See the styling rules below. |
| `www/vue.esm-browser.prod.js`, `www/vue.global.prod.js` | Vue 3.5.47, vendored (as are `marked`, `purify` and `localforage`). Pages must not load scripts from a CDN: the board has to render when the hunt network or a third party is having a bad day, and a floating `vue@3` URL would also pick up new releases unreviewed. Every module imports Vue from the **same** relative path (`./vue.esm-browser.prod.js`); two different URLs would be two Vue instances that do not share reactivity. To upgrade: download the release tarball from the npm registry, check its `integrity` hash, replace both files, and run the UI suite. |

**Styling rules** (`www/pb-ui.css`):

- All CSS for the pages under `www/` lives in `pb-ui.css` — no `<style>` blocks in pages, and no `style=""` attributes except `display: none` toggled by script. Exceptions: the public signup app `account/index.php` is standalone and carries its own styles (it will not follow a theme), and the legacy `www/editsolver.php` and `www/doc.php` load no stylesheet.
- Colours and shadows are custom properties in the `:root` block at the top, named for their role (`--surface`, `--text-muted`, `--danger-surface`). Rules below that block never write a colour literal, so a theme is one block of token overrides.
- **Dark mode** is `<html data-theme="dark">`, set by `www/theme.js`, which every page loads in `<head>` *before* the stylesheet (a new page must do the same, or it stays light and flashes). The `:root[data-theme="dark"]` block in `pb-ui.css` redefines the tokens and is the only place that knows about themes: a rule that needs a different colour in the dark needs a token, never a `[data-theme]` selector of its own. The user's mode (`auto` / `on` / `off`, default `auto`) is per browser in `localStorage["theme"]`, set from the main page's Advanced controls. `auto` is dark while the sun is down at a city guessed from the browser's time zone (US Eastern = Boston, US Pacific = San Francisco; see the table in `theme.js`). The signup page `account/index.php` is not themed. Check a styling change in both themes: `gh workflow run style-snapshot.yml --ref BRANCH -f scheme=dark`.
- Page shells: `#main` (the board), `body.app-page` (every other page; add `.narrow` for a reading-width column), `body.form-page` (bare confirmation pages). On app pages every `button`/`input[type=submit]` is a primary button; variants are `.btn-secondary`, `.btn-danger`, `.btn-danger-light`, `.btn-success`. Because the app-page defaults are element selectors under `body.app-page`, a new button or text-input rule needs at least that specificity to win.
- Button classes and ids are `btn-` prefixed (`btn-save`, `btn-danger`, `#btn-send`), never suffixed (`save-btn`).
- Table column classes (`col-name`, `col-actions`, …) are always scoped to their table (`.puzzle-table .col-name`), never global.
- To check a stylesheet change, run the **Style snapshot** workflow on the base and on the change and diff the artifacts with `scripts/style_snapshot_diff.py` (see [tests/README.md](tests/README.md)).

### Database (MySQL)

Schema in [`scripts/puzzleboss.sql`](scripts/puzzleboss.sql). Key tables:

- `puzzle`, `round`, `solver`, `activity`, `tag`, `puzzle_tag`
- `config` — dynamic configuration (read every 30s)
- `botstats` — historical bot metrics
- `newuser` — pending signup records
- `privs` — admin role grants

**Key indexes:** `activity` has two composite indexes. `idx_puzzle_time (puzzle_id, time)` turns the per-puzzle "latest activity" query (and the `/all` cold-start `GROUP BY puzzle_id` that rebuilds the lastact hash) into a loose index scan — cost scales with puzzle count, not total activity rows. `idx_solver_time (solver_id, time)` does the same for `get_last_activity_for_solver`, which bigjimmybot calls per new activity record. Added by the corresponding `migrations/add_activity_*_index.py` migrations and present in the schema. Critical for performance as activity grows during a hunt.

### Integration points

- **Google Sheets activity (hybrid):** sheets with the Apps Script add-on write to a hidden `_pb_activity` sheet (quota-light); legacy sheets fall back to the Revisions API (quota-heavy). bigjimmybot checks `puzzle.sheetenabled` to decide. Full details in [docs/apps-script-deployment.md](docs/apps-script-deployment.md).
- **Tracked sheet template:** Google throttles Apps Script `projects.create` per impersonated user (about 25 an hour, then 429 `RESOURCE_EXHAUSTED`). With `PUZZLE_SHEET_TEMPLATE_ID` set, `pbgooglelib.create_puzzle_sheet_with_tracking` copies that template (the bound script comes with the copy), clears the copy's `_pb_activity` below the header, and creation step 3 marks the puzzle tracked so step 4 makes no Apps Script call; empty key = the old per-sheet activation. The template is built or refreshed by `POST /google/sheet_template` (token-gated, from `config.php`). Sheets still untracked (`sheetenabled=0`) are retried by `bigjimmybot._retry_sheet_activations` (per-pass limit, exponential backoff after a 429), and `POST /puzzles/activate_all` stops after a time budget or the first 429 and reports `remaining`. Activation outcomes are counted in the `sheet_tracking_*` botstats from whichever process did the work. The log lines "Sheet tracking activation failed" and "EXHAUSTED retries creating script" feed Grafana alerts in the infra repo: keep their wording.
- **Configuration:** static bootstrap in `puzzleboss.yaml`, dynamic runtime in the `config` table. Both loaded in `pblib.refresh_config()`, stored in the global `configstruct` dict, refreshed periodically via `maybe_refresh_config()` on each API request.
- **Discord:** puzzcord daemon listens on a socket (host/port in config). Commands: `create_json`, `_round`, `_new`, `_solve`, `_attention`, `_move`, `message`. Disable via `SKIP_PUZZCORD=true`.

### Optional features (toggled in `config` table)

- Google API (`SKIP_GOOGLE_API`)
- Redis cache (`REDIS_ENABLED`, `REDIS_HOST`, `REDIS_PORT`)
- Prometheus metrics: API request metrics at Flask `/metrics` (`prometheus_flask_exporter`, in the dev/prod images); bot/cache/puzzcord counters from `botstats` at `www/metrics.php`, prefixed `puzzleboss_`
- LLM queries (`/v1/query`, requires `google-genai`)
- Code and docs search for PuzzBot (`REPO_INDEX_ENABLED`, default on; `REPO_INDEX_PUZZCORD_REF` optionally adds puzzcord). Built at API start next to the wiki index; see the PuzzBot code search notes under Security notes.
- Wiki RAG (`WIKI_URL`, `WIKI_CHROMADB_PATH`, `GEMINI_EMBEDDING_MODEL`, requires `chromadb`). The embedding model is stamped into the ChromaDB collection metadata; changing it requires `scripts/wiki_indexer.py --full`, and `search_wiki` refuses a mismatched index.

## Development workflow

### Quickest path

```bash
docker-compose up --build
# Visit http://localhost?assumedid=testuser
```

See [docker/README.md](docker/README.md) for the full Docker reference. For native installs, [docs/SETUP.md#standalone-deployment](docs/SETUP.md#standalone-deployment).

### Running services manually

```bash
# API (dev)
python pbrest.py

# API (prod-style)
gunicorn -c gunicorn_config.py wsgi:app

# BigJimmy bot
python bigjimmybot.py

# PHP frontend (dev only)
cd www && php -S localhost:8080
```

Swagger UI is at <http://localhost:5000/apidocs> whenever the API is running.

## Testing

Run unit tests locally (no Docker needed — MySQL/Google APIs are mocked):

```bash
python3 -m pytest tests/ -v
python3 -m pytest tests/test_pblib_id_types.py -v   # specific file
```

API and UI integration tests require the Docker stack (PyYAML, Playwright, real DB):

```bash
# API tests
docker exec puzzleboss-app python /app/scripts/test_api_coverage.py --list
docker exec puzzleboss-app python /app/scripts/test_api_coverage.py --allow-destructive
docker exec puzzleboss-app python /app/scripts/test_api_coverage.py --allow-destructive --tests 1 5 10

# UI tests (Playwright)
docker exec puzzleboss-app python /app/scripts/test_ui_comprehensive.py --list
docker exec puzzleboss-app python /app/scripts/test_ui_comprehensive.py --allow-destructive

# Ad-hoc Playwright
docker exec puzzleboss-app python -c "
from playwright.sync_api import sync_playwright
with sync_playwright() as p:
    browser = p.chromium.launch(headless=True)
    page = browser.new_page()
    page.goto('http://localhost/index.php?assumedid=testuser')
    print(page.title())
    browser.close()
"
```

Test layout details in [`tests/README.md`](tests/README.md).

The API and UI suites (and `scripts/style_snapshot.py`) begin by running `scripts/reset-hunt.py --skip-s3-backup --skip-tsdb-snapshot` against the stack's database; a failed reset aborts the run.

### CI

`.github/workflows/ci.yml` runs the unit, API and UI suites on pull requests to main and on pushes to main only. A pushed branch gets no CI until a PR is open for it. `build.yml` builds and scans the production image on every push to main (a fixable High/Critical finding fails it; the usual fix is bumping `APT_REFRESH` in `Dockerfile.prod`); deploy is a separate manual workflow. The Style snapshot workflow is manual (`gh workflow run style-snapshot.yml --ref BRANCH`). To look at a branch in a browser before it reaches production, `gh workflow run test-env.yml -f action=up -f ref=BRANCH` starts the on-demand test environment at `https://test.<domain>/pb/` (same login, own database; `-f action=down` when finished).

To look at a branch in a browser against the production stack before deploying it, use the **Test environment** workflow (`gh workflow run test-env.yml -f action=up -f ref=BRANCH`, or Actions → Test environment → Run workflow). It builds the production image from the branch and runs it at `https://test.<domain>/pb/` with its own database; `-f action=down` stops it. See [docs/OPERATIONS.md](docs/OPERATIONS.md#trying-a-change-before-production). The local Docker stack remains the place for day-to-day development.

Base and service images are pulled from AWS's public mirror of the Docker official images (`public.ecr.aws/docker/library/…`) and BuildKit from `mirror.gcr.io`, never Docker Hub: no login is needed and a Docker Hub outage cannot fail a build. Use the same prefix for any new `image:` or `FROM`.

### Load testing

```bash
cp scripts/loadtest_config-EXAMPLE.yaml scripts/loadtest_config.yaml
python scripts/loadtest.py
```

## Conventions and rules

### Integer ID convention

All database IDs (`puzzle.id`, `solver.id`, `round.id`, `activity.id`) are `INT(11)` and **must remain integers throughout the entire stack**: database → Python → JSON → API responses → frontend.

Rules:

- Every `pblib.py` function that accepts an ID calls `int()` at the entry point — callers can pass either `int` or `str`.
- JSON columns (`current_solvers`, `solver_history`) store `solver_id` as JSON number (`101`), never as JSON string (`"101"`). Same as tag storage (`[42, 15, 8]`).
- SQL functions extracting IDs from JSON use `JSON_TABLE` with `INT PATH`, not `JSON_SEARCH` / `JSON_CONTAINS` (which are string-only).
- API response dicts return `int(id)` for Flask route parameters (which arrive as strings): `{"id": int(id), ...}`.
- MySQL's DictCursor returns native Python `int` for INT columns — don't `str()` them.

**Why:** Python's `101 == "101"` is `False`; `json.dumps({"id": 101})` produces `101` (number) but `{"id": "101"}` produces `"101"` (string); JavaScript's `===` is type-strict. Mixing types causes silent comparison failures and inconsistent serialization.

Guarded by `tests/test_pblib_id_types.py` and `tests/test_pblib_solver_assignment.py`. Legacy data can be normalized with `POST /migrate/normalize_solver_ids`.

### API design

- Success: `{"status": "ok", ...}`
- Failure: `{"error": "message"}` with appropriate HTTP status code
- Each endpoint references a `@swag_from('swag/<name>.yaml')` spec. The specs are documentation only: nothing passes `validation=True`, so a request that violates a spec is not rejected by Flasgger.
- User identity is enforced in the PHP tier (`REMOTE_USER` from the web server, or `?assumedid=` in dev mode with `ALLOW_USERNAME_OVERRIDE=true` — honored **only from puzzleboss.yaml**, never from the config table, so a runtime config write can't enable impersonation).
- **Activity is attributed to the person who acted.** Every PHP API helper (`readapi`/`postapi`/`deleteapi` and the `_internal` variants) sends the authenticated username in `X-Remote-User` (`pb_api_user()` in `puzzlebosslib.php`). The API does not trust that header for anything; it *records* it: `pbrest._acting_solver_id()` resolves it to a solver id once per request, and the activity rows written by the puzzle update paths (`status`, `comment`, `change`, `solve`, `create`) carry that id instead of the system solver (`pblib.SYSTEM_SOLVER_ID`, 100). No header (puzzcord, bigjimmybot, scripts), or a name that is not a solver, stays with the system solver and is never an error. Because those rows now belong to real solvers, bigjimmybot's auto-assign check asks for a solver's last *work* activity only (`pblib.SOLVER_WORK_ACTIVITY_TYPES`: revise, assignment, interact), so marking a puzzle "Needs eyes" does not count as working on it. A new activity type that a person can cause needs a decision about that tuple. Guarded by `tests/test_activity_attribution.py`.
- **Admin endpoints are token-gated** via the `admin_token_gated` decorator: `POST /config`, `POST /rbac/*`, `GET /deleteuser`, `DELETE /deletepuzzle`, `POST /migrate/*`, `GET /newusers`, `DELETE /newusers/<id>`, `GET /google/users`, `POST /google/sheet_template`, `GET /backups*` require `X-PB-Internal-Token`. The Flask tier itself never checks `REMOTE_USER`; it only logs `X-Remote-User` and records it for activity attribution (see the attribution note above), so the API must stay reachable only from the PHP tier and trusted hosts. Enforcement is controlled by the `ADMIN_TOKEN_ENFORCE` config key (false = warn-only rollout mode: log and allow; true = 403). The PHP tier attaches the token via `postapi_internal`/`deleteapi_internal`/`readapi_internal` — always AFTER a puzztech check (the token authenticates the server tier, not the user). One deliberate exception to "puzztech": **the puzzleboss role manages itself.** A puzzleboss may grant or revoke `puzzleboss` (never `puzztech`) for another solver, from the Puzzleboss Team box on `pbtools.php` or `apicall.php?apicall=rbac&apiparam1=puzzleboss`; both check the caller's role before attaching the token.
- `puzzle_uri` must start with `http://` or `https://` at write time (creation and part-update paths).
- **A solved puzzle stays solved.** Writing any status other than `Solved` to a solved puzzle is refused (409): a status picked just after someone else entered the answer used to overwrite it silently. Un-solving is asked for by clearing the answer (`answer` null or empty), which also sets the status to `Being worked`, rechecks round completion for a meta, and tells the puzzle's channel. The API accepts that without a token, because puzzcord's role-gated `!unsolved` sends exactly that; for web users it is puzztech-only, checked in `apicall.php` and `editpuzzle.php`, and offered as **Un-solve Puzzle** in the puzzle's gear menu. Writing an answer to an already-solved puzzle is never a new solve: the same answer is a no-op and a different one is a correction, and neither announces to Discord. Guarded by `tests/test_unsolve.py`.
- **Setting a status a puzzle already has is a no-op**: no write, no activity row, no Discord announcement. Every client (the board, `status.php`, `editpuzzle.php`, puzzcord's `!eyes`/`!mark`) used to re-announce "Needs eyes", "Critical" and "WTF" each time it was set. Guarded by `tests/test_status_noop.py`.

### Database access

- Use `mysql.connection` from Flask-MySQLdb (one connection per request — there is NO pooling; expect ~40ms connection setup with SSL)
- Always commit after writes: `conn.commit()`
- JSON-column read-modify-writes (`current_solvers`, `solver_history`, `tags`) read the row with `SELECT … FOR UPDATE` in the same transaction as the write. When locking several puzzle rows, lock them in ascending id order (see `pblib.assign_solver_to_puzzle`) so two writers can't deadlock.
- Use parameterized queries: `cursor.execute("SELECT * FROM puzzle WHERE id=%s", (puzzle_id,))`
- **SQL identifiers are never interpolated from request data.** Endpoints that take a column/field name from the URL or JSON (`/puzzles/<id>/<part>`, solver/round part updates, `/rbac/<priv>`, `pblib.update_puzzle_field`) validate it against a schema-tracking frozenset allowlist (`PUZZLE_VIEW_COLUMNS`, `ROUND_UPDATABLE_COLUMNS`, `SOLVER_UPDATABLE_COLUMNS`, `PRIV_COLUMNS` in pbrest.py; `PUZZLE_UPDATABLE_COLUMNS` in pblib.py) and 400 on miss. When the schema changes, update the allowlists.
- UTF-8: `MYSQL_CHARSET = "utf8mb4"`
- TLS options for every connection come from `pblib.mysql_tls_options` (see `MYSQL.SSL` under Configuration reference); don't build `ssl=` arguments by hand.

### Logging

Use `debug_log(severity, message)` from `pblib.py`. Severity: 0=emergency, 1=error, 2=warning, 3=info, 4=debug, 5=trace. Controlled by `LOGLEVEL` in the config table. Logs include timestamp, severity, function name.

### Multi-process notes

- Gunicorn uses multiple workers (configured in `gunicorn_config.py`).
- Prometheus metrics use multiprocess mode via `prometheus_multiproc_dir`.
- Wiki indexing uses file locking to prevent duplicate work across workers.
- Config refresh is per-process but synchronized via the database. Refresh failures raise and are swallowed by `maybe_refresh_config()` — the worker keeps serving with stale config; only the initial startup load is fatal (`sys.exit(255)`). A transient DB blip must never kill workers.
- Discord announces (`chat_announce_*`) are best-effort: wrapped in try/except at call sites, and DB mutations (answer, activity, round completion) always happen BEFORE Discord I/O in the solve paths.

### Python dependencies

`requirements.in` lists the direct dependencies; `requirements.txt` is the generated lock that pins every package (direct and transitive) and is what both images install. Never hand-edit `requirements.txt`: change `requirements.in` and regenerate with the command in the lock's header. Dependabot opens the routine bump PRs.

### Python formatting

Python is formatted with [black](https://black.readthedocs.io/) at its default line length of 88, configured in `pyproject.toml`; the version is pinned in `requirements-dev.txt`. The CI unit-test job fails on any file black would change, so run `black .` before committing. A commit that only reformats goes in `.git-blame-ignore-revs`.

### File naming

| Type | Convention |
|---|---|
| Python | lowercase_with_underscores (`pb*.py` for puzzleboss libraries) |
| PHP | lowercase (`*.php`) |
| JavaScript | lowercase-with-hyphens (`*.js`) |
| Swagger specs | `<verb><noun>.yaml` (`getpuzzles.yaml`) |
| SQL schema | `puzzleboss.sql` |

### Caching rules

The `/all` blob is invalidated **only** for *structural* changes — enforced by the `STRUCTURAL_PUZZLE_FIELDS` allowlist in `pblib.update_puzzle_field` (status, name, round_id, answer, ismeta) plus create/delete, round operations, and puzzle tag add/remove/delete (which write `puzzle.tags` directly and invalidate explicitly, since the UI filters on tags immediately). Everything else (xyzloc, comments, sheetcount, solver assignment) rides the 15-second TTL. This keeps hit rates high during active solving (>90% observed during January 2026 hunt).

Per-puzzle `lastact` is NOT cached in the blob: it lives in a write-through Redis hash (`puzzleboss:lastact`), updated by `pblib.log_activity()` on every activity insert and attached fresh to every `/all` response — always current, never invalidated by normal operation. Cold-start fallback is the indexed GROUP BY over `activity(puzzle_id, time)`, which also means the hash can be dropped at any time and rebuilds itself (`POST /cache/flush`). This is mandatory after a hunt reset: puzzle ids restart from 1 and the old entries would otherwise be served for the new puzzles. A `SET NX` rebuild lock prevents miss stampedes. Every invalidation also bumps a counter (`puzzleboss:all:gen`); a rebuild reads it before the database and stores its result only if it is unchanged (`cache_set_if_current`, one atomic Redis script), so a rebuild that read just before a write committed cannot cache stale data for the full TTL. Invalidate **after** the write commits, never before.

Cache behavior is observable via botstats counters (in `METRICS_METADATA`, exposed through `metrics.php` → Prometheus → the `redis-cache` Grafana dashboard): `cache_hits_total`, `cache_misses_total`, `cache_invalidations_total`, `cache_rebuild_lock_contentions_total`, `cache_write_through_failures_total`, `cache_cold_start_backfills_total`.

## API endpoint patterns

| Endpoint | Purpose |
|---|---|
| `/puzzles` | List / create puzzles |
| `/puzzles/<id>` | Get / update a puzzle |
| `/puzzles/<id>/<field>` | Update one field |
| `/puzzles/stepwise` + `/createpuzzle/{code}?step=N` | Step-by-step creation (UI uses this) |
| `/puzzles/activate_all` | Deploy the Apps Script add-on to untracked sheets (time-budgeted; reports `remaining`) |
| `/google/sheet_template` | Build / refresh the tracked sheet template (token-gated) |
| `/rounds`, `/solvers`, `/tags` | Standard CRUD |
| `/activity`, `/activitysearch` | Activity log (read-only; activitysearch takes filters + LIMIT) |
| `/search` | Puzzle search by tag / tag_id |
| `/hints`, `/hints/<id>/*` | Hint queue: solver submission, answer/demote/delete (admin ops need the puzzleboss or puzztech role, checked in the PHP proxy) |
| `/rbac/<priv>/<uid>` | Privilege check (GET) / grant-revoke (POST, token-gated) |
| `/config` | Config table read (secrets redacted) / write (token-gated) |
| `/account`, `/finishaccount/<code>`, `/newusers` | Signup lifecycle (`GET`/`DELETE /newusers*` are token-gated) |
| `/deleteuser/<username>`, `/deletepuzzle/<name>`, `/google/users` | Admin: remove a solver (DB + Google), remove a puzzle, list Workspace users (all token-gated) |
| `/puzzles/<id>/history/add`, `/history/remove` | Edit a puzzle's solver history |
| `/puzzles/<id>/activity`, `/solvers/<id>/activity` | Per-puzzle / per-solver activity |
| `/statuses`, `/privs`, `/hints/count` | Status list, privilege table, hint-queue size |
| `/botstats`, `/botstats/<key>` | Bot/observability counters (see swagger; feeds metrics.php) |
| `/cache/invalidate` | Force /all cache invalidation |
| `/cache/flush` | Drop the /all blob AND the lastact hash (both rebuild on next /all). Called by `scripts/reset-hunt.py` after a reset. |
| `/backups`, `/backups/<ts>/<file>` | List and download the hunt CSV archives from S3 (token-gated; CSV allowlist only, never the SQL dumps). |
| `/solvers/byname/<username>` | Efficient lookup by name |
| `/huntinfo` | Combined config + statuses + tags (frontend bootstrap; config secrets always redacted) |
| `/migrate` (GET) | List available migrations |
| `/migrate/<name>` (POST) | Run a migration |
| `/v1/query` | LLM natural-language query. Stateless: a caller that wants a conversation sends earlier turns in `history` (the PuzzBot page keeps them in the browser). |
| `/metrics` | Prometheus metrics |
| `/all` | Full hunt state. Caches transparently — the hot path during a hunt. `/allcached` is a deprecated alias kept for backwards compatibility. |

## Git workflow

### Committing

- Clear, descriptive commit messages.
- Frequent commits with logical groupings.
- Push after each commit or related set of commits.

### Critical rules

**NEVER use `git reset` or `git rebase` unless absolutely necessary and with explicit user confirmation.** History rewrites lose work, confuse collaborators, and break already-pushed branches.

If you believe a rewrite is necessary:

1. Explain why.
2. Explain what will happen.
3. Offer alternatives.
4. Wait for explicit confirmation.

**Preferred alternatives:** new commits to fix mistakes; `git revert` to undo specific commits; new branches instead of rebasing; `git commit --amend` only for the most recent *unpushed* commit.

## Configuration reference

### `puzzleboss.yaml` (static, on disk)

- `MYSQL.*` — DB connection parameters
- `MYSQL.SSL` — its presence means TLS is **required but the server certificate is not verified**, and `CA` is not passed to the client library (which would verify chain and host name whenever it has one). `SSL.VERIFY: true` verifies against `SSL.CA`, and `HOST` must then be a name on the certificate. Production runs unverified on purpose: it reaches RDS through a CNAME, which no RDS certificate names. The Docker stack verifies, against the certificate `ssl-setup` issues for `mysql`. `scripts/reset-hunt.py` mirrors the same rules for the `mysql`/`mysqldump` command line in `mysql_cli_tls_args`; keep the two in step. Guarded by `tests/test_mysql_tls_options.py` and `tests/test_reset_hunt_helpers.py`.
- `API.APIURI` — REST API endpoint
- `API.INTERNAL_TOKEN` — shared token for unredacted `/config` reads and the token-gated admin endpoints (see Security notes). Env var `INTERNAL_TOKEN` overrides it.
- `ALLOW_USERNAME_OVERRIDE` — deploy-time only; enables `?assumedid=` impersonation for dev. Honored ONLY from this file — the config-table row is ignored.

### `config` table (dynamic, refreshed every 30s)

The full reference lives in [`www/config.php`](www/config.php) (search for `$keyDescriptions`). Operator-facing summaries are in [docs/OPERATIONS.md](docs/OPERATIONS.md#the-config-table-tour). Don't duplicate the list here — it drifts.

## Security notes

- Never commit `puzzleboss.yaml`, `service-account.json`, `oidc-secrets.conf`. Service account credentials should live in the `SERVICE_ACCOUNT_JSON` config-table entry, not on disk.
- Use environment variables or secrets management for production credentials.
- **Config secret redaction:** `GET /config` and `GET /huntinfo` redact secret values to `"********"` — see `pblib.redact_config`. Secrecy classification is **flag as authority, heuristic as fallback**: the `config.secret` column (operator-editable via the 🔒 toggle in `config.php`, or `POST /config` with a boolean `secret` field) is the authoritative signal, OR'd with the name-pattern heuristic (`pblib.is_secret_config_key`: `API_KEY`/`SECRET`/`PASSWORD`/`TOKEN`/`WEBHOOK`/`COOKIE` substrings + `SERVICE_ACCOUNT_JSON`) so a forgotten flag on a conventionally-named key still fails closed. The `/config` response's `secret_keys` field exposes the combined classification so client display logic never drifts from the server. Value-only `POST /config` writes preserve the existing flag. Backfilled by [`migrations/add_config_secret_flag.py`](migrations/add_config_secret_flag.py); pre-migration databases get heuristic-only redaction (the API logs a warning rather than failing). Trusted server-side consumers (`config.php` admin page, `account/index.php` signup, `pbmail_inbox.py`) get unredacted `/config` by sending `X-PB-Internal-Token` matching `API.INTERNAL_TOKEN` (fail-closed if unconfigured; `hmac.compare_digest`; unredacted reads are logged with `X-Remote-User`). The token authenticates the server-side *tier* — user-level authz (puzztech) stays in the PHP layer, which checks privs before attaching it. The token reaches each consumer through its `puzzleboss.yaml`: the ECS task's copy comes from the Secrets Manager `puzzleboss-yaml` secret, and the utility server's `utility-init.sh` writes `API.INTERNAL_TOKEN` from that same secret into `/canadia/puzzleboss.yaml` for `pbmail_inbox.py`. Nothing fetches from AWS at runtime.
- **Admin endpoint gating:** the same internal token gates the destructive/admin API endpoints (`POST /config`, `POST /rbac/*`, `/deleteuser`, `/deletepuzzle`, `POST /migrate/*`, `/newusers` (GET and DELETE), `/google/users`, `POST /google/sheet_template`, `/backups*`) via the `admin_token_gated` decorator. Guarded by `tests/test_admin_gate.py`, which enumerates every gated route. `ADMIN_TOKEN_ENFORCE=true` in the config table enforces 403; false/absent logs a SEV2 warning and allows (rollout mode). Production runs enforced. PHP attaches the token only from puzztech-gated code paths (`*api_internal` helpers in `puzzlebosslib.php`).
- **PuzzBot code search:** `pbrepolib.is_servable` is the single rule for what PuzzBot may index *and* read back; `read_repo_file` cannot reach a file the indexer would skip. It refuses `puzzleboss*.yaml` (the live config with the DB password and internal token sits in the app directory at runtime), key and credential files, backups, and any path leaving the repository. The operations runbooks (`infra-docs/`, copied from the private infra repo at image build) are a *restricted* source: `/v1/query` opens them only when the request has `restricted: true` **and** a valid `X-PB-Internal-Token`, a pair `apicall.php` sends only after its own puzztech check (it strips a client-sent flag from everyone else). When adding a source or a file type, keep that rule and the gate intact. Guarded by `tests/test_repo_search.py`.
- **Test environment guards:** the on-demand test deployment (`test.<domain>`, see the infra repo's OPERATIONS.md) is the production image with `PUBLIC_HOSTNAME` and `ENVIRONMENT_BANNER` set on the container and its own database. It runs with the real Workspace credentials so sheets work, so `GOOGLE_ACCOUNT_CHANGES_DISABLED=true` in its config table makes `pbgooglelib` refuse to create, delete or re-password Google accounts (its solver table is a copy of real people). Any new code path that touches Workspace *accounts* must check `pbgooglelib.account_changes_disabled()`.
- **CSRF:** double-submit cookie (`pb_csrf`, set by `puzzlebosslib.php`). JS fetch wrappers send `X-PB-CSRF`; form-POST pages embed `pb_csrf_field()` and verify with `pb_verify_csrf()`. Every mutating `apicall.php` call requires the header. New mutating pages/fetches must participate.
- **XSS:** escape all request/API data echoed into HTML with `htmlspecialchars()` (see `search.php` for the pattern); solver names into inline JS via `json_encode()`; Vue `:href` bindings of user-supplied URIs must be scheme-checked (`^https?://`) — the API also rejects non-http(s) `puzzle_uri` at write time. PHP-rendered links to stored URIs go through `safe_href()` in `puzzlebosslib.php` (http(s) only, else `#`): `htmlspecialchars` alone passes `javascript:`, and `drive_uri` / `chat_channel_link` / `round_uri` are not scheme-checked at write time.
- **Hunt archives:** `GET /backups*` expose the two CSV files (`puzzle_view.csv`, `activity.csv`) that `reset-hunt.py` writes to `s3://puzzleboss-hunt-backups/db/<timestamp>/`. The full SQL dumps sit in the same prefix and contain `SERVICE_ACCOUNT_JSON` (the Workspace service account key with Domain-Wide Delegation) plus every other config secret, so they must never be reachable from the web tier. Three independent gates enforce that: the ECS task role is scoped to `db/*/*.csv.gz`, `DOWNLOADABLE_BACKUP_FILES` in pbrest allowlists the two filenames, and `www/backupdownload.php` allowlists them again after its puzztech check. Keep all three in step; guarded by `tests/test_backup_archives.py`.
- Apache should restrict access to the parent directory (only `www/` should be web-accessible).
- The DB user should only have access to the `puzzleboss` database.
- **Database TLS is encrypted but unauthenticated in production** (`MYSQL.SSL` without `VERIFY`, see Configuration reference). This is a deliberate trade for keeping the DNS alias in front of RDS, acceptable because the connection never leaves the VPC. It is not an oversight; switching `HOST` to the RDS endpoint name and setting `VERIFY: true` is the way to tighten it.
- `REMOTE_USER` authentication is required for production. `ALLOW_USERNAME_OVERRIDE` is read from `puzzleboss.yaml` only (a DB config row is ignored with a warning) — omit it or set `"false"` in production; docker dev sets `"true"` for `?assumedid=`.
