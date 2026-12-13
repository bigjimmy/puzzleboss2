# Setting up Puzzleboss for your team

This guide is for a team adopting Puzzleboss for the first time. It walks through the choices you have to make and the integrations you have to set up to be ready for a hunt.

If you're inheriting an already-running system, you want [OPERATIONS.md](OPERATIONS.md) instead.

## What you're getting

```mermaid
flowchart TB
    subgraph Browser
      U[Solvers and admins]
    end
    subgraph Puzzleboss
      Web[Web UI<br/>Apache + PHP]
      API[REST API<br/>Gunicorn + Flask]
      Bot[BigJimmy bot<br/>activity tracker]
      DB[(MySQL)]
      Web --> API
      API --> DB
      Bot --> API
      Bot --> DB
    end
    subgraph External[External integrations - all optional]
      Google[Google Drive + Sheets]
      Discord[Discord via puzzcord]
      Mail[SMTP relay]
      OIDC[OIDC IdP for SSO]
      LLM[Gemini API]
    end
    U --> Web
    API --> Mail
    API --> Discord
    API --> Google
    API --> LLM
    Bot --> Google
    Web -.OIDC SSO.-> OIDC
```

Anything in *External* can be left off. Without Google you lose automatic puzzle-sheet creation and bot activity tracking. Without Discord you lose channel automation. Without SSO you need another way to set `REMOTE_USER` (or stay in test mode). Without Gemini you lose the natural-language query endpoint. The core puzzle-tracking functionality works with none of these.

## The setup path

1. [Decide where you're going to run it](#1-decide-where-youre-going-to-run-it)
2. [Stand up the application](#2-stand-up-the-application)
3. [Set the per-team config values](#3-set-the-per-team-config-values)
4. [Wire up Google (optional but recommended)](#4-google-integration)
5. [Wire up Discord (optional)](#5-discord-integration)
6. [Wire up email (optional, for account signup)](#6-email)
7. [Set up authentication for solvers](#7-authentication)
   - [Redis cache (optional but recommended)](#redis-cache-optional-but-recommended)
   - [reCAPTCHA on signup (optional)](#recaptcha-on-signup-optional)
8. [Onboard solvers](#8-onboard-solvers)
9. [Pre-hunt readiness check](#9-pre-hunt-readiness-check)

## 1. Decide where you're going to run it

| Option | When to choose | Pointer |
|---|---|---|
| AWS ECS (Fargate) | Reasonable scale, infra-as-code, multi-component, what this team runs | [puzzleboss2-infra](https://github.com/benoc617/puzzleboss2-infra) (private; ask the maintainers for access) |
| Single VM / EC2 | Small team, low overhead, OK with manual ops | [Standalone deployment](#standalone-deployment) below |
| Docker on a laptop | Local development, or running a tiny private hunt | [docker/README.md](../docker/README.md) |

Whatever you pick, the application code is the same — only the runtime environment differs.

### Standalone deployment

For a single-server install (EC2, VM, bare metal):

1. Clone this repo on the server.
2. Install prerequisites: Apache with PHP, Python 3.11 (the version the `requirements.txt` lock is compiled for), MySQL 8.x.
3. `pip install -r requirements.txt`
4. `mysql -u puzzleboss -p puzzleboss < scripts/puzzleboss.sql`
5. `cp puzzleboss-SAMPLE.yaml puzzleboss.yaml`, edit MySQL credentials, fix the `SSL:` block (the sample points at the Docker stack's CA with `VERIFY: true`: delete the block for a local MySQL without TLS, or point `CA` at your server's CA and keep `VERIFY: true` only if `HOST` is a name on its certificate; see [Notes for production MySQL](#rds)), and set `API.INTERNAL_TOKEN` to a fresh value (`openssl rand -hex 32`). The token lets trusted server-side pages (config admin, account signup) read config secrets, which the API otherwise redacts.
6. Run the API: `gunicorn -c gunicorn_config.py wsgi:app`
7. Configure Apache to serve the PHP frontend and set up `REMOTE_USER` auth (see step 7). Bind Gunicorn to localhost (`127.0.0.1:5000`); PHP talks to it server-side via `APIURI` in `puzzleboss.yaml`. Reverse-proxy `/apidocs`, `/flasgger_static`, and `/apispec_1.json` to Gunicorn if you want Swagger accessible — see [`docker/prod/apache-prod.conf`](../docker/prod/apache-prod.conf) for the reference config.

## 2. Stand up the application

Once you've picked an environment and brought up the containers/services, sanity-check it:

- `GET /apidocs` returns the Swagger UI
- `GET /solvers` returns a valid response. In the Docker dev stack this list contains `testuser` (created by `docker/docker-entrypoint.sh`, not the schema seed); on a standalone install the solver table starts empty, so expect `{"status": "ok", "solvers": []}` until you onboard someone (step 8)
- The web UI loads at the root URL

If any of that fails, go to [TROUBLESHOOTING.md](TROUBLESHOOTING.md) before continuing — there's no point configuring further if the basics aren't working.

## 3. Set the per-team config values

Most runtime configuration lives in the database `config` table, editable via the admin UI (`/config.php`) or directly via SQL. Here are the ones every new team needs to set:

| Key | What it does | Example |
|---|---|---|
| `TEAMNAME` | Display name shown in UI and signup emails | `Mystik Spiral` |
| `HUNT_FOLDER_NAME` | Google Drive folder where this hunt's puzzle sheets go | `Hunt 2027` |
| `DOMAINNAME` | Your team's domain | `mystik-spiral.org` |
| `BIN_URI` | Public URL of the Puzzleboss web UI | `https://pb.mystik-spiral.org` |
| `ACCT_URI` | Public URL of the account-signup page | `https://pb.mystik-spiral.org/account` |
| `ACCT_USERNAME` / `ACCT_PASSWORD` | Shared-credential login form in front of the signup page | pick something memorable |
| `LOGLEVEL` | 0 = emergency only, 5 = trace. Use 3 in production | `3` |
| `STATUS_METADATA` | JSON defining puzzle statuses, their emojis, and display order | (keep default unless you have strong opinions) |

Other keys are listed in [www/config.php](../www/config.php) with descriptions — that file is the authoritative reference.

For full hunt-readiness, you also want:

- `BIGJIMMY_AUTOASSIGN=true` — bot auto-assigns solvers based on sheet activity
- `BIGJIMMY_ABANDONED_TIMEOUT_MINUTES` — how long before an idle puzzle is marked abandoned (default 10)
- `ACTIVITY_SOURCES` — comma-separated valid sources (`puzzleboss,bigjimmybot,discord`). **Must match the `activity.source` ENUM in the database.**

## 4. Google integration

Skip this section if `SKIP_GOOGLE_API=true`. The system runs fine without Google, you just lose automatic sheet creation and bot activity tracking.

### Service account

1. In **Google Cloud Console**, create a service account and enable **Domain-Wide Delegation**.
2. Download the JSON key file.
3. In **Google Workspace Admin Console** → Security → API controls → Domain-wide delegation, authorize the service account's client ID with these scopes:

   ```
   https://www.googleapis.com/auth/drive
   https://www.googleapis.com/auth/drive.file
   https://www.googleapis.com/auth/drive.appdata
   https://www.googleapis.com/auth/drive.metadata.readonly
   https://www.googleapis.com/auth/spreadsheets
   https://www.googleapis.com/auth/admin.directory.user
   https://www.googleapis.com/auth/script.projects
   ```

   (The `script.projects` scope is required for the Apps Script add-on — see [apps-script-deployment.md](apps-script-deployment.md).)

4. In **Google Cloud Console**, enable the Apps Script API (`script.googleapis.com`).

### Store the credentials

In the **Configuration Management** page (`/config.php`, gated by `puzztech` priv):

- Paste the full JSON contents of the key file into `SERVICE_ACCOUNT_JSON` (it's a textarea).
- Set `SERVICE_ACCOUNT_SUBJECT` to the email of a Workspace admin the service account will impersonate via DWD (e.g. `admin@yourdomain.org`).
- Set `SKIP_GOOGLE_API` to `false`.

### Pick the sheets template

`SHEETS_TEMPLATE_ID` should be the Drive ID of a Google Sheet you want copied for every new puzzle. The default value is a placeholder — change it.

### Apps Script add-on

Set `GOOGLE_APPS_SCRIPT_CODE` to the contents of [`scripts/puzzle_tools_addon_latest.gs`](../scripts/puzzle_tools_addon_latest.gs). This gives every puzzle sheet activity tracking (via a hidden `_pb_activity` sheet) and solver tools (symmetry, grids, etc). Then press **Build / refresh tracked template** below it on `config.php`, so new puzzle sheets are copied from a template that already has the add-on instead of each needing its own Apps Script project (Google allows one user only about 25 of those an hour). See [apps-script-deployment.md](apps-script-deployment.md) for the full story.

### Hunt-folder structure on Drive

By default, Puzzleboss creates puzzle sheets in a single folder named `HUNT_FOLDER_NAME` inside the service account's Drive. If you want per-round subfolders, that's not a default behavior — handle it manually after the hunt.

## 5. Discord integration

Skip this section if `SKIP_PUZZCORD=true`.

Discord integration runs through a separate daemon called **puzzcord** ([github.com/dannybd/puzzcord](https://github.com/dannybd/puzzcord) — not in this repo). Puzzleboss connects to it via a TCP socket.

1. Stand up puzzcord according to its own docs.
2. In the **Configuration Management** page, set `SKIP_PUZZCORD=false`, `PUZZCORD_HOST` to the daemon's hostname, and `PUZZCORD_PORT` (default `3141`).
3. (Optional) Set `DISCORD_EMAIL_WEBHOOK` to a Discord webhook URL if you want hunt emails forwarded.

## 6. Email

Puzzleboss sends two kinds of mail, both during signup: the verification link, and then the one-time Google Workspace password once the link is clicked. Set:

| Key | Example |
|---|---|
| `MAILRELAY` | SMTP hostname or IP (FQDN not required — anything resolvable + reachable on port 25 works) |
| `REGEMAIL` | `From:` address for signup mail, e.g. `admin@mystik-spiral.org` |

`MAILRELAY` is plain SMTP, no auth, no TLS. Either run a relay locally or use an outbound-relay service (SES, SendGrid, etc.) that accepts unauthenticated submissions from your network.

## 7. Authentication

Puzzleboss authenticates users by reading the `REMOTE_USER` header set by the web server. It does **not** do password auth itself.

For production, you need something in front of Apache that sets `REMOTE_USER`. This team uses [`mod_auth_openidc`](https://github.com/OpenIDC/mod_auth_openidc) backed by Google as an OIDC provider — see [`docker/prod/apache-prod.conf`](../docker/prod/apache-prod.conf) for the reference config. Anything that ends up setting `REMOTE_USER` works (LDAP, Kerberos, SAML, etc.).

For development and testing, set `ALLOW_USERNAME_OVERRIDE: "true"` in `puzzleboss.yaml` (the config-table row of the same name is ignored) — this enables the `?assumedid=<username>` URL parameter, which substitutes for real auth. **Turn this off in production**, or anyone can become anyone.

### Redis cache (optional but recommended)

The `/all` response cache and the write-through `lastact` hash use Redis. Set `REDIS_ENABLED=true`, `REDIS_HOST`, and `REDIS_PORT` (default 6379) in the config table to enable it; leave `REDIS_ENABLED=false` to run cache-disabled (every `/all` falls through to the DB — correct but slower). For a standalone deploy, run a Redis instance reachable from the app host. In production, `mod_auth_openidc` can also use this Redis as its OIDC session store (`OIDCCacheType redis`); if so, Redis becomes login-critical. The Docker stack provisions Redis automatically.

### reCAPTCHA on signup (optional)

Set `RECAPTCHA_SITE_KEY` and `RECAPTCHA_SECRET_KEY` in the config table to enable reCAPTCHA v3 on the account-signup page. Leave both empty to disable. Set or clear the two together: CAPTCHA is skipped only when the secret is empty, so a secret with no site key makes every signup fail CAPTCHA.

## 8. Onboard solvers

The intended flow is self-service:

1. A new solver visits `ACCT_URI` (the signup page), gated by `ACCT_USERNAME`/`ACCT_PASSWORD` (the team's shared secret).
2. They submit name, email, and desired username.
3. The system emails them a verification link via `MAILRELAY`.
4. Clicking it creates their Google Workspace account with a random one-time password, emails that password to them (it's also shown once on the page), and adds them to the `solver` table.
5. They sign in at accounts.google.com with the one-time password; Google forces them to choose their own password before anything else. After that they can log in to Puzzleboss via SSO.

If a solver abandons the flow partway and clicks the link again later, the same code reissues a fresh one-time password (the earlier email becomes invalid). Once they've set their real password, nothing in Puzzleboss will touch the account again. See [TROUBLESHOOTING.md](TROUBLESHOOTING.md#solver-says-their-one-time-password-doesnt-work).

Admins can also create solvers directly via the API (`POST /solvers`) or via the admin UI for bulk imports.

### Privileges

Once at least one solver has `puzztech`, manage privileges via the **Accounts Management** page (`/accounts.php`, requires `puzztech` priv). Each solver row has clickable **PT** (puzztech) and **PB** (puzzleboss) columns — click to toggle.

- `puzzleboss` is the admin role for puzzle/round operations (creating rounds, editing puzzles, etc.).
- `puzztech` is the technical-admin role: editing config, managing users, granting privs. **Grant sparingly** — anyone with `puzztech` can edit credentials and create admins.

### Bootstrapping the first admin

On a fresh native install (the Docker dev image grants `testuser` both privs automatically — production schema does not), the `privs` table starts empty. The first `puzztech` grant has to happen directly in MySQL — there is no UI path until one exists:

```sql
-- Find the solver's numeric id
SELECT id, name FROM solver WHERE name='your-username';

-- Grant both privs (one row per solver; columns are ENUM YES/NO)
INSERT INTO privs (uid, puzztech, puzzleboss) VALUES (<id>, 'YES', 'YES');
```

After this, all further priv management can go through the Accounts Management UI. Treat this credential like a root password — only the people who need to bootstrap should know the MySQL credentials.

## 9. Pre-hunt readiness check

Run through this list a few days before the hunt:

- [ ] `GET /huntinfo` returns expected `TEAMNAME` and tag/status metadata
- [ ] `POST /rounds` creates a test round (there is no round-delete endpoint — clean up test rounds directly in SQL, or fold them into the hunt-reset below)
- [ ] `POST /puzzles` creates a test puzzle, the Drive sheet gets created, the Apps Script add-on is deployed (open the sheet: a **❗️ Puzzle Tools (click me!)** menu appears; choose **Enable for this spreadsheet** and the full menu loads. Then type in a cell and check that the puzzle's activity shows you, which proves the tracker)
- [ ] BigJimmy bot is running and processing puzzles (check logs — `puzzleboss_bigjimmy_loop_iterations_total` should be incrementing in `metrics.php`)
- [ ] An edit to a test sheet shows up in the activity log within ~1 minute (visible at `/activity.php` or `GET /activity`)
- [ ] Discord channel auto-creation works (if enabled) — solving the test puzzle posts to the solve channel
- [ ] At least one non-admin solver has successfully signed up and logged in
- [ ] Flask `/metrics` and `metrics.php` both return Prometheus metrics
- [ ] You know where the logs are (see [OPERATIONS.md](OPERATIONS.md#observability))
- [ ] You have a plan for when the system breaks during the hunt (read [TROUBLESHOOTING.md](TROUBLESHOOTING.md) ahead of time)

### Reset between hunts

`scripts/reset-hunt.py` runs `mysqldump` against the production DB and recreates the database, keeping only solver accounts, privileges, config and tags so people don't have to re-register. It needs a host with DB reachability and `puzzleboss.yaml`. See [OPERATIONS.md → Reset for a new hunt](OPERATIONS.md#reset-for-a-new-hunt) for where to run it (this team uses the utility server, which the infra repo provisions for this purpose).

<a id="rds"></a>

## Notes for production MySQL

If you're using AWS RDS (or another managed MySQL), download the CA bundle and reference it in `puzzleboss.yaml`:

```bash
mkdir -p /etc/ssl/certs
curl -o /etc/ssl/certs/rds-ca-bundle.pem \
  https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem
```

```yaml
MYSQL:
    HOST: your-instance.xyz.us-east-1.rds.amazonaws.com
    SSL:
        CA: /etc/ssl/certs/rds-ca-bundle.pem
        VERIFY: true
```

An `SSL:` block on its own encrypts the connection but does not check the server certificate. `VERIFY: true` checks it against `CA`, and then `HOST` must be a name on the certificate: the RDS endpoint name itself, not a CNAME to it. Leave `VERIFY` out if you connect through your own DNS alias.

The application requires `caching_sha2_password` over TLS — disable SSL only if you control the network end-to-end.
