# Apps Script Deployment System

## Overview

Puzzleboss deploys a customizable Apps Script add-on to puzzle sheets using the **Google Apps Script API**. This replaces the previous cookie-based `/scripts/invoke` method with a more maintainable, API-driven approach.

The deployed add-on provides:
- **Activity Tracking**: Records solver activity for bigjimmybot via hidden `_pb_activity` sheet
- **Puzzle Tools**: Grid manipulation (symmetry, crossword formatting, hex grids, tab creation)

## Architecture

```
Puzzle Creation Flow, template mode (PUZZLE_SHEET_TEMPLATE_ID set):
  addpuzzle.php (UI)  →  pbrest.py step 3  →  Drive files().copy of the tracked template
                                               ├── Bound script comes with the copy
                                               ├── _pb_activity emptied below its header
                                               └── step 4 skipped (already tracked)

Puzzle Creation Flow, per-sheet mode (key empty, the old behaviour):
  addpuzzle.php (UI)  →  pbrest.py step 4  →  pbgooglelib.try_activate_puzzle_sheet()
                                               ├── Creates container-bound Apps Script project
                                               ├── Deploys code from GOOGLE_APPS_SCRIPT_CODE config
                                               └── Creates hidden _pb_activity sheet

Activity Tracking Flow:
  User edits cell  →  Apps Script onEdit trigger  →  Writes to hidden _pb_activity sheet
                                                      (email, timestamp, num_sheets)
  bigjimmybot.py   →  get_puzzle_sheet_info_activity()  →  Reads via Sheets API
```

## Sheet layout

Every new puzzle sheet has these tabs, in this order:

| Tab | Sheet id (gid) | What it is |
|-----|----------------|------------|
| Metadata | 1 | Round, puzzle name, puzzle link, Discord channel. The puzzle's sheet link opens here (`#gid=1`). 7 x 2, no spoilers. |
| Summary | 3 | What someone joining the puzzle reads first, kept current by whoever is working it. A bold title, "Summary — keep this current", then four bold labels down column A with a wide, wrapped column B to write in: **Where we are**, **What we've tried**, **Stuck on / what we need**, **Next steps**. |
| Work | 0 | The working tab: 1000 rows x 26 columns, first row frozen. (It was 100 rows until December 2026, and puzzles ran off the end.) |
| `_pb_activity` | 2 in a template copy | Hidden; written by the `onEdit` tracker. |

The layout is applied by `create_puzzle_sheet_with_tracking()` whatever the new file came from. It reads the new file's tabs (one `spreadsheets.get`) and, in the same `batchUpdate` that fills in the Metadata tab, adds what is missing and adjusts what is there:

- a blank spreadsheet (no template configured): the default tab becomes Work; Metadata and Summary are added;
- a copy of the current tracked template: nothing to add;
- a copy of a tracked template built before the Summary tab existed, or of a `SHEETS_TEMPLATE_ID` template: the Summary tab is added between Metadata and Work, and Work is grown to 1000 rows (and to 26 columns if it has fewer). A Work tab that is already bigger is left alone, and a tab already named Summary is kept as it is and only moved into place.

So nothing depends on the template having been rebuilt. If the tab read fails, a copy is set up without adding a Summary tab (adding one that exists would fail the whole request) and the log says `Could not read the new sheet's tabs`. Sheets created before this change are not touched.

Edits on the Summary tab count as activity like edits anywhere else: `onEdit` records the editor without looking at which tab was edited.

**Sheet count.** `sheetcount` (the "#" column on `status.php`, "Sheet Count" on `editpuzzle.php`) is the `num_sheets` the tracker writes: every tab except `_pb_activity` and, since the Summary tab was added, except Summary. A new sheet therefore still shows 2 (Metadata and Work) and goes up by one for each tab a solver adds, as before. The subtraction is in the add-on (`scripts/puzzle_tools_addon_latest.gs` and the built-in tracker in `pbgooglelib.py`), so it only happens on sheets that carry the updated code: see the rollout note under [Building or Refreshing the Template](#building-or-refreshing-the-template). The Revisions-API fallback leaves Summary out of its own count the same way.

## Configuration

### Database Config Values

| Key | Description | Default |
|-----|-------------|---------|
| `GOOGLE_APPS_SCRIPT_CODE` | The Apps Script code to deploy (JavaScript) | Falls back to simple onEdit tracker |
| `GOOGLE_APPS_SCRIPT_MANIFEST` | The appsscript.json manifest | Default V8 runtime config |
| `PUZZLE_SHEET_TEMPLATE_ID` | Drive id of the tracked template new sheets are copied from. Set by **Build / refresh tracked template** | Empty: per-sheet Apps Script projects |
| `PUZZLE_SHEET_TEMPLATE_SCRIPT_ID` | The template's bound script, so a refresh can push new code without creating a project | Empty |
| `BIGJIMMY_ACTIVATION_RETRIES_PER_PASS` | Untracked sheets bigjimmy retries per pass (see [Self-healing](#self-healing-bigjimmy-retries)) | `2`; `0` turns retries off |

## The per-user creation quota (why there is a template)

Every Google call Puzzleboss makes acts as one impersonated user (`SERVICE_ACCOUNT_SUBJECT`). Google throttles Apps Script `projects.create` per user: in a load exercise against production on 2026-12-13 it accepted about 25 creations within roughly an hour, then answered every further one with `429 RESOURCE_EXHAUSTED: Resource has been exhausted (e.g. check quota).` A hunt creates far more sheets than that in its first hours. Each refused sheet was left with no tracker and no `_pb_activity` tab, on the quota-heavy Revisions API, for good.

Copying a spreadsheet that already has the bound tracker (Drive `files().copy`) copies the script too, and does not count against that quota: in the same exercise 40 copies in 4 minutes were all accepted while `projects.create` was being refused, and a human edit in a copy wrote its row into the copy's own `_pb_activity`. So, once a tracked template is built, every new puzzle sheet is a copy of it and no Apps Script API call is made per sheet.

`PUZZLE_SHEET_TEMPLATE_ID` takes precedence over `SHEETS_TEMPLATE_ID`. With it empty, sheet creation is exactly as before.

### Add-on Code

The add-on code is stored in the `GOOGLE_APPS_SCRIPT_CODE` database config value:

**Current Implementation** (based on **dannybd/sheets-puzzleboss-tools**)
- Puzzle-solving utilities (symmetry, formatting, tab creation, hex grids, delete blank rows)
- Hidden sheet-based activity tracking (writes to `_pb_activity` sheet)
- Admin debug tools
- ~400 lines of JavaScript
- No user authorization required (simple triggers can write to sheets)
- Reference source: `scripts/puzzle_tools_addon_latest.gs`

## Deployment

### Automatic Deployment (New Puzzles)

When a new puzzle sheet is created via `addpuzzle.php` or the API, Puzzleboss automatically:

1. **Creates the sheet** via Drive/Sheets API. In template mode this is a copy of the tracked template; the per-puzzle setup (name, folder, Metadata tab, Summary tab, Work tab, domain sharing; see [Sheet layout](#sheet-layout)) is the same as for any template copy. The copy's `_pb_activity` is then emptied below the header row: the template is private, but if anyone ever edited it, the `onEdit` trigger would have recorded them there, and every copy would credit them with activity on every new puzzle. One `values.clear` per sheet rules that out.
2. **Deploys the add-on** via `try_activate_puzzle_sheet()`, unless the sheet is a template copy (step 4 then records it as tracked and moves on):
   - Creates a container-bound Apps Script project
   - Pushes the code from `GOOGLE_APPS_SCRIPT_CODE` config
   - Initializes spreadsheet metadata
3. **Registers the puzzle** in the database (`sheetenabled=1` when tracked)

If the template cannot be copied (deleted, or the impersonated user lost access), the sheet is created the old way and step 4 activates it per sheet; the log says `Could not copy tracked sheet template`. Rebuild the template.

### Building or Refreshing the Template

On the **Configuration Management** page (`/config.php`, puzztech only), under `GOOGLE_APPS_SCRIPT_CODE`, press **Build / refresh tracked template**. It calls `POST /google/sheet_template` (admin-token-gated; the PHP tier attaches the token after its puzztech check):

- With no template stored, it builds one: a spreadsheet in the impersonated user's own My Drive, shared with no one, with the Metadata (sheet id 1), Summary (sheet id 3) and 1000-row Work (sheet id 0) tabs of the [sheet layout](#sheet-layout), the hidden warning-protected `_pb_activity` tab (sheet id 2) with headers, and one bound script carrying the current `GOOGLE_APPS_SCRIPT_CODE` and manifest. That is a single `projects.create`; if Google is refusing creations the button reports a 429 and nothing is stored, so try again later. Both ids go into `PUZZLE_SHEET_TEMPLATE_ID` and `PUZZLE_SHEET_TEMPLATE_SCRIPT_ID`.
- With a template stored, it pushes the current code to the template's script (`updateContent` only, no creation quota). Do this after every change to `GOOGLE_APPS_SCRIPT_CODE`. If the script cannot be updated it builds a new template instead.
- **Rebuild from scratch** always builds a new template. The old one is left in Drive (not deleted).

Copies made before a refresh keep the code they were copied with.

**After deploying the Summary tab change** (or any later change to the tabs the builder creates): paste the current `scripts/puzzle_tools_addon_latest.gs` into `GOOGLE_APPS_SCRIPT_CODE` and save, then press **Rebuild from scratch**. The new code is what keeps the Summary tab out of the sheet count, and the new template has the Summary tab and the 1000-row Work tab built in. Until then nothing breaks: copies of the old template still get the Summary tab and the bigger Work tab at creation (see [Sheet layout](#sheet-layout)), but with the old add-on code their sheet count reads one higher (3 for a new sheet instead of 2). A plain **Build / refresh tracked template** updates the code but not the template's tabs.

To turn template mode off, clear `PUZZLE_SHEET_TEMPLATE_ID`.

### Self-healing (bigjimmy retries)

A sheet whose activation failed stays on the Revisions API with `sheetenabled=0`. At the end of each pass over the puzzles, bigjimmybot retries activation on up to `BIGJIMMY_ACTIVATION_RETRIES_PER_PASS` (default 2) unsolved puzzles with `sheetenabled=0` and a sheet, newest first, one attempt each. The first 429 ends the pass and pauses all retries for 5 minutes, doubling on each further 429 up to an hour; a success clears the pause. Any other failure backs off that one puzzle, 10 minutes doubling up to 6 hours. A success sets `sheetenabled=1`. Retries call `projects.create`, so they share the per-user quota; in template mode new sheets do not use it, which leaves it to the retries.

### Manual Deployment (Existing Sheets)

To deploy the add-on on existing sheets that are missing it:

```bash
# Deploy to puzzles missing the add-on
curl -X POST "http://localhost:5000/puzzles/activate_all"
```

`activate_all` is bounded so it finishes inside the 60-second worker timeout: newest puzzles first, no new activation after about 30 seconds, at most two attempts per Google call, and it stops at the first 429. Whatever it did not reach is returned in `remaining` / `remaining_names` (with `rate_limited: true` if Google refused); bigjimmy retries those in the background, so there is no need to call it in a loop.

### Updating the Add-on Code

To change the add-on code deployed to new sheets, open the **Configuration Management** page (`/config.php`, requires `puzztech` priv), find `GOOGLE_APPS_SCRIPT_CODE` (it's a textarea — long content is supported), and paste the new code.

**Important**: Updating the config only affects **new puzzle sheets**, and in template mode only after you press **Build / refresh tracked template** (see above). Existing sheets keep the version they have; `POST /puzzles/activate_all` only reaches sheets with no tracker at all.

## Requirements

### Service Account Setup

The Apps Script API deployment requires:

1. **Domain-Wide Delegation** enabled for the service account
2. **Authorized scopes** in Google Workspace Admin Console:
   ```
   https://www.googleapis.com/auth/drive
   https://www.googleapis.com/auth/spreadsheets
   https://www.googleapis.com/auth/script.projects
   ```

3. **Apps Script API enabled** in Google Cloud Console:
   ```
   https://console.cloud.google.com/apis/api/script.googleapis.com
   ```

### Config Values

In the **Configuration Management** page (`/config.php`): paste the JSON key file contents into `SERVICE_ACCOUNT_JSON`, and set `SERVICE_ACCOUNT_SUBJECT` to the Workspace admin email the service account should impersonate.

## How It Works

### Step 1: Create Container-Bound Script

Uses `script.googleapis.com/v1/projects:create` with `parentId` set to the sheet ID:

```python
script_service.projects().create(body={
    "title": "Puzzle Tools",
    "parentId": sheet_id,
}).execute()
```

This creates a script **bound to the spreadsheet**, visible in Extensions → Apps Script.

### Step 2: Push Code

Uses `script.googleapis.com/v1/projects/{scriptId}:updateContent`:

```python
script_service.projects().updateContent(
    scriptId=script_id,
    body={
        "files": [
            {"name": "Code", "type": "SERVER_JS", "source": addon_code},
            {"name": "appsscript", "type": "JSON", "source": manifest},
        ]
    }
).execute()
```

The code includes:
- `onInstall(e)`: Runs when the add-on is first bound to the sheet
- `onOpen(e)`: Creates the "Puzzle Tools" menu. The first time a person opens a sheet, Google runs it without authorization (`authMode == NONE`), so it shows only **❗️ Puzzle Tools (click me!)** with one item, **Enable for this spreadsheet**. Choosing it (and authorizing, if Google asks) loads the full **🧩 Puzzle Tools** menu. Solvers have to do this themselves; nothing in Puzzleboss can do it for them. The activity tracker should not need it: `onEdit` is a simple trigger, which Google runs for every editor without authorization, and it writes only to the same spreadsheet. (Not yet confirmed by an edit made before enabling: in the 2026-12-13 test the tester enabled the menu first.)
- `onEdit(e)`: Tracks editor activity by writing to hidden `_pb_activity` sheet
- Tool functions: Grid manipulation, formatting, tab creation, hex grids, etc.

### Step 3: Initialize Activity Tracking

Pre-creates a hidden `_pb_activity` sheet via Sheets API:
- Hidden from the UI
- Warning-protected (users see a warning if they try to manually edit)
- Contains headers: `editor`, `timestamp`, `num_sheets`
- The `onEdit` trigger writes one row per editor, updated in place on each edit

## Monitoring

### Bigjimmybot Integration

Bigjimmybot reads activity from the hidden `_pb_activity` sheet:

```python
# Read activity from hidden sheet
info = get_puzzle_sheet_info_activity(sheet_id)
# Returns: {"editors": [{solvername, timestamp}, ...], "sheetcount": N}

# Falls back to legacy Revisions API for old sheets without add-on
info = get_puzzle_sheet_info_legacy(sheet_id)
# Slow, high quota usage, fallback only for pre-add-on sheets
```

### Metrics

Track add-on deployment via:
- Puzzle database: `puzzle.addon_activated` is 1 once the add-on has been deployed to that sheet, and `puzzle.sheetenabled` is 1 once bigjimmybot has confirmed the hidden `_pb_activity` sheet is being written. `drive_id` is set for every sheet and says nothing about the add-on.
- Developer metadata: Query for `PB_SPREADSHEET` keys
- Logs: Search for "Apps Script API activation complete"
- Botstats counters, exported by `www/metrics.php` as `puzzleboss_<name>` (written to the database by whichever process did the work, so API-side failures are counted too):
  - `sheet_tracking_template_copies_total`: new sheets copied from the tracked template
  - `sheet_tracking_activations_total`: per-sheet activations that succeeded (creation, `activate_all`, bigjimmy retries)
  - `sheet_tracking_activation_failures_total`: activations that gave up
  - `sheet_tracking_rate_limited_total`: 429 / `RESOURCE_EXHAUSTED` answers from the Apps Script API
  - `sheet_tracking_fallbacks_total`: new puzzles left on the Revisions API because activation failed

### Alerts

Two Grafana alerts (defined in the infra repo, not here) watch the API logs: **Sheet tracking activation failed** (critical), on the step 4 line `Sheet tracking activation failed`, and **Apps Script project creation rate-limited** (warning), on the Apps Script 429 lines such as `EXHAUSTED retries creating script`. Those lines now carry Google's error text; keep their wording if you edit the code that logs them. With template mode on, neither should fire during normal creation; if they do, check that `PUZZLE_SHEET_TEMPLATE_ID` is set and the template still exists.

## Troubleshooting

### Add-on Not Appearing in Menu

**Symptoms**: New puzzle sheet created but "Puzzle Tools" menu doesn't appear

First check it isn't the normal first-open state: a menu named **❗️ Puzzle Tools (click me!)** means the script is there and the person has not chosen **Enable for this spreadsheet** yet (see `onOpen` above). Only a sheet with no Puzzle Tools menu at all has a problem.

**Causes**:
1. Script deployment failed (check logs for errors)
2. Apps Script API not enabled in GCP
3. Service account lacks `script.projects` scope in DWD
4. User hasn't triggered `onOpen` (reload the sheet)

**Fix**:
```bash
# Check logs for activation errors (production: query Loki; local Docker: Gunicorn logs go to container stdout)
docker logs puzzleboss-app 2>&1 | grep "activate_puzzle_sheet_via_api"

# Manually re-deploy to all sheets missing the add-on
curl -X POST "http://localhost:5000/puzzles/activate_all"
```

### Activity Tracking Not Working

**Symptoms**: Puzzle sheet has add-on but bigjimmybot doesn't detect activity

**Causes**:
1. `_pb_activity` sheet not being written to (check with admin if they have access)
2. User email not extractable (runs as "unknown")
3. Bigjimmybot using wrong tracking method (legacy Revisions API instead of hidden sheet)

**Fix**:
```bash
# Check if hidden _pb_activity sheet exists and has data
# Use service account to read the sheet:
# Sheets API: spreadsheets.values.get(spreadsheetId, range="_pb_activity!A:C")
```

### Deployment Fails with 429 Rate Limit

**Symptoms**: Many sheets created at once, some fail activation; logs show `Rate limit creating script` and `EXHAUSTED retries creating script` with `RESOURCE_EXHAUSTED`.

**Cause**: Google's per-user limit on Apps Script project creation (about 25 an hour), not the per-minute Sheets quota. Retrying within a request does not help; the limit lasts on the order of an hour.

**Solution**: Build the tracked template (see [Building or Refreshing the Template](#building-or-refreshing-the-template)); new sheets then need no project creation. The sheets that already failed are retried by bigjimmy with backoff ([Self-healing](#self-healing-bigjimmy-retries)); `POST /puzzles/activate_all` can be called too but stops at the first 429. The in-call retry keys still apply to step 4 in per-sheet mode:

- `BIGJIMMY_QUOTAFAIL_MAX_RETRIES` (default `10`): attempts per Google call.
- `BIGJIMMY_QUOTAFAIL_DELAY` (default `5` seconds): pause between attempts.

### Script Code Too Large

**Symptoms**: Import fails with "Data too long for column 'val'"

**Solution**: Expand the `config.val` column to MEDIUMTEXT (16MB) if needed:

```sql
-- Expand column to support large add-on code
ALTER TABLE config MODIFY COLUMN val MEDIUMTEXT DEFAULT NULL;

-- Verify column size
SHOW CREATE TABLE config;
-- Should show: `val` MEDIUMTEXT DEFAULT NULL
```

## Reference

### Key Files

| File | Purpose |
|------|---------|
| `pbgooglelib.py` | Core library: `try_activate_puzzle_sheet()` / `activate_puzzle_sheet_via_api()`, `create_puzzle_sheet_with_tracking()`, `build_sheet_template()`, `refresh_sheet_template_script()`, `get_puzzle_sheet_info_activity()` |
| `pbrest.py` | REST API endpoints, calls activation during puzzle creation, `POST /google/sheet_template` |
| `bigjimmybot.py` | `_retry_sheet_activations()`: the self-healing retries |
| `scripts/puzzle_tools_addon_latest.gs` | Reference copy of puzzle tools add-on code |
| `scripts/test_apps_script_api.py` | Test script for end-to-end Apps Script API deployment |

### API Endpoints

- `POST /puzzles` - One-shot puzzle creation (runs all 6 steps internally, including sheet creation and add-on deployment)
- `POST /puzzles/stepwise` + `GET /createpuzzle/{code}?step=N` - Step-by-step puzzle creation (UI uses this)
- `POST /puzzles/activate_all` - Deploy add-on to puzzles currently missing it, within a time budget
- `POST /google/sheet_template` - Build or refresh the tracked template (admin-token-gated; body `{"rebuild": true}` forces a new one)

### Configuration Keys

Edit `GOOGLE_APPS_SCRIPT_CODE` and `GOOGLE_APPS_SCRIPT_MANIFEST` via the **Configuration Management** page (see [Updating the Add-on Code](#updating-the-add-on-code) above).

For diagnostic inspection only — check the deployed size:

```sql
SELECT `key`, LENGTH(val) AS size_bytes FROM config
WHERE `key` LIKE 'GOOGLE_APPS_SCRIPT%';
```

## Future Enhancements

- **Version control**: Track add-on code versions, allow rollback
- **A/B testing**: Deploy different add-on versions to different puzzles
- **Auto-update**: Periodically re-deploy add-on to existing sheets
- **Custom triggers**: Deploy time-based or onChange triggers (requires auth)
