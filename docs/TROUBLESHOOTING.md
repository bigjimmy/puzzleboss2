# Troubleshooting

For when something is broken **right now**. Symptoms are indexed first; pick the closest match and follow the diagnosis steps.

For broader background on how the system is wired, see [OPERATIONS.md](OPERATIONS.md).

## Identify your environment first

Puzzleboss is **infrastructure-agnostic**: the same app code runs anywhere that provides Apache+PHP, Python/Gunicorn, and MySQL. Before following any diagnosis below, decide which of these two contexts you're in — the commands differ:

- **Production**: a hosted deployment with a real container orchestrator or VM, real OIDC, real MySQL, centralized logs. This team runs it on **AWS ECS Fargate with RDS** and ships logs to **Loki/Grafana**, but that's one example. Other valid setups include Kubernetes, ECS on EC2, Nomad, a single VM with systemd, bare-metal Docker, etc. Where this doc says "check ECS task health" or "query Loki," translate to the equivalent in your stack — "is the container running on its host" and "wherever your logs go." Production runbook for *this team's* ECS setup lives in [puzzleboss2-infra](https://github.com/benoc617/puzzleboss2-infra).
- **Local dev**: the Docker stack from [docker/README.md](../docker/README.md) — four compose services (`app`, `mysql`, `redis`, and a short-lived `ssl-setup` helper) on a developer machine. OIDC is bypassed via `?assumedid=`; MySQL runs in a sibling container; logs go to stdout via `docker-compose logs`.

Throughout this doc, commands are tagged:

- **\[Prod\]** — for production deployments. ECS-specific paths are examples; substitute your orchestrator.
- **\[Dev\]** — for the local Docker stack only.
- *(untagged)* — applies to both, or to the application layer regardless of where it runs.

## How to triage anything

```mermaid
flowchart TD
    A[Something is wrong] --> B{Can users load the site?}
    B -->|No| C[Auth or web tier]
    B -->|Yes, but it's broken| D{API working?}
    D -->|"GET /apidocs is broken"| E[API tier - Gunicorn / Flask]
    D -->|API works| F{Bot working?}
    F -->|"No new activity"| G[Bot / Google]
    F -->|Bot works| H{Database?}
    H -->|"Slow / errors"| I[Database tier]
    H -->|"Looks fine"| J[Integration: Discord, Drive, email]
```

The first question is always: **can I reach the API?** Hit `/apidocs` (or `GET /huntinfo`). If that works, the application is alive — narrow from there.

## Quick reference: where to look

| Symptom area | First place to look |
|---|---|
| Login / SSO broken | OIDC cache (Redis), Apache error log, IdP status |
| Web UI 502 / 504 | Gunicorn process alive? container restart loop? |
| API errors | Container stdout/stderr (`docker logs puzzleboss-app` / `docker-compose logs app` — supervisord routes Gunicorn there), or your aggregated log stream (this team: `service=puzzleboss` in Loki) |
| Bot not assigning | bot logs (this team: `service=bigjimmy` in Loki), `puzzleboss_bigjimmy_quota_failures` from `metrics.php` |
| Sheets not created | `SKIP_GOOGLE_API`, service account creds, Drive quota |
| Add-on not appearing | Apps Script API enabled? DWD scopes? See [apps-script-deployment.md](apps-script-deployment.md) |
| Discord channels not created | puzzcord daemon up? `SKIP_PUZZCORD`? |
| Signup emails not arriving | `MAILRELAY` reachable? `REGEMAIL` valid? |

---

## Symptoms

### Web UI returns 502 / 503 / 504

The Apache → Gunicorn proxy is broken. The app container is up but Gunicorn inside it isn't responding, or the container itself is unhealthy.

**\[Prod\]** Check the container's health in your orchestrator (ECS task status, `kubectl get pods`, `systemctl status`, etc.). Pull recent logs from your aggregator (Loki: `{service="puzzleboss"}`, or your equivalent). If the container is crash-looping, the orchestrator's events will say why.

**\[Dev\]**
```bash
docker-compose ps
docker-compose logs --tail=200 app
docker exec puzzleboss-app supervisorctl status
```

Common causes (apply to both):

- Gunicorn workers crashed. Look in the container's stdout/stderr (`docker logs puzzleboss-app` or `docker-compose logs app`) for stack traces — supervisord routes Gunicorn output there. **\[Dev\]** restart with `docker-compose restart app`; **\[Prod\]** trigger a redeploy or restart the task/pod.
- A worker is stuck. `gunicorn_config.py` defines a worker timeout — but if it's holding the DB lock, you'll see slow responses before timeouts.
- MySQL is unreachable. Check next symptom.

### "Database connection failed" / API 500s with MySQL errors

The app can't open or maintain a connection to MySQL.

**\[Prod\]** Check the database's health in whatever you use to run it (RDS console, your VM's `systemctl status mysql`, your Kubernetes DB pod, etc.). Verify network reachability from the app host — firewall rules, security groups, VPC routing.

**\[Dev\]**
```bash
docker exec puzzleboss-app python -c "
from pblib import refresh_config; refresh_config()"
# Should print no errors
```

Common causes:

- `MYSQL.HOST` in `puzzleboss.yaml` doesn't resolve or isn't reachable from the app host.
- **\[Prod, RDS-style managed DB\]** Network policy doesn't allow the app's IPs to reach port 3306.
- TLS errors: an `SSL:` block alone encrypts without checking the certificate, and the CA file is not read. With `MYSQL.SSL.VERIFY: true`, `MYSQL.SSL.CA` must point at a valid bundle (for AWS RDS, refresh from <https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem>; for other managed services see their docs; for self-managed, regenerate or check expiry) **and** `MYSQL.HOST` must be a name on the server certificate. `TLS/SSL error: Hostname verification failed` means it isn't: a CNAME to an RDS endpoint fails this check, so use the endpoint name or drop `VERIFY`. `scripts/reset-hunt.py` follows the same rules for `mysql`/`mysqldump`.
- **\[Dev\]** `TLS/SSL error: No such file or directory` means the SSL certs volume is out of sync or the `ssl-setup` container failed (`docker-compose logs ssl-setup`). Fix with `docker-compose down -v && docker-compose up --build`.

### Solvers can't log in (SSO / OIDC)

This is a **\[Prod\]**-only symptom — the local dev stack doesn't run OIDC. If you're using `?assumedid=` and it's not working, look at `ALLOW_USERNAME_OVERRIDE` and the URL parameter spelling.

In production, the OIDC session cache is a hard dependency for `mod_auth_openidc`. If Redis is down, every login fails with 401 or 400.

- Verify the cache service is running and reachable from **both** the puzzleboss app and the mediawiki container (they share sessions). The port is `6379` (Redis) on the service-discovery name you configured (`redis.puzzleboss.local` in this team's deployment).
- Check Apache OIDC error output in your log aggregator. With Loki: `{service="puzzleboss"} |= "oidc"`. With other aggregators: filter the app's stderr/access logs by "oidc".
- If users are randomly logged out, the cache may be evicting sessions. Check cache memory pressure.
- If only the wiki is broken but Puzzleboss works (or vice versa), the cache backend is up but one container can't reach it. Check networking between containers and the cache service.

### BigJimmy bot isn't assigning solvers

The bot is running but not detecting activity, or detecting it but not assigning. Cascade through these checks:

1. **Is the bot running?** The bot runs under supervisord in both production and the dev Docker image.

   **\[Dev\]** `docker exec puzzleboss-app supervisorctl status bigjimmybot` — should say `RUNNING`. The bot is **disabled by default in dev**; flip `autostart=true` in `docker/supervisord.conf` and rebuild.

   **\[Prod\]** Shell into the app container however your infra does it, then `supervisorctl status bigjimmybot`. Enabled by default in production images.

2. **Is the loop iterating?** Hit `metrics.php` (dev: `http://localhost/metrics.php`; the bot counters are not on Flask `/metrics`) and grep for `puzzleboss_bigjimmy_loop_iterations_total` — should be increasing. If not, the bot is stuck — restart it via `supervisorctl restart bigjimmybot`.

3. **Is `BIGJIMMY_AUTOASSIGN=true` in the config table?** Default is `false`.

4. **Is Google reachable and the service account valid?** Grep `metrics.php` for `puzzleboss_bigjimmy_quota_failures`. Steadily climbing = you're getting 429s; the bot will back off. A wall of 4xx/5xx in the logs means credentials are bad — check `SERVICE_ACCOUNT_JSON` and `SERVICE_ACCOUNT_SUBJECT` config values.

5. **Are the sheets actually getting activity?** Open the sheet in your browser as a hunt admin and check the hidden `_pb_activity` sheet. If empty, the Apps Script add-on isn't running — see next symptom.

6. **Is one sheet in failure cooldown?** When reading a sheet's `_pb_activity` tab fails 3 times in a row, the bot deletes and recreates the tab. After 6 failures it stops reading that sheet for 30 minutes, then tries again. Grep the bot log for `Attempting _pb_activity repair` and `repair did not help` (the start of a cooldown; the per-loop `in failure cooldown` skip line is debug-level, invisible at `LOGLEVEL` 3). A Google outage or network blip (5xx, timeouts, exhausted quota retries) doesn't count toward either unless some sheet's `_pb_activity` read succeeded in the last 5 minutes — which also covers the first minutes after the bot starts. It logs `not counting toward repair` instead, so an outage can't wipe every sheet's tab.

### Apps Script add-on not appearing on new puzzle sheets

The "Puzzle Tools" menu should appear when an admin opens a fresh puzzle sheet. On first open it reads **❗️ Puzzle Tools (click me!)**: choose **Enable for this spreadsheet** to get the full **🧩 Puzzle Tools** menu. That is normal and per person; edit tracking (a simple `onEdit` trigger) should not depend on it.

- **API not enabled:** in GCP, ensure the Apps Script API (`script.googleapis.com`) is enabled.
- **DWD scopes missing:** the service account needs `https://www.googleapis.com/auth/script.projects` in Workspace Admin DWD config. See [apps-script-deployment.md](apps-script-deployment.md#service-account-setup).
- **Activation failed for one specific sheet:** look in API logs for "activate_puzzle_sheet_via_api" errors.
- **`RESOURCE_EXHAUSTED` / `EXHAUSTED retries creating script` in the logs:** Google's per-user limit on Apps Script project creation (about 25 an hour). Build the tracked template from `config.php` so new sheets need no project creation; bigjimmy retries the sheets that were missed, with backoff. See [apps-script-deployment.md](apps-script-deployment.md#deployment-fails-with-429-rate-limit).
- **Template mode on but a new sheet has no menu:** look for `Could not copy tracked sheet template` in the API log (the template was deleted or is unreadable, so the sheet was made the old way). Press **Rebuild from scratch** under `GOOGLE_APPS_SCRIPT_CODE` on `config.php`.
- **Bulk-fix existing puzzles:** `POST /puzzles/activate_all` against the API. It works for about 30 seconds and stops at the first 429, reporting the rest in `remaining`. **\[Dev\]** `curl -X POST http://localhost:5000/puzzles/activate_all`. **\[Prod\]** call the same endpoint at your internal API URL, or shell into the app container and use `localhost:5000`.
- **`GOOGLE_APPS_SCRIPT_CODE` empty:** the config value must contain the add-on JS source. See [apps-script-deployment.md](apps-script-deployment.md).

### New puzzle creation fails

The endpoint runs 6 sub-steps (DB row → Drive folder check → sheet copy → add-on deploy → activity-sheet init → Discord channel). Any one can fail.

- **Stuck after a partial creation:** check the `temp_puzzle_creation` table — there may be an orphan row.
  ```sql
  SELECT * FROM temp_puzzle_creation;
  DELETE FROM temp_puzzle_creation WHERE code='<code>';
  ```
- **"Drive quota exceeded":** rare but possible if creating hundreds of sheets in a short window. Wait or use a different service-account project.
- **Discord step fails but everything else succeeds:** non-fatal in many setups; the puzzle is created but no channel. Check puzzcord logs.

### Discord channels not being created (or rounds not announced)

- Set `SKIP_PUZZCORD=true` temporarily to isolate whether Discord is the cause of a broader issue.
- `PUZZCORD_HOST` / `PUZZCORD_PORT` reachable from the app container? `nc -zv $PUZZCORD_HOST $PUZZCORD_PORT`.
- puzzcord daemon itself crashed? It's a separate service — restart per its own docs.

### Signup emails not arriving

```bash
# Check that the app can resolve and reach MAILRELAY:
docker exec puzzleboss-app python -c "
import smtplib
s = smtplib.SMTP('YOUR_MAILRELAY_VALUE', 25, timeout=5)
print(s.noop())
s.quit()
"
```

- DNS issue: `MAILRELAY` doesn't resolve. Use an FQDN or IP, or set up `/etc/hosts` / search domains.
- Network blocked: outbound port 25 is blocked from your network. Many cloud providers (AWS, GCP) block this by default — open a support ticket or use a relay that accepts a different port.
- Mail going to spam: check `REGEMAIL` is a real, deliverable `From:` address, and that the relay isn't filtering you.

### Solver says their one-time password doesn't work

How the one-time password works: `GET /finishaccount/<code>` step 2 creates the Google account with a random password flagged `changePasswordAtNextLogin`, emails it, and shows it once in the browser. Puzzleboss never stores it.

- **They have two password emails:** only the most recent one is valid. Clicking the verification link again reissues a new password (and the email says so). Any earlier one is dead.
- **They reloaded the page and got "set up moments ago":** the same code won't reissue more than once every 10 minutes (`PROVISION_COOLDOWN_MINUTES` in `pbrest.py`). The password from the earlier email is still the valid one. Wait out the cooldown and click the link again if it's truly lost.
- **They already signed in once and set a real password, then clicked the link again:** the step reports "Google account already set up" and nothing changes. Their real password stands. A forgotten real password is a Google admin-console reset, not a Puzzleboss operation.
- **The verification code has expired (48 hours):** the `newuser` row is gone; they register again. If the Google account already exists from the first attempt, the new code's step 2 reissues a password on it rather than failing.
- **The page said "we couldn't email this to you":** the browser was the only copy. Fix `MAILRELAY` (see above) and have them click the link again after the cooldown to get a reissue by email.

### Signup says "Account created, but email delivery failed"

The registration was saved but the verification email never went out. The code that finishes signup reaches the solver only by email: no page or API shows it, because it is what proves they own the address. Fix `MAILRELAY` (see [Signup emails not arriving](#signup-emails-not-arriving)), delete the pending registration on `accounts.php`, and have them register again. If that's impossible, a puzztech can read the code from the database (`SELECT code FROM newuser WHERE username='<u>' ORDER BY id DESC LIMIT 1`) and send `<ACCT_URI>?code=<code>` to the address the solver registered with, through some channel other than this mail relay. Never send it to a different address.

### `/all` is slow or returning stale data

The cache layer is Redis. `/all` is the hot-path endpoint and caches transparently; `/allcached` is a deprecated alias that hits the same code.

- **Cache miss every time:** check that `REDIS_ENABLED=true` and `REDIS_HOST` / `REDIS_PORT` are correct. If not, the endpoint falls through to a DB query (soft failure — slow but works).
- **Cache hits but stale:** TTL is 15 seconds for the `/all` blob. Invalidation is allowlist-gated: only structural field changes (`STRUCTURAL_PUZZLE_FIELDS`: status, name, round_id, answer, ismeta) plus create/delete/round operations invalidate the blob; xyzloc, comments, sheetcount, and solver assignment intentionally ride the TTL. The `lastact` field per puzzle is always current — it comes from the write-through `puzzleboss:lastact` Redis hash and is never stale regardless of TTL. A `SET NX` rebuild lock prevents stampedes on concurrent misses. See [CLAUDE.md → Caching rules](../CLAUDE.md#caching-rules).

### Web UI loads but data looks wrong

- Hard-refresh the browser — the page's scripts (Vue and the components, all served from this app, none from a CDN) are cached by the browser.
- Compare against `GET /all` or `GET /huntinfo` from the API directly. If the API is correct but the UI is wrong, it's a frontend caching issue or a JS error (open browser devtools console).

### A page is dark (or light) when the user expects the other

Dark mode is a per-browser setting: main page → **Advanced** → Dark mode (Auto / On / Off). Auto follows sunset and sunrise at a city guessed from the browser's time zone, so it changes during the day and differs between people. Choose On or Off to pin it. The signup pages are never dark. If a single page ignores the setting, it is missing the `theme.js` script tag in its `<head>` (see the styling rules in [CLAUDE.md](../CLAUDE.md)).

### PuzzBot gives no answer, or says it can't find anything

- **An error on every question (`GEMINI_… not configured`):** `GEMINI_API_KEY`, `GEMINI_MODEL` and `GEMINI_SYSTEM_INSTRUCTION` must all be non-empty. A blank `GEMINI_MODEL` is the off switch. A model name Google has retired fails the same way; check the API log for the Gemini error.
- **Knows the hunt but nothing from the wiki or the code:** the indexes are rebuilt in the background at every API start and take a few minutes. Look for `index_wiki` and `index_repos` in the API log. If the wiki index stays empty, `WIKI_URL` is wrong or unreachable from the container.
- **Doesn't know something on a wiki page outside the main and `User:` namespaces:** add the namespace number to `WIKI_NAMESPACES` and restart the API.
- **Forgets what was just said:** conversation history is held by the PuzzBot page, per browser tab. Other API callers get one-off answers unless they send `history` themselves (see `swag/postquery.yaml`).
- **Slow:** lower `GEMINI_THINKING_LEVEL`.
- **Won't answer an operations question for an admin:** the runbooks are only in the production image and only for `puzztech` users.

### Activity feed is empty / not updating

The activity feed shows entries from the `activity` table. Check:

1. `GET /activity` returns recent rows? If yes, it's a frontend issue.
2. Is the bot running? It writes activity rows whatever `BIGJIMMY_AUTOASSIGN` says; that flag gates only auto-assignment.
3. Sheet `_pb_activity` populating? See [Apps Script add-on](#apps-script-add-on-not-appearing-on-new-puzzle-sheets).
4. `ACTIVITY_SOURCES` config value matches the database ENUM on `activity.source`? Adding a source to the config without an `ALTER TABLE` will cause inserts to fail silently.

### "Permission denied" / 403 errors in the UI

- The user isn't in the `solver` table — they need to sign up via `ACCT_URI`, or be added manually.
- For admin pages: the user needs a row in `privs` (`puzzleboss` or `puzztech`). See [OPERATIONS.md](OPERATIONS.md#add-an-admin).
- `REMOTE_USER` not being set by Apache — check the OIDC config.

### Config admin page shows `********` for secret values / signup gate rejects the right password

The API redacts config secrets unless the caller presents the internal token, and it fails closed when the token is missing. Set `API.INTERNAL_TOKEN` in `puzzleboss.yaml` (generate with `openssl rand -hex 32`) — or the `INTERNAL_TOKEN` env var — and restart the API and Apache. The same token must be visible to both the Flask API and the PHP pages (they read the same yaml file, so one entry normally covers both).

### Random workers throwing tracebacks about integer IDs

If you see `TypeError` involving an ID, or comparison silently failing between `"101"` and `101`, run the `normalize_solver_ids` migration: `POST /migrate/normalize_solver_ids`. **\[Dev\]** `curl -X POST -H "X-PB-Internal-Token: <API.INTERNAL_TOKEN>" http://localhost:5000/migrate/normalize_solver_ids`. **\[Prod\]** call the same endpoint at your internal API URL with the same header — `POST /migrate/*` is token-gated, and without it production returns 403.

This normalizes legacy string solver IDs in JSON columns to integers. The application code handles both, but the migration eliminates the type mismatch entirely. See [CLAUDE.md](../CLAUDE.md#integer-id-convention) for context.

---

## "Everything seems broken at once" — diagnostic order

When multiple symptoms hit simultaneously, work outside-in:

1. **Network reachability.** Can you reach the public URL at all? If no → DNS, load balancer, firewall, or VPC issue. **\[Prod\]** that's your infra layer (this team: check the infra repo; other teams: check whichever component you front the app with).
2. **Container / process health.** Are the app containers / processes running? **\[Prod\]** check your orchestrator (ECS console, `kubectl get pods`, `systemctl status`, etc.). **\[Dev\]** `docker-compose ps`.
3. **Database.** Can the app open a MySQL connection? If the DB host is sick, everything else looks sick.
4. **Cache.** OIDC requires the cache. If the cache is sick, logins break — but Puzzleboss itself still works for already-authenticated sessions.
5. **External APIs.** Google or Discord rate-limiting can spike error logs but doesn't take the core app down.

## When to bail and call for help

- You see data loss or corruption in the DB. Stop, snapshot, ask before restoring.
- The hunt is starting in <2 hours and the system is down. Don't try a big migration or schema change — get to a known-good state, even a degraded one (`SKIP_GOOGLE_API=true`, `SKIP_PUZZCORD=true`, OIDC disabled with `ALLOW_USERNAME_OVERRIDE=true` in `puzzleboss.yaml` as a desperate fallback — the config-table row is ignored) and come back to the integrations.
- You're about to `git reset` or rewrite history because the deploy is broken. Read [CLAUDE.md's git rules](../CLAUDE.md#git-workflow) first — there's almost always a safer way.

## Where to dig deeper

- **Application logs \[Prod\]:** wherever you ship container stdout. This team ships to Loki with labels `service=puzzleboss` (web/API + Apache) and `service=bigjimmy` (bot); your team may ship to CloudWatch, Datadog, ELK, or a plain disk log. Same labels/streams either way.
- **Application logs \[Dev\]:** `docker-compose logs app` (Gunicorn goes to container stdout/stderr), or `/var/log/apache2/error.log` inside the container for Apache.
- **Metrics:** Flask `/metrics` (API requests) and `metrics.php` (bot, cache and puzzcord counters, prefixed `puzzleboss_`), scraped to Prometheus, charted in Grafana — applies to both environments if Prometheus is wired up. See [OPERATIONS.md → Useful metrics](OPERATIONS.md#useful-metrics).
- **Infra-level issues** (orchestrator, load balancer, managed DB, security groups, DNS) are out of scope for this doc — that's your hosting layer. For *this team's* ECS-on-AWS setup specifically, the operations runbook is in [puzzleboss2-infra](https://github.com/benoc617/puzzleboss2-infra).
