# Operations guide

For the person operating an already-running Puzzleboss instance — typically a new admin inheriting it from a previous one, or someone preparing for the upcoming hunt.

If you're standing it up for the first time, see [SETUP.md](SETUP.md) first. If it's broken right now, see [TROUBLESHOOTING.md](TROUBLESHOOTING.md).

## What you need to know first

- **Configuration lives in two places.** `puzzleboss.yaml` on disk holds bootstrap info (MySQL connection, API URL, the internal API token). The `config` table in MySQL holds everything else — team name, integration toggles, credentials, feature settings. The dynamic config refreshes every 30 seconds, so changes via the admin UI take effect within a minute without a restart. Config secrets are redacted in API responses; trusted server-side pages present the internal token to read them (see [the config table tour](#the-config-table-tour)).
- **The infra is in a separate repo.** Terraform, Grafana dashboards, ECS task definitions, deploy scripts, and the production-operations runbook live in [puzzleboss2-infra](https://github.com/benoc617/puzzleboss2-infra). This repo only contains application code.
- **Most issues during a hunt are integration issues, not application bugs.** Google quota, Discord rate limits, sheets-add-on failures. Watch [TROUBLESHOOTING.md](TROUBLESHOOTING.md).

## Request flow

```mermaid
sequenceDiagram
    participant Browser
    participant Apache
    participant PHP as PHP frontend
    participant Gunicorn
    participant MySQL
    participant Google
    Browser->>Apache: GET /index.php
    Apache->>PHP: REMOTE_USER header set by OIDC
    PHP->>Gunicorn: curl APIURI (server-side, localhost)
    Gunicorn->>MySQL: SELECT ...
    MySQL-->>Gunicorn: rows
    Gunicorn-->>PHP: JSON
    PHP-->>Apache: rendered HTML
    Apache-->>Browser: rendered page
    Browser->>Apache: fetch apicall.php?apicall=...
    Apache->>PHP: same flow, PHP curls API
    Note over Browser,Google: The Flask API is never reached directly<br/>from the browser in production — PHP<br/>(apicall.php) mediates every call.<br/>BigJimmy bot runs separately, polls<br/>Google Sheets and writes activity via the API.
```

## The components you operate

| Component | What it is | Where it lives | Notes |
|---|---|---|---|
| Web UI | Apache + PHP | inside the app container/server | What users see |
| API | Gunicorn + Flask | same container as Apache, Gunicorn bound to `0.0.0.0:5000` | Not routed by the load balancer — PHP mediates browser → API via `apicall.php`. Reachable inside the VPC (Prometheus, the utility server). The API trusts its callers, so keep `:5000` VPC-only. |
| BigJimmy bot | Watches every active puzzle's Google Sheet for edits, auto-assigns solvers to whichever puzzle they're working on, marks idle puzzles abandoned, and updates `sheetcount` / `lastsheetact` metadata used by the UI | `[program:bigjimmybot]` in supervisord | Enabled in production; disabled in the local dev stack (flip `autostart=true` in `docker/supervisord.conf`) |
| MySQL | The database | RDS in prod, container locally | Schema in [`scripts/puzzleboss.sql`](../scripts/puzzleboss.sql) |
| OIDC cache | Session storage for mod_auth_openidc | Redis (`OIDCRedisCacheServer`); see [REDIS_MIGRATION.md](../REDIS_MIGRATION.md) for migration history | Hard failure = login broken |
| Response cache | `/all` endpoint cache (the hot path) | same Redis backend — two structures: the `/all` JSON blob (15s TTL) plus the write-through `puzzleboss:lastact` hash | Soft failure = falls through to DB. `/allcached` is a deprecated alias. |
| MediaWiki | Team wiki | separate container, shares auth | Optional |
| PuzzBot | AI chat assistant (`puzzbot.php` → `POST /v1/query`, Google Gemini) | inside the API process; its search indexes are built in the container at start | Optional; read-only. See [PuzzBot](#puzzbot) |
| Observability stack | Loki + Grafana + Prometheus | separate EC2 in infra repo | See [observability](#observability) |

## The config table tour

Edit configuration through the **Configuration Management** page (`/config.php`, gated by the `puzztech` priv) — long values like `bookmarklet_js` and `GEMINI_SYSTEM_INSTRUCTION` are textareas there. There's no need to touch MySQL directly; the UI is the supported path. The full key list and descriptions are loaded from [`www/config.php`](../www/config.php) (the `$keyDescriptions` array) — that's the canonical reference.

**Upgrading an existing database.** Schema changes ship as idempotent migrations run through `POST /migrate/<name>` (with the internal token). After deploying a build that includes them, run any you have not yet: `add_config_secret_flag` (secret flag column), `add_newuser_id_column`, `drop_newuser_password_column` and `add_newuser_provisioned_at` (the passwordless signup flow; without these `POST /account` and `GET /finishaccount` step 2 fail on a pre-migration database), `add_activity_puzzle_time_index`, `add_activity_solver_time_index`. `GET /migrate` lists what the running build knows about.

**Secrets are protected API-side.** Secret values come back as `********` from `GET /config` and `GET /huntinfo`. Which keys count as secret: any key with its **🔒 secret flag** set (the checkbox next to each key on the Configuration Management page — use it when you add a sensitive key whose name doesn't scream "secret"), plus any key whose name matches `API_KEY`/`SECRET`/`PASSWORD`/`TOKEN`/`WEBHOOK`/`COOKIE` or `SERVICE_ACCOUNT_JSON` (those are always redacted — their 🔒 shows locked). The Configuration Management page still shows real values — it authenticates to the API with the internal token from `puzzleboss.yaml` (`API.INTERNAL_TOKEN`). If the admin page shows `********` instead of a value you know is set, the token is missing — see [TROUBLESHOOTING.md](TROUBLESHOOTING.md#config-admin-page-shows--for-secret-values--signup-gate-rejects-the-right-password). Upgrading an existing database: run `POST /migrate/add_config_secret_flag` once to add and backfill the flag column.

Below are the keys you'll actually touch, grouped:

### Annual / per-hunt

| Key | Action |
|---|---|
| `TEAMNAME` | Display name |
| `HUNT_FOLDER_NAME` | Drive folder for this year's puzzle sheets |
| `BIGJIMMY_AUTOASSIGN` | Set `true` for hunts where you want auto-assignment |
| `hunt_domain` | Domain of the hunt website (for the bookmarklet) |
| `bookmarklet_js` | The bookmarklet itself. **Expect to rewrite this every hunt** — it scrapes puzzle title, slug, and round name out of the hunt site's DOM, and every hunt's site is different (different selectors, different window globals like `window.initialTeamState`, sometimes a totally different framework). Test as soon as the hunt site is up. Edit via the **Configuration Management** page (the `bookmarklet_js` field is a textarea). |

### Integration toggles

| Key | Effect when `true` |
|---|---|
| `SKIP_GOOGLE_API` | Disables all Google Drive/Sheets — puzzles get no sheets |
| `SKIP_PUZZCORD` | Disables Discord |
| `ALLOW_USERNAME_OVERRIDE` | **Test mode** — `?assumedid=` works. Lives in `puzzleboss.yaml`, not this table; the table row is ignored. Keep `"false"` (or absent) in production. |
| `REDIS_ENABLED` | Enables the `/all` response cache |
| `GOOGLE_ACCOUNT_CHANGES_DISABLED` | The app refuses to create, delete or re-password Google Workspace **accounts**; sheets and folders still work. Set on the [test environment](#trying-a-change-before-production), whose solver table is a copy of real people. Leave it unset in production. |

### Bot tuning

| Key | What |
|---|---|
| `BIGJIMMY_THREADCOUNT` | Parallel sheet-polling threads (default 2) |
| `BIGJIMMY_GOOGLE_API_QPM` | Soft rate limit for Google API calls (default 55) |
| `BIGJIMMY_QUOTAFAIL_DELAY` / `BIGJIMMY_QUOTAFAIL_MAX_RETRIES` | Backoff on 429s |
| `BIGJIMMY_ABANDONED_TIMEOUT_MINUTES` | When to mark idle puzzles abandoned |

## Common admin tasks

### Reset for a new hunt

`scripts/reset-hunt.py` uses `mysqldump` against the production DB and reads credentials from `puzzleboss.yaml`. It must run somewhere with both: a route to the database, and that yaml file present. Developer laptops don't have network access to a production RDS; ephemeral app containers don't have a sensible home for backups.

**\[Prod, this team\]** The infra side provisions the utility server with both: it clones this repo to `/canadia/puzzleboss2/` and fetches `puzzleboss.yaml` from Secrets Manager when the server is built. See [puzzleboss2-infra OPERATIONS.md → Reset Hunt for New Event](https://github.com/benoc617/puzzleboss2-infra/blob/main/OPERATIONS.md#reset-hunt-for-new-event) (private repo) for the exact invocation, IAM policy, and backup location — that's the canonical runbook.

**\[Other teams\]** Run on whatever long-lived jump/admin host you maintain alongside production, with a `puzzleboss.yaml` containing the production DB credentials placed next to a checkout of this repo.

What the script does:

- Backs up the database to `scripts/backups/<timestamp>/` via `mysqldump`.
- Drops and recreates the database, restoring only the `solver`, `privs`, `config` and `tag` tables — you don't need to re-onboard people year to year.
- Everything else is gone: puzzles, rounds, activity, hints, botstats, and pending signups (anyone mid-signup must register again).

It connects with the same TLS rules as the app (`MYSQL.SSL` / `SSL.VERIFY` in `puzzleboss.yaml`) and works with either the MySQL or the MariaDB command-line client. Resetting an already-empty hunt works: the two CSV archives are written empty. The full dump includes stored routines, so the database user must own them (true when it loaded `puzzleboss.sql` itself) or hold `SHOW_ROUTINE`.

Then in the **Configuration Management** UI (`/config.php`):

- Update `HUNT_FOLDER_NAME` to the new Drive folder (e.g. `Hunt 2027`).
- Update `hunt_domain` to the new hunt site domain.
- Rewrite `bookmarklet_js` to match the new hunt site's DOM — see the per-hunt config table above. This almost always needs to change. Test it against the new hunt site as soon as the site is up.
- Update the **Puzzcord Bot Settings** keys (`hunt_begins`, `hunt_ends`, `timezone`, `hq_room`, `scrape_url`, `scrape_cookie`, the `wifi_*` keys). The reset preserves them, so they otherwise carry last year's values; restart `puzzcord-bot` afterwards, since it reads them at startup.

### Add an admin

Open the **Accounts Management** page (`/accounts.php`, requires `puzztech` priv). Each solver has clickable **PT** (puzztech) and **PB** (puzzleboss) priv columns — click to toggle. `puzzleboss` is the admin role for puzzle/round operations; `puzztech` is the technical-admin role for editing config, managing users, and granting privs.

### Recover from a lost / departed admin account

If every `puzztech` admin has left the team (or was deactivated upstream in OIDC), nobody can use the Accounts Management UI to grant a new one. You need direct MySQL access:

```sql
-- Find the solver who should become the new admin
SELECT id, name, fullname FROM solver WHERE name='new-admin-username';

-- Promote them (upsert: works whether they already had a privs row or not)
INSERT INTO privs (uid, puzztech, puzzleboss) VALUES (<id>, 'YES', 'YES')
  ON DUPLICATE KEY UPDATE puzztech='YES', puzzleboss='YES';
```

The same approach works if a former admin's account needs to be **demoted** for hygiene (set both columns to `'NO'`) — though that can also be done from the UI by any remaining `puzztech` admin.

### Bulk-import solvers

`POST /solvers` with a JSON body — see Swagger at `/apidocs` for the schema. For bigger imports, write a one-off script that hits the API.

### Run a data migration

When the application code introduces a schema or data change, it ships with a migration module under [`migrations/`](../migrations/) (see [`scripts/migrations/README.md`](../scripts/migrations/README.md) for the migration system).

```bash
# List available migrations
curl http://localhost:5000/migrate

# Run one
curl -X POST http://localhost:5000/migrate/<name>
```

Migrations are idempotent. Production-style: backup first (`mysqldump`), then run.

`POST /migrate/<name>` is an admin-token-gated endpoint: when `ADMIN_TOKEN_ENFORCE=true` in the config table, add `-H "X-PB-Internal-Token: <API.INTERNAL_TOKEN>"` to the curl or it returns 403. (When enforcement is off — the default — tokenless calls are allowed but logged.)

### Edit the Apps Script add-on

The add-on code lives in the `GOOGLE_APPS_SCRIPT_CODE` config value. Updating it only affects **new** puzzle sheets. When the tracked sheet template is in use (`PUZZLE_SHEET_TEMPLATE_ID` set), new sheets are copies of that template, so after saving new code press **Build / refresh tracked template** just below it on `config.php`, or new sheets keep getting the old code. Existing sheets keep the code they have. Full details in [apps-script-deployment.md](apps-script-deployment.md).

### Sheet tracking and the tracked template

Google lets one user create only about 25 Apps Script projects an hour (then `429 RESOURCE_EXHAUSTED`), and Puzzleboss does everything as one impersonated user. Before a hunt, build the tracked template once (**Build / refresh tracked template** under `GOOGLE_APPS_SCRIPT_CODE` on `config.php`): new puzzle sheets are then copies that already carry the tracker, and no project is created per sheet. Sheets that end up without the tracker anyway (`sheetenabled=0`) are retried by bigjimmy a few per pass (`BIGJIMMY_ACTIVATION_RETRIES_PER_PASS`, default 2), backing off after a 429. The `puzzleboss_sheet_tracking_*` metrics count template copies, activations, failures, 429s and fallbacks; the Grafana alerts "Sheet tracking activation failed" (critical) and "Apps Script project creation rate-limited" (warning) watch the logs. See [apps-script-deployment.md](apps-script-deployment.md#the-per-user-creation-quota-why-there-is-a-template).

New sheets are laid out Metadata, Summary, Work (1000 rows), plus the hidden `_pb_activity`; the Summary tab is where a solver joining a puzzle looks first, and is not counted in the sheet count. After deploying a change to that layout or to the add-on code, save the current `scripts/puzzle_tools_addon_latest.gs` into `GOOGLE_APPS_SCRIPT_CODE` and press **Rebuild from scratch**. Copies of an older template get the missing tabs added at creation anyway. See [apps-script-deployment.md](apps-script-deployment.md#sheet-layout).

## Observability

The production observability stack runs on a dedicated EC2 instance, configured via Terraform in the infra repo. The current host details (IP, SSH port, instance ID) live there — don't hardcode them here.

### What it gives you

| Tool | Purpose | Where |
|---|---|---|
| **Grafana** | Dashboards, alerting | served from the obs host |
| **Loki** | Centralized logs, queried via LogQL | ECS containers ship via FireLens + Fluent Bit |
| **Prometheus** | Metrics, scraped from `/metrics` | scrapes the app container |

### Log labels to know

- `service=bigjimmy` — bot logs
- `service=puzzleboss` — Apache + Gunicorn logs (web + API)
- `service=mediawiki` — wiki container
- `service=puzzcord` — Discord daemon (if shipping there)

A typical query:

```logql
{service="puzzleboss"} |= "ERROR" | json
```

### Useful metrics

Two endpoints, two sets of metrics:

- **Flask `/metrics`** (`prometheus_flask_exporter`) carries only API request metrics: rates, latencies and status codes per endpoint.
- **`metrics.php`** carries the bot, cache and puzzcord counters from the `botstats` table, each prefixed `puzzleboss_` (so `bigjimmy_loop_iterations_total` is scraped as `puzzleboss_bigjimmy_loop_iterations_total`). Dev: `http://localhost/metrics.php`. Prod: `/pb/metrics.php` on the task, scraped by Prometheus over the VPC; the load balancer blocks it from the internet.

The `metrics.php` counters include:

- `bigjimmy_loop_iterations_total` — increments every bot loop; flat means the bot is stuck or stopped
- `bigjimmy_loop_time_seconds` — total time for last bot iteration
- `bigjimmy_quota_failures` — counter for Google 429s
- `bigjimmy_loop_puzzle_count` — puzzles processed last loop
- Cache counters — `cache_hits_total`, `cache_misses_total` (hit rate during a hunt should be >90%), `cache_invalidations_total` (structural mutations), `cache_rebuild_lock_contentions_total`, `cache_write_through_failures_total`, `cache_cold_start_backfills_total`. See the **redis-cache** Grafana dashboard, which also shows Redis-native metrics (memory, evictions, keyspace hit rate) from `redis_exporter`.
- `puzzcord_members_active_anywhere` — gauge of currently-active solvers

The `botstats` table also holds historical metric data — `METRICS_METADATA` in the config table defines what's exposed.

### PuzzBot

PuzzBot is the chat page in the navigation bar. It answers from four places, and never changes anything:

| Source | What it can answer | Needs |
|---|---|---|
| The hunt database | Status, rounds, who is on what, tags, a solver's own history | `GEMINI_API_KEY`, `GEMINI_MODEL`, `GEMINI_SYSTEM_INSTRUCTION` |
| The wiki | Team knowledge, how-tos, people's user pages | `WIKI_URL`, `WIKI_CHROMADB_PATH`; `WIKI_NAMESPACES` picks the namespaces (default `0,2`: main and `User:`) |
| This repository's code and docs | How the tools work, how to use the web UI or the Discord bot, how to call the API | On unless `REPO_INDEX_ENABLED=false`. `REPO_INDEX_PUZZCORD_REF` (a branch or commit) adds the puzzcord bot's code |
| The operations runbooks | Deploys, scaling, alerts, backups | Production image only, and only for users with the `puzztech` priv |

Other keys: `GEMINI_THINKING_LEVEL` (default `low`; higher levels reason more and answer more slowly) and `GEMINI_EMBEDDING_MODEL` (changing it needs `scripts/wiki_indexer.py --full`). A change to the model, thinking level or system instruction takes effect within 30 seconds, with no deploy. To turn PuzzBot off, blank `GEMINI_MODEL`.

Things to know when operating it:

- **Conversations live in the browser tab.** The page keeps the last 20 messages and sends them with each question; "New conversation" clears them, and so does closing the tab. The server stores nothing.
- **The indexes are rebuilt at every start.** A background thread indexes the wiki and then the repository when the API starts, so for the first few minutes after a deploy PuzzBot may say it finds nothing in the wiki or the code. Nothing needs backing up.
- **API questions get a link.** When a question is about the REST API, the answer ends with a link to the Swagger page (`/apidocs/`), which every logged-in user can open.
- **It can only read what the code-search rule allows.** It cannot open the live `puzzleboss.yaml`, key files or backups; see "PuzzBot code search" under Security notes in [CLAUDE.md](../CLAUDE.md).

### Display settings solvers choose for themselves

These are per browser (stored in the browser, not the database), set from the controls at the top of the main page. There is nothing to administer, but people will ask:

- **Dark mode** is under **Advanced**: Auto, On or Off. Auto, the default, is dark while the sun is down at a city guessed from the browser's time zone (Boston for US Eastern, San Francisco for US Pacific), so two people in different zones can see different themes at the same moment. It applies to every page except the signup pages.
- No spoilers, sort by status, solved rounds, hidden tags, column mode, scroll speed and the solve sounds are in the same place.

## Deployment

Deployment is automated via GitHub Actions in this repo. Pushing to `main` builds new container images. The actual ECS rollout is triggered manually from the **Deploy** workflow (or via the deploy script in the infra repo). Both workflows scan the image for vulnerabilities and stop on a High or Critical one that has a fix available; a Build that fails the scan leaves the running image in place. The infra repo's OPERATIONS.md ("Deploy vulnerability gate") covers fixing a finding, recording a reviewed exception, and the emergency override. See [`.github/workflows/`](../.github/workflows/) for the workflow definitions.

The prod image's apt layer comes from a registry build cache, so it does not pick up Debian security updates (PHP, Apache, OpenSSL, or zlib and glibc from the Python base image) on its own. To ship one, bump `ARG APT_REFRESH` in `Dockerfile.prod` to today's date, push, and deploy; the rebuilt layer runs `apt-get upgrade` before `install`. ECR scans each pushed image; the infra repo's OPERATIONS.md ("Image scan findings") shows how to read the results.

For local/Docker development, no deployment — just `docker-compose up`.

### Trying a change before production

The production deployment has an on-demand **test environment** at `https://test.<domain>/pb/`: the production image built from any branch, behind the same Google login, with its own database. Discord, the Redis cache, BigJimmy and the signup pages are off; Google sheets and folders are on and land in a "Puzzleboss TEST" Drive folder. Every page carries a "TEST ENVIRONMENT" banner. It is normally stopped, and the URL answers 503 until you start it.

**From the GitHub web UI:** open the repository's **Actions** tab → **Test environment** in the left-hand list → **Run workflow**. Leave "Use workflow from" on `main`, then fill in:

| Field | Value |
|---|---|
| `action` | `up` to build and start, `down` to stop, `status` to see whether it is running |
| `ref` | The branch, tag or commit to build (for `up`) |
| `seed` | `keep` (default) leaves the test database as it was; `people` gives an empty hunt with production's solvers and config; `full` copies all of production and switches Google off |

**From the command line:**

```bash
gh workflow run test-env.yml -f action=up -f ref=my-branch            # about five minutes
gh workflow run test-env.yml -f action=up -f ref=my-branch -f seed=people
gh workflow run test-env.yml -f action=status
gh workflow run test-env.yml -f action=down                           # when finished
gh run watch                                                          # follow the run
```

It needs write access to the repository. There is one environment, so a second `up` replaces whatever branch was there. It stops itself every night at 09:00 UTC, and a test build can never become the production image. Leave it down during a hunt: it shares the database server with production. The infra repo's OPERATIONS.md ("Test environment") has the details, including first-time setup and what each seed mode does with Google.

## Backups

`scripts/reset-hunt.py` makes a timestamped backup before wiping, into `scripts/backups/<timestamp>/`: one full-database dump, individual dumps of the four preserved tables (solver, privs, config, tag), and two CSVs — `puzzle_view.csv` and `activity.csv` — that are the readable archive of the hunt, with puzzle and solver names resolved so they still make sense after the tables behind them are wiped. On the utility server it then gzips those and uploads them to `s3://puzzleboss-hunt-backups/db/<timestamp>/`, because the local copies sit on a root volume that a rebuild discards. The upload happens before anything destructive and aborts the reset if it fails; `--skip-s3-backup` opts out. It also snapshots the Prometheus data volume first (EBS snapshot tagged `Purpose=hunt-telemetry-archive`; `--skip-tsdb-snapshot` to opt out, `--tsdb-snapshot-only` to take just the snapshot right after a hunt). Off EC2 both steps are skipped. After restoring the preserved tables it calls `POST /cache/flush` (`--api-url`, else `$PUZZLEBOSS_API_URL`, else `API.APIURI` from `puzzleboss.yaml`) to drop the `/all` blob and the `lastact` hash; if the API is unreachable it prints the curl to run by hand. Skipping that leaves the previous hunt's last-activity times on the new hunt's puzzle ids. The two CSVs from every reset are downloadable by puzztech users from the **Hunt Archives** box on `admin.php`; the SQL dumps deliberately are not. For ad-hoc backups:

```bash
mysqldump -u puzzleboss -p puzzleboss > backup_$(date +%Y%m%d_%H%M%S).sql
```

**A dump is a credential, not just data.** The `config` table contains `SERVICE_ACCOUNT_JSON`, the Google Workspace service account key with Domain-Wide Delegation, so a copy of it is equivalent to full control of the Google domain. It also holds the Gemini API key, the reCAPTCHA secret, the Slack and Discord webhooks, `ACCT_PASSWORD`, the hunt-site `scrape_cookie` and `wifi_password`, and the `solver` table has real names and Discord ids. Keep dumps encrypted, do not put one in the repo or a shared drive, and shred local copies when you are done. The S3 bucket is configured so the utility server can write backups but never read one back, and restoring is an admin action.

These reset backups exist to reach back past a reset, for example recovering last year's data or a config table the reset replaced. For an unexpected loss during normal operation the first answer is an RDS snapshot or point-in-time restore, which only reaches back about three days. Restore procedure and the S3 bucket's protections are documented in the infra repo runbook under [Backup sensitivity and the restore path](https://github.com/benoc617/puzzleboss2-infra/blob/main/OPERATIONS.md#backup-sensitivity-and-the-restore-path).

In production, RDS automated backups handle PITR. Snapshot before any large migration.

## Off-season

Between hunts:

- Keep the app + DB running (cheap) so signups still work and solvers can find old data.
- Or scale ECS service `desiredCount` to 0 (see infra repo) and bring back up a few weeks before the next hunt.
- Keep an eye on Google quota — DWD service-account keys don't expire but the JSON can be rotated. The `SERVICE_ACCOUNT_JSON` config value is what to update.

## What's normal during a hunt

- BigJimmy will occasionally hit 429s. As long as `bigjimmy_quota_failures` isn't climbing fast, it's fine — backoff handles it.
- Sheet add-on deploys rate-limit when many puzzles are created without the tracked template (Google's per-user limit on Apps Script project creation). Build the template before the hunt; bigjimmy retries sheets that were missed, and `POST /puzzles/activate_all` does a bounded batch (it stops at the first 429 and reports what remains).
- Some puzzles end up "Abandoned" when solvers idle on them. That's the `BIGJIMMY_ABANDONED_TIMEOUT_MINUTES` setting doing its job.
- The `/all` endpoint is the hot path during heavy traffic; it caches transparently and a hit rate over 90% with the default 15s TTL is normal. The `lastact` field in each puzzle is always current — it comes from the write-through `puzzleboss:lastact` Redis hash and is not subject to the 15s TTL.

## What's not normal

Anything in [TROUBLESHOOTING.md](TROUBLESHOOTING.md). Read it before the hunt starts.
