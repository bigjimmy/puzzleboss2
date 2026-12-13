# Puzzleboss Testing

This directory contains unit tests for puzzleboss components using pytest and mocking.

## Setup

Install test dependencies:

```bash
pip install -r requirements-dev.txt
```

## Running Tests

Run all tests:
```bash
pytest
```

Run specific test file:
```bash
pytest tests/test_bigjimmybot.py -v
```

Run specific test class:
```bash
pytest tests/test_bigjimmybot.py::TestSolverLookup -v
```

Run specific test:
```bash
pytest tests/test_bigjimmybot.py::TestSolverLookup::test_get_solver_id_by_name_found -v
```

Run with coverage report:
```bash
pytest --cov=bigjimmybot --cov-report=html
# Open htmlcov/index.html to see coverage report
```

## Test Structure

- **tests/test_bigjimmybot.py**: Core unit tests for bigjimmybot.py
  - `TestTimestampParsing`: Timestamp conversion functions
  - `TestSolverLookup`: Solver ID lookup with mocked API
  - `TestActivityProcessing`: Sheet activity processing and assignment logic
  - `TestFixtureValidity`: Validation of fixture data

- **tests/test_bigjimmybot_extended.py**: Extended unit tests for bigjimmybot.py
  - `TestRecordSolverActivity`: Activity recording with timestamps
  - `TestAssignSolverToPuzzle`: Solver assignment via pblib
  - `TestFetchLastSheetActivity`: Sheet activity queries
  - `TestUpdateSheetCount`, `TestCheckAbandonedPuzzle`: Metadata updates
  - `TestPuzzleProcessing`, `TestEdgeCases`: Processing pipeline
  - `TestGetDbConnection`: Connection management
  - `TestFetchSheetInfoErrorHandling`, `TestFetchSheetInfoProbe`: Hybrid sheet probing

- **tests/test_pblib_id_types.py**: ID type normalization tests for pblib.py
  - Tests every pblib function that accepts an ID parameter with both `int` and `str` input
  - Verifies SQL parameters are always `int`, never `str`
  - Guards the integer ID convention (see CLAUDE.md)

- **tests/test_pblib_solver_assignment.py**: Solver assignment behavior tests for pblib.py
  - `TestAssignSolverTypeNormalization`: solver_id stored as int in JSON
  - `TestUnassignSolverTypeNormalization`: unassign handles int/string input
  - `TestAssignUnassignsFromOldPuzzle`: cross-puzzle reassignment
  - `TestAssignSolverHistoryType`: solver_history JSON integrity
  - `TestAssignStatusTransition`: puzzle status changes on assignment

- **tests/test_rate_limiter.py**: Google API rate limiter tests
  - `TestRateLimiterBasics`: Acquire timing and slot spacing
  - `TestRateLimiterConfig`: QPM configuration
  - `TestRateLimiterThreadSafety`: Concurrent access
  - `TestDefaultQpmConstant`: The default QPM constant stays under Google's quota

- **tests/test_security_fixes.py**: Security-hardening regression tests
  - `TestUpdatePuzzleFieldAllowlist`: `update_puzzle_field` rejects non-allowlisted fields
  - `TestAllowUsernameOverrideYamlOnly`: `?assumedid=` override honors the config gate
  - `TestRefreshConfigNonFatal`: config-refresh failures raise instead of exiting the process

- **tests/test_config_redaction.py**: Config secret redaction and internal-token tests for pblib.py
  - `TestIsSecretConfigKey`: which key names the heuristic counts as secret (patterns + explicit list; `RECAPTCHA_SITE_KEY` deliberately not)
  - `TestFlagAuthority`: the config.secret flag is the authority, name heuristic the fallback — flag-only, heuristic-only, and neither; unflagging a pattern-matched key never unredacts; `secret_keys` classification
  - `TestRedactConfig`: sentinel masking, response-shape preservation, empty-value passthrough
  - `TestInternalToken`: fail-closed when unconfigured, env-over-yaml precedence, constant-time compare

- **tests/test_pbcachelib.py**: Redis cache library tests (MagicMock client, no Redis needed)
  - Fail-safe contract (cache disabled / Redis raising → safe no-op/None)
  - lastact hash semantics, single-HGETALL guard, corrupt-entry resilience
  - `SET NX` rebuild lock, invalidate-counts-botstat, init retry/latch
  - Transition logging (working→down→recovered) and the new cache counters

- **tests/test_pblib_cache.py**: pblib cache-facing logic
  - `STRUCTURAL_PUZZLE_FIELDS` invalidation allowlist
  - `log_activity` write-through (no-op when Redis off; serialized row when live)
  - `serialize_activity` (datetime → ISO)

- **tests/fixtures/**: JSON fixtures for test data
  - `solver_*.json`: Sample solver API responses
  - `puzzle_data.json`: Sample puzzle data
  - `sheet_activity_*.json`: Sample sheet activity data

## Testing Philosophy

These are **unit tests** that mock external dependencies:
- ✅ Mock database access (`@patch` on `bigjimmybot._get_db_connection` and the pblib/bigjimmybot DB helper functions like `get_solver_by_name_from_db`, `update_puzzle_field`, `log_activity`)
- ✅ Mock Google API calls
- ✅ Use JSON fixtures for test data

This allows testing business logic without requiring:
- ❌ Running Flask API server
- ❌ Running MySQL database
- ❌ Google API credentials

## Adding New Tests

1. Create fixtures in `tests/fixtures/` if needed
2. Add test class/methods to appropriate test file
3. Use `@patch` to mock external dependencies
4. Run tests to verify: `pytest tests/test_yourfile.py -v`

## Future Work

Areas not yet covered by unit tests:
- pbgooglelib.py Google API integration (beyond the rate limiter)
- pbllmlib.py `process_query` end to end against a real model (covered so far: embedding-model config, wiki search scoring, conversation-history validation, thinking level)

## Added September 2026

| File | Covers |
|---|---|
| `test_account_provisioning.py` | Passwordless signup: `generate_temp_password`, the create / reissue / leave-alone decision in `provision_new_google_user`, that passwords are never logged, and the registration email copy. |
| `test_finishaccount.py` | The `/finishaccount` step-2 state machine end to end through Flask's test client: cooldown, slot release on failure, `email_error` / `reissued` / `temp_password` propagation, code expiry. |
| `test_admin_gate.py` | Every `@admin_token_gated` route returns 403 with enforcement on and no token, and only warns with enforcement off. |
| `test_pbrest_allowlists.py` | The SQL-identifier allowlists in pbrest reject unknown parts with 400 before any SQL runs, and track the schema. |
| `test_backup_archives.py` | `/backups*` only ever serve the two CSV archives, never the SQL dumps beside them. |
| `test_reset_hunt_helpers.py` | `reset-hunt.py`'s pure helpers: the mysql batch-output unescaper, password redaction, and the mysql/mysqldump TLS flags for MySQL and MariaDB clients. |
| `test_migrations.py` | Migration discovery and the idempotence of the newuser migrations. |
| `test_embedding_model.py`, `test_wiki_scoring.py` | Gemini embedding-model config and wiki search scoring. |
| `test_bigjimmybot_queue.py` | The bigjimmybot worker loop: it blocks instead of busy-waiting on an empty queue, and a puzzle that raises still calls `task_done`, so `join()` returns. |
| `test_round_completion.py` | `check_round_completion`: a round is Solved exactly when it has metas and all are solved, and goes back to New when it stops qualifying. |
| `test_swagger_specs.py` | The rendered OpenAPI spec is well-formed (catches a mis-indented swag YAML that flasgger would silently serve). |
| `test_pbmail_config.py` | `pbmail_inbox.py` reads the same yaml keys as pblib, with the `INTERNAL_TOKEN` env var winning, and the token reaches the request. |

## Added October 2026

| File | Covers |
|---|---|
| `test_audit_hardening.py` | The audit's remaining high findings: secret values never logged on `POST /config`, 404 for a missing puzzle, a socket timeout on the Google HTTP client, row locking on JSON read-modify-writes, and bigjimmybot's handling of a Google outage (transient errors don't trigger tab repair or cooldown). |

## Added December 2026

| File | Covers |
|---|---|
| `test_mysql_tls_options.py` | `pblib.mysql_tls_options`: no `SSL` block is a plain connection; an `SSL` block is TLS required with the CA withheld; `VERIFY` adds identity verification and the CA; `VERIFY` without `CA` raises; client cert/key pass through. |
| `test_llm_history.py` | `/v1/query` conversation history (shape validation, the 20-message and 4000-character caps, starting on a user turn, seeding the chat) and `GEMINI_THINKING_LEVEL` resolution. |
| `test_repo_search.py` | PuzzBot's code search: the one rule for what may be indexed and read (never `puzzleboss.yaml`, never outside the repository), honest line numbers, restricted sources hidden unless vouched for, and the `/v1/query` flag-plus-token gate. |
| `test_wiki_namespaces.py` | `WIKI_NAMESPACES` parsing and one page-list request per namespace, with pagination and exclusions. |
| `test_sheet_template.py` | The tracked sheet template: copying it (and clearing the copy's `_pb_activity`), the unchanged paths with `PUZZLE_SHEET_TEMPLATE_ID` unset, falling back when the template is unreadable, activation outcomes and the logged Google error on a 429, building and refreshing the template, step 3/4 skipping the Apps Script call for a copy, `activate_all`'s time budget and stop-at-429, and `POST /google/sheet_template`. |
| `test_sheet_summary_tab.py` | New puzzle sheets' tabs: Metadata, Summary, Work (1000 x 26), hidden `_pb_activity`. Plays each creation path's `batchUpdate` against a model of Google's tab ordering: a blank sheet, the template builder, copies of the current template, of a template built before the Summary tab, and of `SHEETS_TEMPLATE_ID` templates; the fallback when the tab read fails; and that the Summary tab is tracked like any other but not counted in `sheetcount`. |
| `test_bigjimmybot_activation_retry.py` | bigjimmy's self-healing activation retries: which puzzles are picked, the per-pass limit, the global backoff after a 429 (doubling, capped, cleared by a success) and the per-puzzle backoff after other failures. |

The API and UI suites and `style_snapshot.py` start by running `scripts/reset-hunt.py --skip-s3-backup --skip-tsdb-snapshot` against the stack's database. A failed reset aborts the run and prints the script's last 25 lines: the suites are the only place the reset script is exercised before it is used on a real hunt.

## Style snapshots (December 2026)

`scripts/style_snapshot.py` is a comparison tool, not a pass/fail test. It seeds a fixed hunt (every status, metas, a solved round, tags, hints), then for every page and dialog saves a screenshot and the computed style of every element, plus hover/focus states of the main controls.

```bash
# In the Docker stack (resets the hunt database):
docker exec puzzleboss-app python3 /app/scripts/style_snapshot.py --allow-destructive --out /tmp/style-snapshot
docker cp puzzleboss-app:/tmp/style-snapshot ./snap-after

# Or on GitHub: run the "Style snapshot" workflow on each ref and download the artifacts
gh workflow run style-snapshot.yml --ref my-branch          # add -f scheme=dark for the dark variant

# Then list what changed, grouped as "N x property: old -> new"
python3 scripts/style_snapshot_diff.py snap-before snap-after
```

Use it for any change to `www/pb-ui.css`: a refactor should come back `identical` on every page, and a deliberate change should show up as exactly the properties you meant to change. `--scheme dark` renders the dark theme (it pins the stored theme mode to `on`; `light` pins it to `off`), so each theme can be compared against itself across a change.
